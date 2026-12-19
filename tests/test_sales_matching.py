"""Regression cases from Workday job descriptions, scored entirely offline."""
import pytest

from services import fit_score as fit, job_inventory_service as inv


TITLE = "Regional Sales Consultant"
JD = """Who You'll Work With:
Product Strategy & Development designs the product portfolio.
What You'll Do:
Develop sales and servicing strategy, make sales calls and conduct competitive analysis.
What We're Looking For:
Bachelor's degree and leadership experience
Two years of financial industry experience is preferred
Registered with Series 7 & 63 or 66 licenses
"""
SALES = ["Salesforce", "Prospecting", "Account management"]
DEV = ["Python", "Java", "Docker", "AWS"]


def _score(skills, years=None, title=TITLE, jd=JD):
    return fit.score({}, {"title": title, "description": jd},
                     profile=fit._profile_from_skills(skills, years=years))


@pytest.mark.parametrize("years", [None, 3])
def test_sales_skills_distinguish_title_without_inventing_work_experience(years):
    sales = _score(SALES, years)
    dev = _score(DEV, years)
    assert sales["score"] > dev["score"]
    assert sales["role_alignment"]["source"] == "skills"
    assert sales["eligibility"] == fit.ELIGIBLE
    assert any(c["type"] == "license" and c["status"] == "unknown"
               for c in sales["hard_constraints"])
    assert _score(["CRM", "Leadership"], years)["role_alignment"]["tier"] == "unknown"
    assert _score(["CRM", "Salesforce", "HubSpot"], years)["role_alignment"]["tier"] == "unknown"
    assert _score(SALES, years, "Staff Accountant", "Financial reporting")["role_alignment"]["tier"] == "unknown"


def test_read_actual_duties_instead_of_team_overview():
    req = fit.extract_requirements(JD, TITLE)
    assert "roadmapping" not in req["required_skills"]
    assert "product strategy" not in req["jd"]["additional_skills"]
    assert {"sales strategy", "sales calls", "competitive analysis"} <= set(req["required_skills"])
    assert "roadmapping" in fit.extract_requirements("Own product strategy.", "Product Manager")["required_skills"]
    assert "roadmapping" in fit.extract_requirements(
        "Who you'll work with:\nProduct strategy", "Product Manager")["required_skills"]


@pytest.mark.parametrize("credentials,passed", [
    (["Series 7", "Series 63"], True), (["FINRA Series 7 & 66"], True),
    (["Series 7, 63"], True), (["Series 7"], False), (["Series 66"], False),
    (["Series 7", "63 deals"], False), (["Series 70", "Series 63"], False),
    (["Series 7 and 63 pending"], False), ([], False),
])
def test_license_alternatives_in_structured_resume(credentials, passed):
    v = fit.score({"experience": [{"title": "Sales Representative"}], "skills": SALES,
                   "certifications": credentials}, {"title": TITLE, "description": JD})
    assert (v["eligibility"] == fit.ELIGIBLE) == passed
    assert [c["status"] for c in v["hard_constraints"] if c["type"] == "license"] == [
        "met" if passed else "missing"]


@pytest.mark.parametrize("text", [
    "Series 7 and 63 or 66 preferred", "Preferred qualifications:\nSeries 7 & 63 or 66 licenses",
    "Must obtain Series 7 and 63 or 66 licenses within 90 days.",
    "We sponsor Series 7 and 63 exams.", "Series 7 & 63 or 66 licenses not required",
])
def test_no_license_gate_from_preferences_or_future_registration(text):
    assert not fit.extract_requirements(text, TITLE)["licenses"]


def test_preferred_years_do_not_impose_a_minimum():
    v = _score(SALES, 0)
    assert v["evidence"]["required_years"] is None
    assert not any(c["type"].startswith("experience") for c in v["hard_constraints"])
    assert _score(SALES, 0, jd="Minimum 3 years of sales experience")["evidence"]["required_years"] == 3
    assert "preferred" in v["components"]["experience"]["detail"].lower()


def test_preference_for_a_language_is_not_a_preference_for_the_years():
    jd = "5+ years in software engineering, with hands-on coding ability in Python, Java, or Go preferred."
    req = fit.extract_requirements(jd, "Forward Deployed Engineer")
    assert req["jd"]["experience"]["min_years"] == 5


def test_unknown_registration_is_visible_in_skills_only_card():
    v = _score(SALES)
    assert "Series 7" in v["explanation"][:400]
    assert "Series 7" in v["missing_requirements"][0]
    assert "Series 7" not in str(_score(SALES + ["Series 7 & 66"])["missing_requirements"])
    sparse = fit.score({"skills": SALES}, {"title": TITLE, "description": JD})
    assert sparse["eligibility"] == fit.ELIGIBLE
    assert sparse["score"] == v["score"]


def test_bare_developer_needs_evidence_of_software():
    req = fit.extract_requirements("Manage land acquisition and zoning.", "Senior Developer 1")
    assert req["role_family"] != "software_engineering"
    assert fit.classify_role("Real Estate Developer") != "software_engineering"


def test_unknown_domain_does_not_turn_into_sales_experience():
    assert _score(["Salesforce", "Outbound"])["role_alignment"]["tier"] == "unknown"
    assert _score(["Salesforce", "Sales calls"])["role_alignment"]["source"] == "skills"


def test_skill_only_profile_cannot_clear_an_unverified_registration():
    v = _score(["Sales strategy", "Competitive analysis", "Sales calls", "Leadership"])
    assert v["score"] < 65
    assert v["eligibility"] == fit.ELIGIBLE
    assert v["hard_constraints"][0]["status"] == "unknown"


def test_distinct_applied_evidence_and_registrations_rank_above_listed_skills():
    skills = ["Sales strategy", "Sales calls", "Competitive analysis", "Leadership"]
    v = fit.score({"experience": [{"title": "Sales Consultant", "bullets": [", ".join(skills)]}],
                   "certifications": ["Series 7 and 63"], "education": [{"degree": "Bachelor of Arts"}]},
                  {"title": TITLE, "description": JD})
    assert v["score"] > _score(skills + ["Series 7 and 63"])["score"]
    assert v["score"] >= 80


def test_legacy_stored_licenses_survive_normalized_keys():
    req = fit.extract_requirements("Current RN license required.", "Registered Nurse")
    old = dict(req, score_version="fit-v2.12", licenses=[{"key": "rn-license", "label": "RN license"}])
    v = fit.score({"skills": DEV}, {"title": "Registered Nurse", "requirements": old})
    assert any(c["type"] == "license" and c["status"] == "missing" for c in v["hard_constraints"])


@pytest.mark.parametrize("title,description", [
    ("Staff Engineer, Analog Design Engineering", "Analog circuit design"),
    ("Principal Engineer, Utility", "Utility-scale solar and battery projects"),
    ("Senior Performance Engineer", "Troubleshoot photovoltaic plants and grid-scale battery storage"),
    ("Customer Engineer", "As a Field Service Engineer you maintain semiconductor equipment."),
    ("Staff Applications Engineer - Power", "Power system design and development"),
    ("Senior Engineer Cleanliness & Contamination Control", "Cleanroom equipment"),
    ("Staff System Applications Engineer", "Design analog circuits and lidar at a semiconductor firm"),
    ("Staff System Applications Engineer", "Semiconductor applications. Analyze signal chains using RF cascade concepts."),
])
def test_physical_engineers_are_not_matched_as_software(title, description):
    req = fit.extract_requirements(description, title)
    assert req["role_family"] == "hardware_engineering"
    assert fit.effective_role_family(req, title) == "hardware_engineering"
    tax = fit.job_taxonomy({}, req, title)
    assert not set(tax["role_families"]) & {"software_engineering", "technical_leadership", "solutions_engineering"}


@pytest.mark.parametrize("title", ["Senior .NET Developer", "Senior Middleware Engineer (Hybrid)",
                                   "Software Engineer, Analog Design Tools", "Forward Deployed Engineer"])
def test_software_roles_remain_retrievable(title):
    assert inv.role_family_of(title) == "software_engineering"
    assert fit.extract_requirements("Develop cloud software for semiconductor equipment.", title)[
        "role_family"] == "software_engineering"
