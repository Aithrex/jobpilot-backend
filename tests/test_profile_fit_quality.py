"""Synthetic cross-profile regressions for the personalized board."""
import pytest

from services import fit_score as fit, job_inventory_service as inv


@pytest.mark.parametrize("title,body,evidence", [
    ("Applications Engineer, Vehicle Systems Integration", "", "CAN bus"),
    ("Wafer Yield & Failure Analysis Engineer", "", "wafer fabrication"),
    ("Member of Technical Staff - Audio and Voice AI", "", "speech-to-text"),
    ("Member of Technical Staff - Science, Frontier AI & Robotics", "", "robotics"),
    ("On-Site Applications Engineer", "Process engineering and chemical processing", "rotating equipment"),
    ("Instrument Control Engineer", "", "industrial automation"),
    ("Structural Engineer (EIT)", "", "civil engineering"),
    ("Water Resources Designer", "", "hydrology"),
    ("Industrial Architectural Designer", "", "architectural design"),
    ("Salesforce Apex Senior Technical Lead", "", "Salesforce"),
])
def test_specialty_requires_evidence_even_on_previous_profiles(title, body, evidence):
    req = fit.extract_requirements("Requirements: Python, SQL, Jira, AWS. " + body, title)
    old = dict(req, focus_area=None, score_version="fit-v2.19")
    for row in [old, req]:
        def verdict(extra):
            p = fit.build_resume_profile({"experience": [{"title": "Software Engineer",
                "bullets": ["Python SQL Jira AWS", extra]}]}, target_roles=[title])
            return fit.score({}, {"title": title, "requirements": row}, p)
        miss = verdict("Used voice of the customer to improve monitoring")
        assert any(c["type"] == "occupation_evidence" for c in miss["hard_constraints"])
        assert miss["score"] <= 49
        assert "Same specialty" not in miss["explanation"]
        assert not any(c["type"] == "occupation_evidence" for c in verdict(evidence)["hard_constraints"])
    assert old["focus_area"] is None


def test_major_and_real_voice_work_count_without_treating_any_ai_as_voice():
    for title, extra in [("Structural Engineer", {"education": [{"field_of_study": "civil engineering"}]}),
                         ("Voice AI Engineer", {"projects": [{"bullets": ["Shipped voice walkthroughs on Gemini Live"]}]})]:
        p = fit.build_resume_profile({"skills": ["Python", "SQL"], **extra})
        v = fit.score({}, {"title": title, "description": "Python SQL"}, p)
        assert not any(c["type"] == "occupation_evidence" for c in v["hard_constraints"])


def test_product_context_is_not_the_occupation():
    v = fit.score({}, {"title": "Backend Software Engineer, Vehicle Marketplace",
        "description": "Maintain Python APIs for a vehicle systems team. SQL and AWS."},
        fit._profile_from_skills(["Python", "SQL", "AWS"], ["Software Engineer"]))
    assert not any(c["type"] == "occupation_evidence" for c in v["hard_constraints"])


def test_cloud_and_language_choices_are_each_one_requirement():
    req = fit.extract_requirements("Kubernetes and monitoring. At least one major cloud provider: AWS, GCP, or Azure. "
                                  "Code in a language such as Go, Python, Java, Rust, or similar.", "Site Reliability Engineer")
    req["jd"] = inv._safe_jd_block(req["jd"])
    def verdict(skills):
        return fit.score({}, {"title": "Site Reliability Engineer", "requirements": req},
                         fit._profile_from_skills(["Kubernetes", "monitoring", *skills], ["Site Reliability Engineer"]))
    one = verdict(["GCP", "Python"])
    assert len(one["evidence"]["required_skills"]) == 4
    assert not one["missing_top"]
    assert one["score"] == verdict(["AWS", "GCP", "Azure", "Go", "Python", "Java", "Rust"])["score"]
    assert len(verdict([])["missing_top"]) == 2
    assert " or " in verdict([])["missing_top"][0]
    assert len(req["required_skills"]) == 9


def test_required_skills_without_a_choice_still_count():
    req = fit.extract_requirements("Use AWS, GCP, and Azure. Python and Java.", "Software Engineer")
    assert not req["jd"]["skill_alternatives"]


def test_extract_engineering_work_not_customer_domain_or_hiring_copy():
    req = fit.extract_requirements("We handle collections. Build AI agents on distributed or high-scale backend systems. "
                                   "No finance background required.", "Applied AI, Fullstack")
    assert "accounts receivable" not in req["required_skills"]
    assert {"distributed systems", "ai agents"} <= set(req["required_skills"])
    assert "accounts receivable" in fit.extract_requirements("Manage collections", "Accountant")["required_skills"]


def test_inventory_gaps_only_count_required_skills():
    from services import inventory_feed as feed
    row = {"title": "Software Engineer", "_requirements": fit.extract_requirements(
        "Requirements: Java, Python, Kubernetes.\nPreferred qualifications:\nKafka.", "Software Engineer")}
    feed._score_rows([row], "", [], None, profile={"_profiles": [{"resume_id": "a", "filename": "a",
        "profile": fit._profile_from_skills(["Java", "Python"], ["Software Engineer"])}]})
    assert row["missing_skills"] == ["kubernetes"]

def test_no_false_choices_from_certificates_or_prior_reader():
    req = fit.extract_requirements("Use Azure and Terraform. Certification in Azure Solutions Architect or Terraform Associate is optional.", "Azure Engineer")
    assert not req["jd"]["skill_alternatives"]
    req["jd"].update(v="jd-1.6.0", skill_alternatives=[["azure", "terraform"]])
    v = fit.score({}, {"title": "Azure Engineer", "requirements": req},
                  fit._profile_from_skills(["Terraform"], ["DevOps Engineer"]))
    assert "azure" in v["missing_top"]


def test_hiring_disclaimer_and_ai_tools_do_not_become_occupations():
    req = fit.extract_requirements("Our recruiting team reviews applications. Use AI for code generation/refactoring."
                                   " Build reporting and financial systems.\nMinimum Qualifications\n"
                                   "Java, relational databases and REST APIs.\nPreferred Qualifications\nKafka",
                                   "Software Engineer")
    assert not {"recruiting", "compilers", "reporting"} & set(req["required_skills"])
    assert "java" in req["required_skills"]


def test_named_stack_requires_some_evidence():
    for title, evidence in [(".NET Developer with Angular", "C#"), ("Azure Data Engineer", "Azure Data Factory")]:
        req = fit.extract_requirements("SQL, documentation, distributed systems and Python.", title)
        def verdict(skill):
            return fit.score({}, {"title": title, "requirements": req},
                             fit._profile_from_skills(["SQL", "documentation", "Python", skill], ["Software Engineer"]))
        assert any(c["type"] == "occupation_evidence" for c in verdict("AWS")["hard_constraints"])
        assert not any(c["type"] == "occupation_evidence" for c in verdict(evidence)["hard_constraints"])

def test_specialty_needs_depth_before_a_strong_match():
    title = "Voice AI Engineer"
    req = fit.extract_requirements("3 years required. Python, Java, monitoring, MLflow and A/B testing.", title)
    candidate = fit._profile_from_skills(["Python", "Java", "voice assistants"], ["Software Engineer"], 4)
    candidate.update(experience_skills={"python", "java"}, degree_level=2)
    v = fit.score({}, {"title": title, "requirements": req}, candidate)
    assert any(c["type"] == "specialty_depth" for c in v["hard_constraints"])
    assert v["score"] < 80
    candidate["experience_skills"].update({"monitoring", "mlops", "a/b testing"})
    v = fit.score({}, {"title": title, "requirements": req}, candidate)
    assert not any(c["type"] == "specialty_depth" for c in v["hard_constraints"])


def test_title_technology_gap_does_not_read_as_good_match():
    title = "SME - Azure DevOps, Terraform"
    req = fit.extract_requirements("Azure, Kubernetes and Terraform.", title)
    v = fit.score({}, {"title": title, "requirements": req},
                  fit._profile_from_skills(["Kubernetes", "Terraform"], ["DevOps Engineer"], 5))
    assert any(c["type"] == "title_skill" for c in v["hard_constraints"])
    assert v["score"] < 65

def test_flattened_requirements_do_not_turn_preferred_items_into_gaps():
    req = fit.extract_requirements("QualificationsRequired: Python and SQL Preferred: Docker and Kafka. "
                                   "Required: Kubernetes", "Developer")
    assert set(req["required_skills"]) == {"python", "sql", "kubernetes"}
    assert set(req["preferred_skills"]) == {"docker", "kafka"}


def test_legal_notice_is_not_a_skill_list():
    req = fit.extract_requirements("Build Python APIs. SQL.\n\nAcme is an equal opportunity employer.\n"
                                   "Applicants: ensure exceptional customer service and compliance. "
                                   "Ask your Recruiting Partner for help with onboarding.", "Developer")
    assert set(req["required_skills"]) == {"python", "sql"}


def test_long_programming_language_choice_survives_inventory():
    req = fit.extract_requirements("Experience programming in Python, Ruby, Go, Swift, Java, C++ or similar language. "
                                   "AWS and SQL.", "Software Engineer")
    req["jd"] = inv._safe_jd_block(req["jd"])
    profile = fit._profile_from_skills(["Java", "AWS", "SQL"], ["Software Engineer"])
    v = fit.score({}, {"title": "Software Engineer", "requirements": req}, profile)
    assert set(v["evidence"]["required_skills"]) == {"java", "aws", "sql"}
    assert not v["missing_top"]


def test_choice_does_not_cancel_an_independent_requirement():
    req = fit.extract_requirements("Required: Azure administration. Choose AWS or Azure for a side project.",
                                   "DevOps Engineer")
    v = fit.score({}, {"title": "DevOps Engineer", "requirements": req},
                  fit._profile_from_skills(["AWS"], ["DevOps Engineer"]))
    assert "azure" in v["missing_top"]


def test_at_least_one_without_or_and_following_bullet():
    req = fit.extract_requirements(
        "Experience programming with at least one modern language such as C++, C#, Java, Python, "
        "Golang, PowerShell, Ruby - Experience with PowerShell (preferred), Python, Ruby, or Java",
        "System Development Engineer")
    profile = fit._profile_from_skills(["Java"], ["Software Engineer"])
    v = fit.score({}, {"title": "System Development Engineer", "requirements": req}, profile)
    assert "c++" not in v["missing_top"]
    assert "go" not in v["missing_top"]


def test_mandatory_sentence_after_preferences():
    req = fit.extract_requirements("Python. Preferred: SQL. Must also have PostgreSQL and Java.", "Developer")
    assert {"python", "postgresql", "java"} <= set(req["required_skills"])
    assert req["preferred_skills"] == ["sql"]
