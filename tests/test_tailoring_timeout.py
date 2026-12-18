"""Exercise the combined worker with a real in-memory job and a stalled provider."""
from copy import deepcopy
from threading import Event
from time import monotonic

import pytest

from services import claude_client, llm_usage, quota_ledger_service, resume_service, resume_tailor


BASE = {
    "contact": {"name": "Jamie Doe", "email": "jamie@example.com"},
    "summary": "Backend engineer building Python services.",
    "skills": {"Languages": ["Python"]},
    "experience": [{"company": "Acme", "title": "Engineer", "dates": "2020 - Present",
                    "bullets": ["Built Python services for payments."]}],
    "education": [], "projects": [], "certifications": [],
}
JD = {"job_title": "Backend Engineer", "required_skills": ["Python"]}


@pytest.fixture
def worker(monkeypatch, mock_db):
    # mock_db resets the Voice Graph collections only. Give each scenario
    # independent reservations and records for the same test candidate.
    collections = ("quota_counters", "quota_ledger", "resume_jobs", "tailoring_records",
                   "tailor_usage", "platform_config")
    for collection in collections:
        mock_db[collection].delete_many({})
    svc = resume_service.ResumeService()
    monkeypatch.setattr(resume_service, "get_resume_service", lambda: svc)
    monkeypatch.setattr(svc, "extract_jd", lambda text: deepcopy(JD))
    monkeypatch.setattr(resume_service, "_resolve_tailor_base",
                        lambda *args: ({"structured": deepcopy(BASE)}, None))
    monkeypatch.setattr(resume_service, "_project_policy",
                        lambda *args: {"allow": False, "evidence_only": False})
    monkeypatch.setattr(resume_tailor, "USE_ATS_MARKET_SIGNALS", False)
    monkeypatch.setattr(resume_tailor, "QUALITY_REFLECTION_GATE", False)
    monkeypatch.setenv("EVIDENCE_TAILORING_ENABLED", "false")
    monkeypatch.setenv("SCREENER_SIM", "off")

    def run(provider, **options):
        monkeypatch.setattr(claude_client._provider, "json", provider)
        email = BASE["contact"]["email"]
        _, entries, _ = quota_ledger_service.reserve_tailor(email)
        payload = {"user_email": email, "job_description": "Build Python services.",
                   "quota_entry_id": entries[0]}
        job_id = svc.create_job("extract_and_tailor", payload, user_email=email)
        resume_service._process_job(job_id, "extract_and_tailor", dict(payload, **options))
        entry = mock_db.quota_ledger.find_one({"entry_id": entries[0]})
        return svc.get_job(job_id, email), entry["state"]

    yield run
    for collection in collections:
        mock_db[collection].delete_many({})


def test_required_timeout_is_actionable_and_refunds(worker):
    def timeout(**kwargs):
        raise TimeoutError()

    job, state = worker(timeout)
    assert job["status"] == "failed"
    assert "timed out" in job["error"].lower() and "try again" in job["error"].lower()
    assert job["error_code"] == "TAILORING_TIMEOUT"
    assert state == "refunded"


@pytest.mark.parametrize("stage", ["skills", "summary", "gaps"])
def test_slow_optional_call_keeps_validated_draft(stage, worker, monkeypatch, mock_db):
    # Let the validated draft arrive past the old 120s limit. Spend the
    # last fraction of the model budget on the chosen optional call.
    # Start the simulated clock on the first model response, so cold imports
    # and loading fonts on CI cannot consume the budget before generation.
    started = None

    def clock():
        if started is None:
            return 0
        return 300 - resume_service._TAILOR_FINISH_SECONDS - 2 + monotonic() - started

    monkeypatch.setattr(resume_service, "monotonic", clock)
    monkeypatch.setattr(claude_client, "monotonic", clock)
    if stage != "summary":
        monkeypatch.setitem(JD, "required_skills", ["Python", "Terraform"])
    monkeypatch.setattr(resume_tailor, "SKILLS_CATEGORIZER", stage == "skills")
    release = Event()
    calls = []

    def provider(**kwargs):
        nonlocal started
        calls.append((llm_usage.current_job(), llm_usage.current_caller()))
        if len(calls) == 1:
            started = monotonic()
            draft = deepcopy(BASE)
            draft["summary"] = "Untrusted primary summary."
            draft["experience"][0]["bullets"] = ["Built Python payment services."]
            return draft
        if stage == "gaps" and llm_usage.current_caller() == "summary_tailor._generate":
            return {}
        release.wait(5)
        return {}

    try:
        job, state = worker(provider)
        assert calls[0] == ("extract_and_tailor", "resume_tailor.tailor")
        assert calls[-1][1] == {
            "skills": "resume_tailor._place_jd_terms_inner",
            "summary": "summary_tailor._generate",
            "gaps": "match_gap_reporter.build_match_gaps",
        }[stage]
        assert job["status"] == "completed", job["error"]
        assert len(calls) == (4 if stage == "gaps" else 2)
        assert state == "completed"
        result = job["result"]["tailored_resume"]
        assert result["summary"] == BASE["summary"]
        assert result["summary_write"]["source"] == "base"
        assert "Built Python payment services." in result["experience"][0]["bullets"]
        assert "verification" in result and "ats_keyword_audit" in result
        if stage != "summary":
            assert result["match_gaps"]["incomplete"] is True
        record = mock_db.tailoring_records.find_one({"record_id": job["result"]["record_id"]})
        assert record["tailored_resume"]["summary"] == BASE["summary"]
        scores = job["result"]["ats_scores"]
        assert scores == record["ats_scores"] == record["versions"][0]["ats_scores"]
        assert isinstance(scores["overall"], int)
        assert scores["ats_before"]["version"] == scores["ats"]["version"]
    finally:
        release.set()


def test_tailoring_has_five_minute_budget():
    assert resume_service._TAILOR_TIMEOUT_SECONDS == 300


def test_expired_queue_wait_refunds_without_starting_generation(worker):
    calls = []
    job, state = worker(lambda **kwargs: calls.append(kwargs), _queued_at=monotonic() - 301)
    assert job["error_code"] == "TAILORING_TIMEOUT"
    assert state == "refunded"
    assert not calls


def test_truncated_draft_still_fails_validation(worker):
    job, state = worker(lambda **kwargs: dict(deepcopy(BASE), experience=[]))
    assert job["status"] == "failed"
    assert "missing experience" in job["error"]
    assert state == "refunded"


def test_model_budget_is_reset_after_job(worker, monkeypatch):
    def timeout(**kwargs):
        raise TimeoutError()

    worker(timeout)
    monkeypatch.setattr(claude_client._provider, "json", lambda **kw: {"ok": True})
    assert claude_client.claude_json("outside tailoring") == {"ok": True}
    assert llm_usage.current_job() == "-"
