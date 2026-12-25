"""Clinical coding searches must survive legacy classifications without pulling in finance."""
from datetime import UTC, datetime

import mongomock
import pytest

from services import board_snapshot, experience_view, fit_score, inventory_feed, job_title_seed
from utils.db_connect import DBConnect


@pytest.mark.parametrize("role", [
    "Coding Auditor & Educator", "DRG Inpatient Coding Validator",
    "Professional Pre-Pay Medical Coding Auditor", "HCC Coder", "Coding Specialist",
    "Inpatient Coder", "Coding Data Quality Auditor", "Clinical Documentation Integrity Specialist",
    "Risk Adjustment Coding Coordinator", "Medical Records Coder", "DRG Reviewer",
])
def test_coding_roles(role):
    assert fit_score.classify_role(role) == "medical_coding"


@pytest.mark.parametrize("role", [
    "Software Engineer, Medical Coding", "Coding Instructor", "Internal Auditor",
    "CDI - Data Analyst", "Registered Nurse Clinical Documentation Specialist",
    "Medical Assistant", "Risk Analyst",
])
def test_distinct_occupations(role):
    assert fit_score.classify_role(role) != "medical_coding"


def test_coding_search(monkeypatch):
    db = mongomock.MongoClient().db
    monkeypatch.setattr(DBConnect, "get_db", lambda self: db)
    email = "coder@example.test"
    now = datetime.now(UTC)
    title = "Medical Coding Specialist"
    body = "Review inpatient charts and validate MS-DRG with ICD-10-CM and ICD-10-PCS. Audit CPT and HCPCS."
    asset = {"user_email": email, "resume_id": "abc", "parse_status": "parsed",
             "job_titles": [title], "experience_years": 5, "parsed_at": now,
             "structured": {"experience": [{"title": title, "dates": "2020 - 2025", "bullets": [body]}]}}
    db.users.insert_one({"email": email, "active_resume_id": "abc"})
    db.resume_assets.insert_one(asset)
    seed = job_title_seed.search_titles_view(email, [asset], {
        "synth_fingerprint": job_title_seed.fingerprint_assets([asset]),
        "synth_titles": ["Software Developer", "Coding Auditor"]})
    assert {"Coding Auditor", "Inpatient Coder", "DRG Validator"} <= set(seed["match_titles"])
    assert "Software Developer" not in seed["match_titles"]
    assert job_title_seed.domain_title_plan([title], declared=["Software Developer"])["software"]
    assert "mid" in experience_view.for_user(email)["levels"]
    for i, (role, family) in enumerate([("Coding Compliance Auditor", "legal"),
                                        ("Internal Auditor", "accounting")]):
        db.job_postings.insert_one({
            "job_id": str(i), "source_job_id": str(i), "source": "workday", "tenant": "clinic",
            "canonical_url": f"https://example.test/jobs/{i}", "employer_name": "Example",
            "role_family": family, "title_raw": role, "status": "active", "cost_class": "free",
            "seniority": "mid", "posted_at": now, "posted_at_confidence": "exact",
            "description_chars": len(body), "requirements": fit_score.extract_requirements(body, role),
            "locations": [{"raw": "Austin, TX", "country_code": "US"}]})
    payload = dict(user_email=email, titles=["Coding Auditor"], board=board_snapshot.BOARD_FOR_YOU)
    from services import job_inventory_service as inventory
    calls = []
    read = inventory.find_active_fresh

    def record(**query):
        calls.append(query)
        return read(**query)

    monkeypatch.setattr(inventory, "find_active_fresh", record)
    result = inventory_feed.build_feed("workday", payload)
    assert sum(bool(q.get("title_pattern")) for q in calls) == 1
    assert [r["title"] for r in result["jobs"]] == ["Coding Compliance Auditor"]
    for i, (title, extra) in enumerate([
        ("Coder - Admin", "coding compliance"), ("Coder I", "clinical documentation"),
        ("Coder - Admin", "software development"), ("Coder II", "health insurance"),
        ("Coder - Software Engineer", "clinical documentation"),
        ("Coder II", "icd-10-cm"),
        ("Coder II", "software development and medical coding"),
    ], 10):
        posting = db.job_postings.find_one({"job_id": "0"}, {"_id": 0})
        posting.update(job_id=str(i), source_job_id=str(i), title_raw=title,
                       canonical_url=f"https://example.test/jobs/{i}")
        # The cloned auditor has actual ICD/HCPCS evidence. Isolate each case.
        posting["requirements"].update(role_family="legal", industries=["healthcare"], required_skills=[],
                                       jd={"additional_skills": [extra]})
        db.job_postings.insert_one(posting)
    rows = inventory_feed.build_feed("workday", payload)["jobs"]
    assert {r["job_id"] for r in rows} == {"0", "10", "11", "15"}
    assert all(r["fit"]["role_alignment"]["tier"] != "unrelated" for r in rows)
    db.user_preferences.insert_one({"user_email": email, "experience_level": "Senior"})
    assert experience_view.for_user(email)["levels"] == ["senior"]
