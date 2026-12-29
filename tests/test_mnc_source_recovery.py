"""Provider-wide failures must not fan out into paid retries."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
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


def test_sap_public_board_replaces_denied_sitemap():
    from services import employer_identity
    from services import job_ingest_worker as worker

    member, = [m for m in worker._load_career_members() if m["display_name"] == "SAP"]
    assert worker._identity_of(member) == ("smartrecruiters", "sapitbusinesssysteme", "")
    assert worker._endpoint_from_member(member).tenant == "sapitbusinesssysteme"
    assert employer_identity._catalog_names()[("smartrecruiters", "sapitbusinesssysteme")] == "SAP"
    assert not any(s["vendor"] == "job_sitemap" and s["tenant"] == "sap"
                   for s in worker._load_seed_members(worker.SOURCE_CAREER))


def test_sap_company_filter_keeps_slug_and_fetches_real_tenant_without_paid_api(monkeypatch):
    from services import career_pages_service as pages

    row, = [r for r in mnc.MNC_CATALOG if r["slug"] == "sap"]
    assert not mnc.is_paid_source(row)
    calls = []

    def get(url, **kwargs):
        calls.append(url)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"content": [
            {"id": "744000168797789", "name": "Analytics Engineering iXp Intern"}]})

    monkeypatch.setattr(pages._SESSION, "get", get)
    job, = mnc._fetch_board(row)
    assert len(calls) == 1 and "/companies/SAPITBusinessSysteme/postings?" in calls[0]
    assert job["tenant"] == "SAPITBusinessSysteme" and job["company"] == "SAP"
    assert job["apply_link"] == "https://jobs.smartrecruiters.com/SAPITBusinessSysteme/744000168797789"
    monkeypatch.setattr(mnc, "_held_cache", {"at": 0., "slugs": None})
    monkeypatch.setattr(mnc, "inventory_groups", lambda now: [
        {"_id": {"s": "career-pages", "t": job["tenant"]}, "c": mnc.INVENTORY_HELD_MIN}])
    assert "sap" in mnc.inventory_held_slugs()


def test_walmart_direct_site_reaches_both_crawlers(monkeypatch):
    from services import employer_identity
    from services import job_ingest_worker as worker
    from services import workday_cxs_fetcher as cxs

    row, = [r for r in mnc.MNC_CATALOG if r["slug"] == "walmart"]
    assert not mnc.is_paid_source(row)
    member, = [r for r in worker._load_workday_members() if r["tenant"] == "walmart"]
    assert worker._identity_of(member) == ("workday", "walmart", "walmartexternal")
    assert worker._endpoint_from_member(member).extra["wd_host"] == "wd504"
    assert employer_identity._catalog_names()[("workday", "walmart")] == "Walmart"
    calls = []

    def post(url, json, **kwargs):
        calls.append((url, json["searchText"]))
        return SimpleNamespace(ok=True, json=lambda: {"jobPostings": [{
            "title": "Software Engineer", "locationsText": "Bentonville, AR",
            "externalPath": "/job/Bentonville-AR/Software-Engineer_R-123",
            "postedOn": "Posted Yesterday", "bulletFields": ["R-123"]}]})

    monkeypatch.setattr(cxs.requests, "post", post)
    job, = mnc._fetch_workday(row, ["Software Engineer"])
    origin = "https://walmart.wd504.myworkdayjobs.com"
    assert calls == [(origin + "/wday/cxs/walmart/WalmartExternal/jobs", "Software Engineer")]
    assert job["company"] == "Walmart" and job["tenant"] == "walmart"
    assert job["apply_link"] == origin + "/en-US/WalmartExternal/job/Bentonville-AR/Software-Engineer_R-123"


@pytest.mark.parametrize("failure", ["timeout", "html", "http", "unexpected", "malformed"])
def test_walmart_term_failure_keeps_successes_and_reports_partial(monkeypatch, mock_db, failure):
    from services import workday_cxs_fetcher as cxs

    def post(url, json, **kwargs):
        if json["searchText"] == "Engineer":
            return SimpleNamespace(ok=True, json=lambda: {"jobPostings": [{
                "title": "Software Engineer", "locationsText": "Bentonville, AR",
                "externalPath": "/job/Bentonville-AR/Software-Engineer_R-123",
                "postedOn": "Posted Yesterday", "bulletFields": ["R-123"]}]})
        if failure == "timeout":
            raise cxs.requests.Timeout("sensitive")
        if failure == "http":
            return SimpleNamespace(ok=False, status_code=503, reason="unavailable")
        if failure == "html":
            def bad_json():
                raise ValueError("expected JSON")
            return SimpleNamespace(ok=True, json=bad_json)
        if failure == "malformed":
            return SimpleNamespace(ok=True, json=lambda: {"jobPostings": [{}]})
        return SimpleNamespace(ok=True, json=lambda: {"unexpected": True})

    monkeypatch.setattr(cxs.requests, "post", post)
    monkeypatch.setattr(mnc, "_derive_query_terms", lambda *a, **kw: ["Engineer", "Consultant"])
    monkeypatch.setattr(mnc, "_jsearch_configured", lambda: False)
    monkeypatch.setattr(mnc, "_load_resume_profile", lambda _: ([], 0))
    monkeypatch.setattr(mnc, "_enrich_details", lambda _: 0)
    result = mnc.run_mnc_search({"companies": ["walmart"], "titles": ["Software Engineer"]})
    assert result["diagnostics"]["failed_sources"] == {"walmart": "WorkdayUnavailable"}
    assert [j["title"] for j in result["jobs"]] == ["Software Engineer"]


@pytest.mark.parametrize("guest", [False, True])
def test_verified_outage_keeps_prior_authorized_fallback_only(monkeypatch, mock_db, guest):
    from services import workday_cxs_fetcher as cxs
    direct, paid = [], []

    def post(*a, **kw):
        direct.append(kw["json"]["searchText"])
        return SimpleNamespace(ok=False, status_code=429)

    def fallback(row, terms):
        paid.append(row["slug"])
        return [{"job_id": "saved", "title": "Software Engineer",
                 "company": "Walmart", "tenant": "walmart", "location": "Bentonville, AR",
                 "apply_link": "https://careers.walmart.com/jobs/123", "days_ago": 1,
                 "date_posted": datetime.now(timezone.utc).isoformat()}]

    monkeypatch.setattr(cxs.requests, "post", post)
    monkeypatch.setattr(mnc, "_derive_query_terms", lambda *a, **kw: ["Engineer", "Consultant"])
    monkeypatch.setattr(mnc, "_fetch_aggregator", fallback)
    monkeypatch.setattr(mnc, "_jsearch_configured", lambda: True)
    monkeypatch.setattr(mnc, "_load_resume_profile", lambda _: ([], 0))
    monkeypatch.setattr(mnc, "_enrich_details", lambda _: 0)
    result = mnc.run_mnc_search({"companies": ["walmart"], "titles": ["Software Engineer"],
                                 "force_refresh": True, "user_email": "user@example.test",
                                 "guest_safe": guest})
    assert direct == ["Engineer"]
    assert paid == ([] if guest else ["walmart"])
    assert [j["job_id"] for j in result["jobs"]] == ([] if guest else ["saved"])
    assert result["diagnostics"]["task_errors"] == (1 if guest else 0)


def test_second_query_failure_keeps_first_matches_and_retry_rechecks_only_failed_employer(
        monkeypatch, mock_db):
    from services import job_service

    terms = ["DevOps Engineer", "Cloud Engineer"]
    payload = {"companies": ["meta", "airbnb"], "user_email": "test@example.test",
               "board": "for_you", "titles": terms + [f"Platform Engineer {i}" for i in range(38)]}
    calls = []

    def search(**kwargs):
        calls.append(kwargs["query"])
        if len(calls) == 2:
            raise job_service.JSearchUnavailable(429)
        return [{"job_id": str(len(calls)), "company": "Meta", "title": "DevOps Engineer",
                 "location": "Austin, TX", "date_posted": datetime.now(timezone.utc).isoformat(),
                 "apply_link": f"https://example.test/jobs/{len(calls)}"}]

    monkeypatch.setattr(mnc, "_derive_query_terms", lambda *a, **kw: terms)
    monkeypatch.setattr(mnc, "_jsearch_configured", lambda: True)
    monkeypatch.setattr(mnc, "_load_resume_profile", lambda _: ([], 0))
    monkeypatch.setattr(mnc, "_enrich_details", lambda _: 0)
    monkeypatch.setattr(job_service, "get_job_service", lambda: SimpleNamespace(_search_jsearch_raw=search))
    boards = []
    monkeypatch.setattr(mnc, "_fetch_board", lambda r: boards.append(r["slug"]) or [])
    first = mnc.run_mnc_search(payload)
    assert first["diagnostics"]["failed_sources"] == {"meta": "JSearchHTTP429"}
    assert [j["job_id"] for j in first["jobs"]] == ["aggregator:meta:1"]
    stamp = mock_db[mnc.CACHE_COLLECTION].find_one()["cached_at"]
    assert mnc.run_mnc_search(payload)["cache_hit"]
    assert len(calls) == 2

    retry = dict(payload, retry_failed=True, force_refresh=True)
    recovered = mnc.run_mnc_search(retry)
    assert boards == ["airbnb"]
    assert recovered["diagnostics"]["task_errors"] == 0
    assert {j["job_id"] for j in recovered["jobs"]} == {"aggregator:meta:3", "aggregator:meta:4"}
    assert mock_db[mnc.CACHE_COLLECTION].find_one()["cached_at"] == stamp
    assert mnc.run_mnc_search(retry)["cache_hit"]
    assert len(calls) == 4
