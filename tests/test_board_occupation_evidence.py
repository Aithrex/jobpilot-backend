"""Regression tests for role discovery and fit on full-description boards."""
import re

import pytest

from services import fit_score as fs
from services import inventory_feed as feed
from services import job_inventory_service as inv


@pytest.mark.parametrize("title,family", [
    ("AI Agentic Engineer", "data_science"),
    ("AI Frameworks Engineer", "data_science"),
    ("AI Deep Learning and Image Processing Engineer", "data_science"),
    ("Security Observability Engineer", "devops"),
    ("Workday Integration Developer", "software_engineering"),
    ("Salesforce Integrations Developer", "software_engineering"),
])
def test_specialist_titles_reach_software_profiles_even_with_stale_requirements(title, family):
    assert re.search(feed._neighbor_titles(["software_engineering"]), title, re.I)
    assert inv.role_family_of(title) == family
    req = dict(fs.extract_requirements("Python, Docker and SQL.", title),
               role_family="hr", score_version="fit-v2.16")
    assert fs.effective_role_family(req, title) == family
    assert "python" in fs._prepare_job({"title": title, "requirements": req})["reqs"]["required_skills"]


def test_shared_operational_skills_do_not_prove_property_management():
    title = "Leasing Manager (Floating), Multifamily"
    req = dict(fs.extract_requirements("Minimum qualifications: documentation and monitoring.", title),
               role_family="operations", required_skills=["compliance", "documentation", "monitoring", "customer service"])
    for background, capped in [("Software Engineer", True), ("Property Manager", False)]:
        result = fs.score_one(title=title, job={"requirements": req}, resume_titles=[background],
                              resume_skills=req["required_skills"][:3], resume_years=5)
        assert any(c["type"] == "occupation_evidence" for c in result["hard_constraints"]) == capped
        if capped:
            assert result["match_score"] < 50


@pytest.mark.parametrize("title,family", [
    ("Meat Clerk", "retail"), ("Floral Designer", "retail"),
    ("Overnight Stock Assistant Manager", "retail"), ("Fast & Fresh Clerk", "retail"),
    ("Market Grille Cook", "hospitality"), ("harmacy Technician, Certified", "allied_health"),
    ("Cloud Network Engineer, Mid", "devops"),
    ("Data and Integration Architect", "software_engineering"),
    ("Data & Integration Architect", "software_engineering"),
])
def test_occupation_beats_hr_boilerplate(mock_db, title, family):
    req = fs.extract_requirements("Contact Human Resources for an accommodation.", title)
    assert req["role_family"] == family
    assert inv.role_family_of(title) == family
    mock_db.job_postings.insert_one(dict(source="workday", source_job_id=title,
                                         content_hash="c" * 64, title_raw=title, role_family="hr"))
    try:
        inv.mark_requirements_parsed("workday", title, "c" * 64, req)
        assert mock_db.job_postings.find_one({"source_job_id": title})["role_family"] == family
    finally:
        mock_db.job_postings.delete_one({"source_job_id": title})


def test_ambiguous_integration_needs_software_duties():
    assert fs.extract_requirements("Design APIs and enterprise middleware.",
                                   "Integration Architect")["engineering_specialty"] == "architecture"
    assert not fs.extract_requirements("Integrate avionics and antennas.",
                                       "Hardware Integration Architect")["engineering_specialty"]
    assert fs.classify_role("HR Coordinator") == "hr"
    assert fs.classify_role("Law Clerk") != "retail"
    assert fs.extract_requirements("Contact Human Resources for interview accommodations.",
                                   "Evening Associate")["role_family"] != "hr"
    assert fs.extract_requirements("Join our team as a Human Resources specialist.",
                                   "Associate II")["role_family"] == "hr"


def test_stored_technical_category_cannot_hide_architecture():
    title = "Data and Integration Architect"
    req = dict(fs.extract_requirements("SQL, Java and Python", title),
               role_family="hardware_engineering", engineering_specialty=None, score_version="fit-v2.15")
    result = fs.score_one(title=title, resume_titles=["Backend Engineer"],
                          resume_skills=["Python", "Java", "SQL"], resume_years=10,
                          job={"requirements": req, "tech": {"role_families": ["semiconductor"]}})
    assert result["evidence"]["job_role_family"] == "software_engineering"
    assert "architecture" in result["job_taxonomy"]["role_specialties"]
    assert "sql" in result["evidence"]["required_skills"]
    assert req["role_family"] == "hardware_engineering"


def test_retrieve_stale_families_for_the_right_audience():
    for family, title in [("software_engineering", "Data and Integration Architect"),
                          ("devops", "Cloud Network Engineer, Mid"),
                          ("data_engineering", "Data & Integration Architect"),
                          ("retail", "Bakery Clerk"), ("hospitality", "Market Grille Cook")]:
        pattern = feed._neighbor_titles([family])
        assert pattern and re.search(pattern, title, re.I)
    assert not re.search(feed._neighbor_titles(["devops"]), "Hardware Integration Architect", re.I)
    assert not feed._neighbor_titles(["hr"])


def test_unconfirmed_occupation_no_required_overlap():
    req = dict(fs.extract_requirements("Patient care and scheduling. 2 years of experience.",
                                       "Special Unit Coordinator"),
               role_family="physician", required_skills=["scheduling", "patient care", "communication"])
    result = fs.score_one(title="Special Unit Coordinator", job={"requirements": req},
                          resume_titles=["Software Engineer"], resume_years=4,
                          resume_skills=["Python", "Docker", "SQL"])
    assert result["match_score"] < 50
    assert any(c["type"] == "occupation_evidence" for c in result["hard_constraints"])
    assert result["eligibility"] == "eligible"


def test_transferable_skills_alone_cannot_establish_a_different_occupation():
    req = dict(fs.extract_requirements("Sales calls with customers.", "Account Executive"),
               required_skills=["excel", "recruiting", "sales calls", "negotiation"])
    profile = fs._profile_from_skills(["Excel", "Recruiting", "Workday"], ["HR Coordinator"], 5)
    # Sparse profiles with a known legacy family but no technical taxonomy.
    profile["tech"] = {}
    res = fs.score_one(title="Account Executive", job={"requirements": req}, profile=profile)
    assert res["match_score"] < 50
    assert any(c["type"] == "occupation_evidence" for c in res["hard_constraints"])


def test_one_shared_admin_skill_does_not_establish_store_management():
    req = dict(fs.extract_requirements("Payroll and budgeting. 2 years.", "Store Manager"),
               required_skills=["reporting", "budgeting", "payroll", "leadership", "communication"])
    profile = fs._profile_from_skills(["Reporting", "Payroll", "Workday"], ["HR Coordinator"], 5)
    profile["tech"] = {}
    res = fs.score_one(title="Store Manager", job={"requirements": req}, profile=profile)
    assert res["match_score"] < 50
    assert any(c["type"] == "occupation_evidence" for c in res["hard_constraints"])


@pytest.mark.parametrize("skills", [[], ["java"], ["java", "go", "rust"]])
def test_no_weak_evidence_cap_on_aligned_role(skills):
    req = dict(fs.extract_requirements("Write Java services.", "Backend Engineer"),
               required_skills=skills)
    verdict = fs.score_one(title="Backend Engineer", job={"requirements": req},
                           resume_titles=["Backend Engineer"], resume_skills=["Python"])
    assert all(c["type"] != "occupation_evidence" for c in verdict["hard_constraints"])
