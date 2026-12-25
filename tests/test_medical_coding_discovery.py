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
    "DRG Clinical Validation Auditor", "Risk Adjustment Auditor", "HCC Auditor",
    "Coding Audit Specialist", "Coding Compliance Specialist", "Coding Quality Specialist",
    "Certified Professional Coder", "Hospital Coder", "Pro Fee Coder",
    "Auditor, Medical Coding", "Senior Auditor - DRG Validation", "Auditor, Risk Adjustment",
    "Auditor, Coding Compliance", "Risk-Adjustment Auditor",
])
def test_coding_roles(role):
    assert fit_score.classify_role(role) == "medical_coding"


@pytest.mark.parametrize("role", [
    "Software Engineer, Medical Coding", "Coding Instructor", "Internal Auditor",
    "CDI - Data Analyst", "Registered Nurse Clinical Documentation Specialist",
    "Medical Assistant", "Risk Analyst",
    "Internal Auditor - Risk Management", "Financial Auditor, Hospital Finance",
    "Software Engineer - Coding Quality Specialist", "RN - Clinical Documentation Integrity",
    "Coding Specialist - Software Development", "CDI Reviewer", "Senior Coder",
    "HCC Research Associate", "DRG Stimulation Specialist",
])
def test_distinct_occupations(role):
    assert fit_score.classify_role(role) != "medical_coding"


@pytest.mark.parametrize("title, family", [
    ("Auditor, Medical Coding", "medical_coding"),
    ("Senior Auditor: DRG Validation", "medical_coding"),
    ("Auditor, Risk Adjustment", "medical_coding"),
    ("Auditor, Coding Compliance", "medical_coding"),
    ("Internal Auditor, Medical Coding", "accounting"),
    ("Auditor, Risk Management", "accounting"),
])
def test_inventory_classifies_auditors_after_separator_normalization(title, family):
    from services.job_inventory_service import role_family_of
    assert role_family_of(title) == family


@pytest.mark.parametrize("source", ["workday", "career-pages"])
def test_clinical_aliases_recover_legacy_rows_without_unrelated_roles(monkeypatch, source):
    db = mongomock.MongoClient().db
    monkeypatch.setattr(DBConnect, "get_db", lambda self: db)
    email, now = "reviewer@example.test", datetime.now(UTC)
    title = "Certified Professional Coder"
    body = "Hospital clinical documentation review with ICD-10-CM, HCPCS, medical coding and coding audits."
    asset = {"user_email": email, "resume_id": "reviewer", "parse_status": "parsed",
             "job_titles": [title], "experience_years": 5, "parsed_at": now,
             "structured": {"experience": [{"title": title, "dates": "2020 - 2025", "bullets": [body]}]}}
    db.users.insert_one({"email": email, "active_resume_id": "reviewer"})
    db.resume_assets.insert_one(asset)
    # These titles can still be filed in finance, law or a miscellaneous family.
    positives = ["DRG Clinical Validation Auditor", "HCC Auditor", "Auditor, Risk Adjustment",
                 "Coding Compliance Specialist", "Risk-Adjustment Auditor", "Senior Coder",
                 "Coding Integrity Specialist", "CDI Reviewer", "Pro Fee Coder"]
    negatives = ["Internal Auditor", "Risk Analyst", "Software Engineer, Medical Coding",
                 "Registered Nurse Clinical Documentation Specialist", "CDI Reviewer", "Senior Coder"]
    for i, role in enumerate(positives + negatives):
        req = fit_score.extract_requirements(body, role)
        family = "legal" if "Compliance" in role else "accounting"
        req.update(role_family=family, score_version="fit-v2.28", industries=["healthcare"])
        if i >= len(positives) and role in {"Senior Coder", "CDI Reviewer"}:
            req.update(required_skills=["software development"], jd={"additional_skills": ["medical coding"]})
        db.job_postings.insert_one({
            "job_id": str(i), "source_job_id": str(i), "source": source, "tenant": "clinic",
            "canonical_url": f"https://example.test/jobs/{i}", "employer_name": f"Example {i}",
            "role_family": family, "title_raw": role, "status": "active", "cost_class": "free",
            "seniority": "mid", "posted_at": now, "posted_at_confidence": "exact",
            "description_chars": len(body), "requirements": req,
            "locations": [{"raw": "Austin, TX", "country_code": "US"}]})
    payload = dict(user_email=email, titles=["Risk Adjustment Auditor"], board=board_snapshot.BOARD_FOR_YOU)
    rows = inventory_feed.build_feed(source, payload)["jobs"]
    assert {r["job_id"] for r in rows} == {str(i) for i in range(len(positives))}
    assert all(r["fit"]["role_alignment"]["tier"] != "unrelated" for r in rows)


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


@pytest.mark.parametrize("text", [
    "Requirements:\nBachelor's degree or experience.\nCertified professional coder (CPC)\n3 years auditing.",
    "Must hold a CPC certification.",
    "CPC required for this job.",
])
def test_required_cpc_is_not_interchangeable_with_ccs(text):
    reqs = fit_score.extract_requirements(text, "Risk Adjustment Auditor")
    for resume, expected in [("ccs, chda", False), ("cpc", True), ("certified professional coder", True)]:
        constraints, ok = fit_score._hard_constraints(reqs, {"all_text": resume}, False, False, False)
        assert ok is expected
        assert any(c.get("key") == "cpc" for c in constraints)


@pytest.mark.parametrize("text", [
    "Preferred qualifications:\nCertified Professional Coder (CPC)",
    "Certified professional coder (CPC) preferred.",
    "CPC required or equivalent certification.",
    "Requirements:\nCPC, COC, or CCS required.",
    "Requirements:\nCertified Professional Coder (CPC)\nor Certified Coding Specialist (CCS)",
    "CPC not required. Experience with CPC holders helpful.",
    "Must hold a CPC certification within six months of hire.",
])
def test_cpc_preference_alternative_and_future_do_not_gate(text):
    reqs = fit_score.extract_requirements(text, "Risk Adjustment Auditor")
    assert not any(c.get("key") == "cpc" for c in reqs["licenses"])
