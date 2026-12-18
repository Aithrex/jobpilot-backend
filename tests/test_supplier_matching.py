"""Matching regressions for physical engineering roles and flattened employer feeds."""
import pytest
from _vg_support import assert_in_memory
from services import fit_score as fit, job_inventory_service as inv, inventory_feed, job_ingest_worker as worker

TITLE = "Supplier Development Engineer, Materials and Special Processes (Satellites)"
JD = """Work with suppliers on PPAP, supplier quality, process improvement and SEM/EDS.
BASIC QUALIFICATIONS:
Engineering degree and 1+ years of experience in manufacturing or process engineering (including school projects, clubs, or internships).
Experience with special processes such as thin film coatings or chemical processing.
PREFERRED SKILLS AND EXPERIENCE:
Excel, SQL, Microsoft Office, communication, stakeholder management and problem solving.
ITAR REQUIREMENTS:
To conform to U.S. Government export regulations, applicant must be a U.S. citizen or national, permanent resident (green card holder), refugee, asylee, or be eligible to obtain the required authorizations from the U.S. Department of State."""


@pytest.mark.parametrize("text", [JD, JD.replace("\n", " ")])
def test_scored_as_physical_engineering_and_correctly_sectioned(text):
    req = fit.extract_requirements(text, TITLE)
    assert req["role_family"] == "hardware_engineering"
    assert req["job_level"] == "entry" and req["required_years"] == 1
    assert {"sql", "excel"} <= set(req["preferred_skills"])
    assert not {"sql", "excel", "seo"} & set(req["required_skills"])
    assert {"chemical processing", "ppap", "supplier quality"} <= set(req["required_skills"])
    assert "seo" not in fit.find_skills("SEM/EDS, SEM-EDX")
    assert "seo" in fit.find_skills("SEO and SEM campaigns")
    assert "seo" in fit.find_skills("SEM campaigns")
    assert fit.classify_role("Software Development Engineer") == "software_engineering"


@pytest.mark.parametrize("phrase", ["including internships", "internship experience counts",
                                     "prior internship experience", "internships are accepted"])
def test_prior_experience_is_not_job_type(phrase):
    assert fit.level_from_signals("Engineer", description="1 year of work experience, " + phrase,
                                  required_years=1) == "entry"
    assert fit.level_from_signals("Engineer", description="Summer internship for students") == "intern"
    assert fit.level_from_signals("Engineering Intern", description=phrase) == "intern"


def test_export_authorization_is_a_check_not_a_sponsorship_denial():
    req = fit.extract_requirements(JD, TITLE)
    assert req["work_authorization_restricted"]
    row = {"_requirements": req, "sponsorship": "likely", "h1b_sponsor": True}
    inventory_feed._sponsorship_from_stored_requirements([row])
    assert row["sponsorship"] == "unknown" and not row["h1b_sponsor"]
    result = fit.score({"summary": "I need sponsorship", "skills": ["PPAP", "SQL"]},
                       {"title": TITLE, "requirements": req})
    checks = [c for c in result["hard_constraints"] if c["type"] == "work_authorization"]
    assert checks and checks[0]["status"] == "unknown"
    assert "export" in checks[0]["detail"].lower()
    row["_requirements"] = fit.extract_requirements(JD + "\nWe do not offer visa sponsorship.", TITLE)
    inventory_feed._sponsorship_from_stored_requirements([row])
    assert row["sponsorship"] == "refused"


def test_matching_orders_domain_evidence_above_office_software():
    def score(name, skills):
        profile = {"experience_months": 18, "contact": {"location": "Hawthorne, CA"},
                   "experience": [{"title": name, "bullets": [skills]}],
                   "education": [{"degree": "Bachelor of Science in Engineering"}]}
        return fit.score(profile, {"title": TITLE, "location": "Hawthorne, CA",
                                   "requirements": fit.extract_requirements(JD, TITLE)})["match_score"]

    shared = "SQL, Excel, stakeholder management, problem solving, communication, Microsoft Office"
    qualified = score("Manufacturing Engineer", shared + ", supplier quality, PPAP, SEM/EDS, "
                      "chemical processing, process engineering, thin film coatings, process improvement")
    unrelated = score("Software Engineer", shared + ", Python, process improvement")
    assert qualified >= 75 and unrelated < 65 and qualified > unrelated + 15


def test_reparse_repairs_previously_stored_family(mock_db):
    assert_in_memory(mock_db)
    title = TITLE
    source = "career-pages"
    sid = "example-supplier:123"
    held = inv.upsert_posting({"source": source, "source_job_id": sid, "title": title,
                               "company": "Example", "description": JD, "url": "https://example.com/jobs/123"})
    mock_db.job_postings.update_one({"job_id": held["job_id"]},
                                    {"$set": {"seniority": "intern", "role_family": "software_engineering"}})
    assert worker._persist_requirements(source, sid, held["content_hash"], JD.replace("\n", " "), title)
    doc = inv.get_posting(source, sid)
    assert doc["role_family"] == "hardware_engineering" and doc["seniority"] == "entry"
    assert doc["requirements"]["job_level"] == "entry"
    assert doc["role_family"] in inventory_feed._role_families(["Manufacturing Engineer"], [])


def test_greenhouse_body_preserves_headings():
    from services.ats_providers.util import greenhouse_text
    text = greenhouse_text("&lt;p&gt;Required skills:&lt;/p&gt;&lt;li&gt;Python&lt;/li&gt;\n"
                           "&lt;h3&gt;Preferred qualifications:&lt;/h3&gt;&lt;li&gt;SQL&lt;/li&gt;")
    assert text.splitlines() == ["Required skills:", "Python", "Preferred qualifications:", "SQL"]
