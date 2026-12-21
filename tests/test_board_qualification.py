"""Regressions from the cross-account board review. Only synthetic fixtures."""
from datetime import datetime, timezone

import pytest
from services import fit_score as fit, inventory_feed as feed, job_inventory_service as inv, us_geo


@pytest.mark.parametrize("name,code", [
    ("Casablanca, MA", "MA"), ("IL Caesarea", "IL"), ("Cambridge, MA", "US"),
    ("Peoria, IL", "US"), ("Casablanca, MA; Boston, MA", "US"),
])
def test_country_collision(name, code):
    assert inv.normalize_location(name)["country_code"] == code
    row = feed._row_from_posting({"locations": [{"raw": name, "country_code": "US"}],
                                  "posted_at": datetime.now(timezone.utc)}, tz_offset=0)
    assert row["country_code"] == code
    assert us_geo.keep_us_row(row) == (code == "US")


@pytest.mark.parametrize("title,body,skill", [
    ("Simulation Software Engineer - Robotics", "Isaac Sim", "ROS2"),
    ("TPU Compiler Backend Engineer", "", "LLVM"),
    ("Quantitative Researcher, Options Trading", "", "quantitative trading"),
    ("Software Engineer - Android Developer", "", "Android SDK"),
    ("Development Engineer II", "Degree in chemical engineering required", "chemical engineering"),
    ("Quality Systems Engineer", "Experience in manufacturing quality", "quality management system"),
    ("Data Center Infrastructure Engineer", "Install racks and cabling", "rack installation"),
    ("iOS Developer", "", "SwiftUI"),
    ("iOS Developer", "Required Swift and UIKit", "SwiftUI"),
    ("Android Developer", "Required Android SDK", "Android"),
    ("Windows Systems Engineer", "Windows Server and Active Directory", "Active Directory"),
])
def test_specialist_evidence(title, body, skill):
    req = fit.extract_requirements("Requirements: Python, SQL, AWS. " + body, title)

    def verdict(extra):
        profile = fit._profile_from_skills(["Python", "AWS", "SQL", extra], ["Software Engineer"], 4)
        return fit.score({}, {"title": title, "requirements": req}, profile=profile)

    miss = verdict("React Native" if "Required" in body else "Java")
    assert miss["score"] <= 49
    assert any(c["type"] == "occupation_evidence" for c in miss["hard_constraints"])
    assert not any(c["type"] == "occupation_evidence" for c in verdict(skill)["hard_constraints"])


@pytest.mark.parametrize("body,level,years", [
    ("Qualifications: Diploma requiredMinimum one (1) year of document control experience required", "entry", 1),
    ("Job Summary 15+ yrs full-stack: React, Spring Boot", "staff", 15),
    ("Job Summary\n 15+ yrs full-stack preferred", None, None),
    ("A four-year degree or equivalent training.", None, None),
    ("Remote • Junior and above Apply now Other available roles Mid-level or senior", "entry", None),
])
def test_direct_evidence(body, level, years):
    req = fit.extract_requirements(body, "Technical Specialist")
    assert req["job_level"] == level
    assert req["jd"]["experience"]["min_years"] == years


def test_hint_is_not_a_minimum():
    result = feed.description_levels("You will design and operate the shared infrastructure.", "Engineer", "")
    assert result["seniority"] == "unknown"
    assert result["level_estimate"]["level"] == "mid"
    assert "infrastructure" in result["level_estimate"]["basis"]


def test_eligibility_check_is_not_auto_rejection():
    profile = fit._profile_from_skills(["Python"], ["Software Engineer"], 1)
    result = fit.score({}, {"title": "Software Engineering Intern",
                            "description": "Must be currently enrolled in a degree program. Python."}, profile)
    check = next(c for c in result["hard_constraints"] if c["type"] == "enrollment")
    assert check["status"] == "unknown" and not check.get("cap")


def test_refresh_prioritizes_unknown_and_specialist_bodies_without_touching_fresh(monkeypatch):
    import time
    from services import board_snapshot as bs, job_ingest_worker as worker
    db = inv._db()
    now = datetime.now(timezone.utc)
    for i, (title, level) in enumerate([("Analyst", "unknown"), ("Analyst", "mid"),
                                        ("Quality Systems Engineer", "mid"), ("Developer", "unknown")]):
        db.job_postings.insert_one({"source_job_id": str(i), "job_id": str(i),
                                    "source": "career-pages", "title_raw": title,
                                    "seniority": level, "posted_at": now, "status": "active",
                                    "body_state": "full", "locations": [{"country_code": "US"}], "requirements": {
                                        "extractor_version": inv.EXTRACTOR_VERSION - (i != 3)}})
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        d["source_job_id"] for d, title in rows))
    bs._refresh_evidence(db, now, time.monotonic() + 5)
    assert set(seen) == {"0", "2"}


def test_citizenship_is_an_unverified_check_and_respects_alternatives():
    for requirement, expected in [("This position requires US citizenship status", True),
                                  ("Must be a US citizen or permanent resident", False)]:
        req = fit.extract_requirements(requirement, "Software Engineer Intern")
        assert req["citizenship_required"] is expected


@pytest.mark.parametrize("title", ["Software Engineering Mgr - L5", "Mgr, Software Engineering"])
def test_manager_abbreviation_matches_full_title_even_in_old_inventory(title):
    assert fit.title_level(title) == fit.title_level(title.replace("Mgr", "Manager")) == "senior"
    old = dict(fit.extract_requirements("Build software in Python.", title), job_level="mid")
    row = feed._row_from_posting({"title_raw": title, "posted_at": datetime.now(timezone.utc),
                                  "seniority": "mid", "requirements": old}, tz_offset=0)
    assert row["seniority"] == row["_requirements"]["job_level"] == "senior"
    assert old["job_level"] == "mid"
    assert fit.title_level("Business Development Mgr") == "mid"


@pytest.mark.parametrize("degree,equivalent,level,cap", [
    (3, False, "unknown", True), (4, False, "unknown", False),
    (3, True, "unknown", False), (3, False, "intern", False),
    (0, False, "unknown", False),
])
def test_doctoral_requirement_is_not_a_good_match_without_evidence(degree, equivalent, level, cap):
    req = fit.extract_requirements("Requirements: Python, AWS, SQL.", "Software Engineer")
    req = dict(req, job_level=level, required_degree_level=4,
               jd={**req["jd"], "education": {"min_level": 4, "equivalent_experience_accepted": equivalent}})
    profile = fit._profile_from_skills(["Python", "AWS", "SQL"], ["Software Engineer"], 4)
    profile["degree_level"] = degree
    result = fit.score({}, {"title": "Software Engineer", "requirements": req}, profile)
    assert any(c.get("type") == "occupation_evidence" and "doctorate" in c["detail"]
               for c in result["hard_constraints"]) == cap
    if cap:
        assert result["score"] <= 49
        assert "doctorate" in result["explanation"]


def test_employer_override_is_scoped_to_verified_host_and_board():
    from services import employer_display
    for path, expected in [
        ("jobs.ashbyhq.com/centerfield/abc", "Centerfield"),
        ("jobs.ashbyhq.com/another/abc", None),
        ("jobs.ashbyhq.com.invalid/centerfield/abc", None),
    ]:
        row = {"employer_name": "BUSINESS INFORMATION TECHNOLOGY SOLUTIONS COM INC D B A ABT SOLUTIONS",
               "apply_link": "https://" + path}
        verdict = employer_display.display_name_for(row)
        assert (verdict or {}).get("name") == expected
