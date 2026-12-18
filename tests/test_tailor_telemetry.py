"""Offline rollout telemetry and cache isolation, with synthetic input only."""
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from types import SimpleNamespace

import pytest

from services import llm_response_cache as cache, llm_usage, tailor_quality


def test_rollout_job_aggregates_thread_usage_without_payload_or_id(monkeypatch, caplog):
    monkeypatch.setenv("LLM_USAGE_LEDGER", "off")
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "1")
    caplog.set_level("INFO", logger=llm_usage.__name__)

    @llm_usage.tag_job
    def process(job_id, job_type, payload):
        with ThreadPoolExecutor(max_workers=1) as pool:
            row = pool.submit(copy_context().run, llm_usage.record, model="m",
                              usage=SimpleNamespace(prompt_token_count=500,
                                                    cached_content_token_count=120,
                                                    candidates_token_count=37),
                              retries=2, fallback=True).result()
        llm_usage.mark_completed()
        return row

    row = process("private-id", "extract_and_tailor", {"jd": "private-text"})
    assert row["revision"] == tailor_quality.REVISION
    assert row["job"] == "extract_and_tailor"
    assert "private-" not in caplog.text
    assert "ok=1" in caplog.text and "uncached=380" in caplog.text
    assert "retries=2 fallbacks=1" in caplog.text
    assert llm_usage.current_job() == "-"
    assert llm_usage.record(model="m")["revision"] == "-"


def test_retries_and_model_fallback(monkeypatch):
    from services.llm_providers.gemini import GeminiProvider
    monkeypatch.setenv("GEMINI_FALLBACK_MODELS", "m2")
    monkeypatch.setattr(GeminiProvider, "_retry_after_seconds", staticmethod(lambda *_: 0))
    responses = iter([RuntimeError("quota"), RuntimeError("timeout"), object()])
    rows = []

    def generate_content(**kwargs):
        resp = next(responses)
        if isinstance(resp, Exception):
            raise resp
        return resp

    provider = GeminiProvider()
    provider._client = SimpleNamespace(models=SimpleNamespace(generate_content=generate_content))
    monkeypatch.setattr(llm_usage, "record", lambda **kw: rows.append(kw))
    provider._generate(model="m", contents=[], config=None, max_retries=1)
    assert [(r["model"], r["retries"], r["fallback"]) for r in rows] == [
        ("m", 0, False), ("m2", 1, True),
    ]


def test_daily_usage_separates_rollout_from_baseline(mock_db, monkeypatch):
    monkeypatch.setenv("LLM_USAGE_LEDGER", "off")
    row = llm_usage.record(model="test-cost", retries=2, fallback=True)
    for revision in ("baseline", tailor_quality.REVISION):
        llm_usage.write_row(mock_db, dict(row, revision=revision))
    rows = [r for r in llm_usage.usage_report(mock_db, by="revision")
            if r["key"].endswith("/ test-cost")]
    assert len(rows) == 2
    assert all(r["retries"] == 2 and r["fallbacks"] == 1 for r in rows)
    mock_db[llm_usage.COLLECTION].delete_many({"model": "test-cost"})


@pytest.mark.parametrize("job,name,expected_calls", [
    ("extract_and_tailor", "jd_analysis", 2),
    ("extract_jd", "jd_requirements", 2),
    ("guest_tailor", "resume", 2),
    ("guest_tailor", "jd_analysis", 1),
])
def test_shared_cache_requires_public_posting(monkeypatch, mock_db, job, name, expected_calls):
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "1")
    monkeypatch.setenv("LLM_RESPONSE_CACHE", "on")
    monkeypatch.setattr(cache, "_db", lambda: mock_db)
    calls = []

    @llm_usage.tag_job
    def process(job_id, job_type, payload):
        def generate():
            calls.append(True)
            return {"ok": True}

        return cache.cached_json(name, "test-model", {"prompt": "test"}, generate)

    assert process("a", job, {}) == process("b", job, {}) == {"ok": True}
    assert len(calls) == expected_calls


def test_report_separates_revisions_and_failed_jobs():
    from scripts.tailor_latency import summarize
    lines = [
        "log tailor_job job=tailor revision=v1 ok=1 ms=100 uncached=60 retries=1 fallbacks=0",
        "log tailor_job job=tailor revision=v1 ok=1 ms=200 uncached=100 retries=0 fallbacks=0",
        "log tailor_job job=tailor revision=v1 ok=0 ms=300 uncached=50 retries=0 fallbacks=1",
        "log tailor_job job=tailor revision=v0 ok=1 ms=10 uncached=20 retries=0 fallbacks=0",
        "log tailor_job malformed",
    ]
    report = summarize(lines)
    assert report[("tailor", "v1")] == dict(completed=2, failed=1, p50_ms=100,
                                           p95_ms=200, uncached_per_success=80,
                                           retries=1, fallbacks=1)
    assert report[("tailor", "v0")]["p50_ms"] == 10
