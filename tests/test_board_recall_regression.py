"""Board evidence, retrieval and source identity regressions. Synthetic fixtures only."""
import re

import pytest

from services import fit_score as fit, inventory_feed as feed, job_inventory_service as inv


def test_triage_requires_clinical_context():
    for body in ("Triage application and network incidents", "Production log triage",
                 "Monitor and triage outages in a hospital's IT department"):
        assert "patient assessment" not in fit.find_skills(body)
    assert "patient assessment" in fit.find_skills("Emergency room nurse performing triage for patients")


@pytest.mark.parametrize("body", [
    "Handle live production incidents. Implement SRE best practices. Monitor application performance.",
    "Create and execute unit, integration, system, regression, performance, load and acceptance test plans "
    "and scripts. Use software system testing procedures.",
])
def test_engineering_duties_supply_real_evidence(body):
    req = fit.extract_requirements(body, "Software Engineer")
    assert fit.has_job_requirements(req)
    assert not fit.has_job_requirements(fit.extract_requirements("Teamwork, documentation.", "Software Engineer"))


def test_masters_alternative_applies_to_one_resume_and_survives_storage():
    req = fit.extract_requirements("Python, SQL, AWS.\nBasic Requirements\n"
                                   "- Bachelors degree + 24 months experience or\n- Masters degree.",
                                   "Software Engineer")
    cached = dict(req, jd=inv._safe_jd_block(req["jd"]))
    assert cached["required_degree_level"] == 2
    assert cached["required_years"] == 2
    def score(degree):
        prof = dict(fit._profile_from_skills(["Python", "SQL", "AWS"], ["Software Engineer"], 0),
                    degree_level=degree, level=None)
        return fit.score({}, {"title": "Software Engineer", "requirements": cached}, prof)
    assert score(3)["components"]["experience"]["score"] > score(2)["components"]["experience"]["score"]
    assert cached["required_years"] == 2


def test_prioritize_stale_triage_in_the_monthly_window(monkeypatch):
    from datetime import datetime, timedelta, timezone
    import time
    from services import board_snapshot as bs, job_ingest_worker as worker
    import mongomock
    db = mongomock.MongoClient().db
    now = datetime.now(timezone.utc)
    for days in (10, 42):
        db.job_postings.insert_one(dict(job_id=str(days), source_job_id=str(days),
            title_raw="Software Engineer, PTT", source="workday", origin="muse", role_family="software_engineering",
            posted_at=now - timedelta(days=days), status="active", body_state="full",
            locations=[{"country_code": "US"}], requirements={
                "extractor_version": inv.EXTRACTOR_VERSION - 1,
                "required_skills": ["patient assessment"]}))
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        d["source_job_id"] for d, title in rows))
    bs._refresh_evidence(db, now, time.monotonic() + 5)
    assert seen == ["10"]


def test_refresh_uses_snapshot_ids_and_keeps_partial_results_on_timeout(monkeypatch):
    import mongomock
    from datetime import datetime, timedelta, timezone
    import time
    from pymongo.errors import ExecutionTimeout
    from services import board_snapshot as bs, job_ingest_worker as worker
    db = mongomock.MongoClient().db
    now = datetime.now(timezone.utc)
    db.board_snapshots.insert_one({"source": "workday", "built_at": now, "result": {"jobs": [
        {"job_id": "recover", "title": "Software Engineer", "fit": {
            "hard_constraints": [{"type": "job_evidence", "status": "missing"}]}},
        {"job_id": "current", "title": "Software Engineer", "fit": {
            "hard_constraints": [{"type": "job_evidence", "status": "missing"}]}}]}})
    for key in ("recover", "current"):
        db.job_postings.insert_one(dict(job_id=key, source_job_id=key, title_raw="Software Engineer",
            source="workday", posted_at=now - timedelta(days=10), status="active", body_state="full",
            locations=[{"country_code": "US"}], requirements={
                "extractor_version": inv.EXTRACTOR_VERSION - int(key == "recover")}))
    find = db.job_postings.find
    def slow(query, *args, **kwargs):
        if "job_id" not in query:
            raise ExecutionTimeout("slow scan")
        return find(query, *args, **kwargs)
    monkeypatch.setattr(db.job_postings, "find", slow)
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        d["source_job_id"] for d, title in rows))
    bs._refresh_evidence(db, now, time.monotonic() + 15)
    assert seen == ["recover"]


def test_old_technical_triage_does_not_create_a_clinical_gap():
    req = dict(fit.extract_requirements("Python SQL", "Software Engineer"),
               score_version="fit-v2.21", required_skills=["python", "sql", "patient assessment"])
    got = fit._prepare_job({"title": "Software Engineer", "requirements": req})
    assert "patient assessment" not in got["reqs"]["required_skills"]
    assert "patient assessment" in req["required_skills"]


def test_customer_engineering_needs_shared_implementation_evidence():
    profile = fit.build_resume_profile({"experience": [{"title": "Software Engineer",
        "bullets": ["Built Python, SQL, JavaScript and React services on AWS."]}]})
    def alignment(body):
        return fit.score({}, {"title": "Forward Deployed Engineer",
                              "description": body}, profile)["role_alignment"]["tier"]
    assert alignment("Build production code using Python, JavaScript, React and SQL.") == "adjacent_specialty"
    for title in ("Solutions Engineer, Ads Sales", "Forward Deployed Engineer, GTM (RevOps)"):
        v = fit.score({}, {"title": title, "description": "Present demos of Python, JavaScript, SQL and React."}, profile)
        assert v["role_alignment"].get("source") != "implementation_skills"
    assert alignment("Present product demos. Communication, documentation and AWS.") != "adjacent_specialty"


def test_repeat_requirements_stay_required():
    req = fit.extract_requirements("Required: Python and SQL. Preferred: Python and Redis.", "Developer")
    assert set(req["required_skills"]) == {"python", "sql"}
    assert req["preferred_skills"] == ["redis"]


@pytest.mark.parametrize("title", [
    "Associate Cloud Support Engineer", "Data Infra Engineer, New Grad",
    "Info Security Engineer II - Cloud Platform Security Engineer", "Python Engineer (Snowflake)",
    "Java eTrading Developer", "Staff Engineer - Java Platform & Applications",
])
def test_neighbor_title_can_enter_the_candidate_pool(title):
    pattern = feed._neighbor_titles(["devops", "software_engineering"])
    assert len(pattern) < 8000
    assert re.search(pattern, title, re.I)
    assert not re.search(pattern, "Business Planner, Azure Container Services and Developer Innovation", re.I)


def test_duplicate_winner_uses_current_full_requirements_and_stable_identity():
    base = dict(_req_key="req|tenant|123", days_ago=2)
    old = dict(base, job_id="a", _requirements={"extractor_version": 24})
    new = dict(base, job_id="b", _requirements={"extractor_version": inv.EXTRACTOR_VERSION})
    for pair in ([old, new], [new, old]):
        assert feed._dedupe(pair)[0]["job_id"] == "b"
    new["employer_name"] = "Display name"
    old["employer_name"] = "Printed subsidiary"
    winner = feed._dedupe([old.copy(), new.copy()])[0]
    assert winner["source_variants"][0]["employer_name"] == "Printed subsidiary"
    other = dict(new, job_id="c")
    assert feed._dedupe([other, new])[0]["job_id"] == feed._dedupe([new, other])[0]["job_id"]
