"""Provider-wide failures must not fan out into paid retries."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from services import job_service as js
from services import mnc_jobs_service as mnc


@pytest.fixture
def search(monkeypatch, mock_db):
    monkeypatch.setattr(js.JobService, "_get_jsearch_key", staticmethod(lambda: "test-secret"))
    monkeypatch.setattr(js, "_jsearch_gate", js._JSearchGate())
    svc = js.get_job_service()

    def run():
        return svc._search_jsearch_raw("private-title", "", "week", False, "")
    return run


def _response(status, wait=""):
    return SimpleNamespace(ok=status == 200, status_code=status, reason="private error",
                           headers={"Retry-After": wait}, json=lambda: {"data": {"jobs": []}})


@pytest.mark.parametrize("status", [401, 403, 429])
def test_shared_rejection_gates_concurrent_callers_then_recovers(monkeypatch, search, status):
    calls = []
    clock = [100.]
    monkeypatch.setattr(js, "monotonic", lambda: clock[0])

    def get(*args, **kwargs):
        calls.append(1)
        return _response(status, "1200") if len(calls) == 1 else _response(200)

    monkeypatch.setattr(js.requests, "get", get)

    def attempt(_):
        with pytest.raises(js.JSearchUnavailable) as exc:
            search()
        assert "private" not in str(exc.value)
        assert exc.value.status == status
        return exc.value.deferred

    with ThreadPoolExecutor(max_workers=5) as pool:
        assert sum(pool.map(attempt, range(5))) == 4
    clock[0] += 1199
    assert attempt(5)
    assert len(calls) == 1
    clock[0] += 2
    assert search() == []
    assert len(calls) == 2


def test_query_specific_error_does_not_block_another_query(search, monkeypatch):
    answers = iter([_response(400), _response(200)])
    monkeypatch.setattr(js.requests, "get", lambda *a, **k: next(answers))
    with pytest.raises(js.JSearchUnavailable):
        search()
    assert search() == []


def test_metered_diagnostics_are_sanitized_and_cached(search, monkeypatch, mock_db):
    calls = []
    monkeypatch.setattr(js.requests, "get", lambda *a, **k: calls.append(1) or _response(403))
    monkeypatch.setattr(mnc, "_load_resume_profile", lambda _: ([], 0))
    monkeypatch.setattr(mnc, "_enrich_details", lambda _: 0)
    payload = {"companies": ["meta", "tesla"], "titles": ["private-title"]}
    result = mnc.run_mnc_search(payload)
    cached = mnc.run_mnc_search(payload)
    errors = result["diagnostics"]["failed_sources"]
    assert sorted(errors.values()) == ["JSearchCooldown403", "JSearchHTTP403"]
    assert cached["diagnostics"]["failed_sources"] == errors
    assert len(calls) == 1
    with js.guest_cost_context(), pytest.raises(js.PaidSourceBlocked):
        search()


def test_sap_official_sitemap_is_pinned():
    from services import job_ingest_worker as worker
    from services.ats_providers.job_sitemap import JobSitemapProvider

    seed, = [s for s in worker._load_seed_members(worker.SOURCE_CAREER)
             if s["vendor"] == "job_sitemap" and s["tenant"] == "sap"]
    assert seed["host"] == "jobs.sap.com" and seed["host"] in worker._DIRECT_CAREER_HOSTS
    assert seed["extra"]["sitemaps"] == ["https://jobs.sap.com/en/jobs/sitemap.xml"]
    assert seed["extra"]["requisition_ids"]
    ep = worker._endpoint_from_member(seed)
    assert JobSitemapProvider._job_path(ep).search("/en/jobs/744000000000000/engineer/")
    assert not JobSitemapProvider._job_path(ep).search("/en/jobs/search")
