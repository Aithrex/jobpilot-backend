from datetime import UTC, datetime, timedelta
from collections import Counter
import time

import mongomock
import pytest

from services import board_snapshot, fit_score as f, job_ingest_worker as worker
from services import job_inventory_service as inv


@pytest.mark.parametrize("title, body", [
    ("Electrical Engineer I/II and Sr.", "Engineer I\nDegree in engineering. 0-2 years of experience.\nEngineer II\nMinimum 3 years of experience.\nSenior Engineer\n8 years of experience."),
    ("Distribution Engineer (Entry, Staff, or Senior)", "Entry Engineer Level (Salary)\nMinimum Requirements\nEngineering degree, 0+ years relevant engineering experience.\nStaff Engineer Level\n7 years required."),
    ("Electrical Engineer Associate-Principal", "Engineer/Engineering Technologist Associate SG6\nThis is an entry level position for new graduates.\nEngineer/Engineering Technologist Senior\n8 years required."),
])
def test_entry_option_does_not_inherit_higher_rung_minimum(title, body):
    result = f.extract_requirements(body + "\nUS citizenship is required.", title)
    assert result["job_level"] == "entry"
    assert result["required_years"] == result["jd"]["experience"]["min_years"] == 0
    assert result["citizenship_required"]


@pytest.mark.parametrize("title, body", [
    ("Senior Electrical Engineer", "Supervise entry engineer level staff. 0-2 years of experience in marketing."),
    ("Electrical Engineer I/II and Sr.", "Engineer I\nMinimum 4 years of experience.\nEngineer II\n0-2 years of experience on a tool."),
    ("Electrical Engineer Associate-Principal", "Eight years required. Mentor new graduates."),
    ("Distribution Engineer (Entry, Staff, or Senior)", "Entry Engineer Level\n4 years of experience required.\nStaff Engineer Level\n7 years of experience required."),
])
def test_ladder_needs_both_the_title_and_a_confirmed_entry_route(title, body):
    assert f._engineering_entry_route(title.lower(), body.lower()) is None


def test_coding_skill_evidence_does_not_imply_a_license_or_migration_status():
    skills = f.find_skills("Medical coding with ICD-10-CM, ICD-10-PCS, CPT, HCPCS and DRG, HCC coding")
    assert {"icd-10-cm", "icd-10-pcs", "cpt coding", "hcpcs", "drg coding", "hcc coding"} <= set(skills)
    assert "cpt coding" not in f.find_skills("No F-1 CPT, OPT or visa sponsorship. Medical coding")
    assert "hcc coding" not in f.find_skills("HCC cancer screening")
    assert "drg coding" not in f.find_skills("DRG stimulation pain management")
    assert f.resume_needs_sponsorship("Medical coding with ICD-10-CM. F1 CPT")
    assert not f.resume_needs_sponsorship("ICD-10-CM, CPT and HCPCS")
    assert "ccs" not in f.find_skills("CCS or CPC required")


@pytest.mark.parametrize("title", [
    "Grid Resilience and DC Distribution Engineer", "Electric Distribution Engineer, Associate",
    "Transmission Line Engineering Intern", "Power Station Design Engineer",
    "Power Generation Fossil Reliability Engineer", "I&C Hardware Engineer - New Grad",
])
def test_utility_engineering_titles_match_the_electrical_discipline(title):
    assert f.classify_role(title) == "hardware_engineering"
    assert "electrical" in f.legacy_specialties([title])


@pytest.mark.parametrize("title", ["Power BI Engineer", "Distribution Center Manager",
                                   "Civil Engineer - Power Generation", "Fire Protection Engineer",
                                   "Software Engineer - Power Station Analytics",
                                   "Network Engineer - Electric Distribution Engineer Support",
                                   "Structural Engineer Intern - Kiewit Power Engineering",
                                   "Civil Engineer/Transmission Line Engineer - Kiewit Power Engineering"])
def test_a_different_occupation_does_not_match_the_electrical_discipline(title):
    assert "electrical" not in f.legacy_specialties([title])


def test_instrumentation_abbreviation_is_not_a_level_marker():
    from services import inventory_feed

    assert f.title_level("Mid-Level I&C Engineer") == "mid"
    assert f.title_level("CSU I&C Engineer") is None
    assert f.title_level("I&C Engineer I") == "entry"
    assert f.title_level("I & C Engineer II") == "mid"
    stale = {"title_raw": "Mid-Level I&C Engineer", "job_id": "example", "seniority": "entry",
             "canonical_url": "https://example.test/application", "locations": [], "posted_at": datetime.now(UTC),
             "requirements": {"job_level": "entry"}}
    row = inventory_feed._row_from_posting(stale, tz_offset=0)
    assert row["seniority"] == row["_requirements"]["job_level"] == "mid"
    assert stale["requirements"]["job_level"] == "entry"


@pytest.mark.parametrize("title", ["Coding Denials Auditor", "DRG Auditor",
                                   "Clinical Documentation Quality & Education Specialist",
                                   "Medical Coding Auditor"])
def test_public_coding_occupations(title):
    assert f.classify_role(title) == "medical_coding"


def test_distribution_planning_requires_utility_duties_for_engineering_reclassification():
    title = "Distribution Planning Engineer (Entry, Staff, Senior, or Principal)"
    req = f.extract_requirements("Electric vehicle infrastructure and distributed energy resource interconnections.\n"
                                 "Entry Engineer Level\n0+ years relevant engineering experience.", title)
    assert req["role_family"] == "hardware_engineering"
    assert req["job_level"] == "entry"
    assert not f.engineering_specialty(title.lower(), "Warehouse distribution and inventory planning")


def test_refresh_rereads_only_selected_specialties_with_stale_scoring(monkeypatch):
    mock_db = mongomock.MongoClient().db
    now = datetime.now(UTC)
    monkeypatch.setattr(worker, "REREAD_PER_SHARD", 20)
    parsed = []
    monkeypatch.setattr(inv, "stored_description", lambda *a: "Outpatient coding using ICD-10-CM.")
    monkeypatch.setattr(inv, "find_parsed_requirements", lambda *a: {"score_version": "fit-v2.26"})
    monkeypatch.setattr(worker, "_persist_requirements",
                        lambda source, key, *a, **kw: parsed.append(key) or True)
    mock_db[board_snapshot.SNAPSHOTS].insert_one({
        "source": "careers", "built_at": now,
        "result": {"jobs": [{"title": "Hospital Coder", "job_id": "0"},
                            {"title": "Coder - Outpatient", "job_id": "3"}]}})
    for i, title in enumerate(["Hospital Coder", "Distribution Engineer (Entry, Staff, or Senior)",
                               "HR Generalist", "Coder - Outpatient", "Medical Coding Auditor",
                               "Coder II", "Distribution Planning Engineer (Entry, Staff, Senior)",
                               "Coder Abstractor", "Associate, Risk Adjustment Auditor", "Internal Auditor"]):
        mock_db.job_postings.insert_one({
            "job_id": str(i), "role_family": {1: "hardware_engineering", 6: "software_engineering"}.get(i, "accounting"),
            "title_raw": title, "status": inv.STATUS_ACTIVE, "source": "workday", "source_job_id": str(i),
            "body_state": worker.BODY_FULL, "content_hash": "a" * 64,
            "locations": [{"country_code": "US"}], "posted_at": now - timedelta(days=12 if i >= 7 or i == 4 else 4),
            "requirements": {"extractor_version": inv.EXTRACTOR_VERSION,
                             "score_version": f.FIT_SCORE_VERSION if i == 3 else "fit-v2.26"}})
    board_snapshot._refresh_evidence(mock_db, now, time.monotonic() + 6)
    assert Counter(parsed) == Counter(["0", "1", "5", "6", "7", "8"])
