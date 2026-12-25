"""HR platform specialists need role evidence beyond a broad HR label."""
from datetime import UTC, datetime

import mongomock
import pytest

from services import board_snapshot, experience_view, fit_score, inventory_feed
from utils.db_connect import DBConnect


@pytest.mark.parametrize("title", [
    "SAP HCM Sr. Business Systems Analyst", "Workday Compensation Configuration Analyst",
    "Senior HCM UKG Implementation Specialist", "HR Technology Analyst",
    "Solutions Manager, HR Technology (Workday Talent Management)",
    "Oracle Cloud HCM Payroll & Time Lead Consultant", "Human Resources Information Systems Analyst",
])
def test_named_platform_roles_are_hr_systems(title):
    assert fit_score.classify_role(title) == "hr"
    assert "hr systems" in fit_score.legacy_specialties([title])


@pytest.mark.parametrize("title", [
    "Workday HCM Software Engineer", "HCM Sales Executive", "Account Executive - HCM",
    "Workday Financials Analyst", "Product Specialist (Women's Health) - HCM",
    "Oil and Gas Risk Officer", "Technical Recruiter", "HR Generalist", "PeopleSoft Administrator",
])
def test_unrelated_titles_are_not_platform_targets(title):
    assert not inventory_feed._hr_systems_role(title)


def test_hr_platforms_recovered_from_other_families_without_broadening_preferences(monkeypatch):
    db = mongomock.MongoClient().db
    monkeypatch.setattr(DBConnect, "get_db", lambda self: db)
    email = "analyst@example.test"
    now = datetime.now(UTC)
    title = "Workday Analyst"
    body = "Configure Workday HCM, HRIS, payroll, business processes and reporting. Build calculated fields."
    db.users.insert_one({"email": email, "active_resume_id": "abc"})
    db.resume_assets.insert_one({
        "user_email": email, "resume_id": "abc", "parse_status": "parsed", "job_titles": [title],
        "experience_years": 5, "parsed_at": now, "structured": {"experience": [
            {"title": title, "dates": "2020 - 2025", "bullets": [body]}]}})
    for i, (role, family) in enumerate([
        ("Workday Compensation Configuration Analyst", "other"), ("HRIS Analyst", "hr"),
        ("HR Generalist", "hr"), ("Oil and Gas Risk Officer", "hr"), ("HCM Sales Executive", "sales"),
    ]):
        db.job_postings.insert_one({
            "job_id": str(i), "source_job_id": str(i), "source": "workday", "tenant": "sample",
            "canonical_url": f"https://example.test/jobs/{i}", "employer_name": "Example",
            "role_family": family, "title_raw": role, "status": "active", "cost_class": "free",
            "seniority": "mid", "posted_at": now, "posted_at_confidence": "exact",
            "description_chars": len(body), "requirements": fit_score.extract_requirements(body, role),
            "locations": [{"raw": "Austin, TX", "country_code": "US"}]})
    payload = dict(user_email=email, titles=[title], board=board_snapshot.BOARD_FOR_YOU)
    monkeypatch.setattr(experience_view, "for_user",
                        lambda email: {"levels": ["mid", "senior"], "source": "preference"})
    result = inventory_feed.build_feed("workday", payload)
    assert {r["title"] for r in result["jobs"] if not r.get("related_opportunity")} == {
        "HRIS Analyst", "Workday Compensation Configuration Analyst"}
    assert not inventory_feed._hr_systems_only([title, "HR Generalist"], {"hr"})
    assert not inventory_feed._hr_systems_only([title], {"hr", "software_engineering"})
    assert not inventory_feed._hr_systems_only([], {"hr"})
