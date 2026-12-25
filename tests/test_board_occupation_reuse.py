"""The shared occupation read never includes profile or eligibility evidence."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from services import fit_score as fs, inventory_feed as feed


@pytest.fixture(autouse=True)
def reset_cache():
    fs._inventory_occupation.cache_clear()
    yield
    fs._inventory_occupation.cache_clear()


@pytest.mark.parametrize("title,skills,specialty", [
    ("Technical Program Manager, Machine Learning Infrastructure", ["python"], None),
    ("Electrical Engineering Intern", ["plc"], None),
    ("Senior Mechanical Engineer (Hardware)", [], None),
    ("Data Science Intern", ["r", "sql"], None),
    ("Integration Architect", ["apis"], "architecture"),
    ("Distribution Planning Engineer", ["electrical"], "physical_engineering"),
    ("Coding Compliance Auditor", ["icd-10-cm"], None),
    ("Engineer", ["kubernetes", "terraform"], None),
    ("Facilities Technician", ["java"], None),
])
def test_board_lookup_matches_full_classifier_for_concurrent_consumers(title, skills, specialty):
    req = dict(required_skills=skills, engineering_specialty=specialty, required_years=5)
    baseline = fs.job_taxonomy({}, req, title)
    assert baseline["source"] == "derived"
    def lookup(_):
        return fs.job_taxonomy({"_inventory": True}, req, title)

    assert lookup(None) == baseline
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(pool.map(lookup, range(32)))
    assert all(r == baseline for r in results)
    results[0]["role_families"].append("modified")
    assert lookup(None) == baseline
    assert fs._inventory_occupation.cache_info().hits == 33


def test_job_text_and_stored_tech_take_the_normal_paths():
    req = dict(required_skills=["python"])
    for extra in ({"description": "Java applications"}, {"jd_text": "Writing Java"},
                  {"tech": {"role_families": ["saved"]}}):
        assert fs.job_taxonomy(dict(extra, _inventory=True), req, "Engineer") == fs.job_taxonomy(extra, req, "Engineer")
    assert fs._inventory_occupation.cache_info().currsize == 0


def test_classification_inputs_are_distinct_and_cache_size_is_bounded():
    for title, skills, specialty in [
        ("Engineer", ["aws"], None), ("Engineer", ["plc"], None),
        ("Engineer", ["plc"], "hardware_engineering"), ("Design Engineer", ["plc"], None),
    ]:
        req = {"preferred_skills": skills, "engineering_specialty": specialty}
        assert fs.job_taxonomy({"_inventory": True}, req, title) == fs.job_taxonomy({}, req, title)
    fs.job_taxonomy({"_inventory": True}, {"required_skills": ["x" * 10000]}, "Engineer")
    info = fs._inventory_occupation.cache_info()
    assert info.currsize == 4
    assert 0 < info.maxsize <= 16384


def test_personalization_is_recomputed_on_cache_hits():
    title = "Software Engineer"
    req = fs.extract_requirements("3 years of experience with Python, Docker and AWS.", title)
    def score(skills):
        profile = fs._profile_from_skills(skills, ["Software Engineer"], 3)
        rows = [{"title": title, "_requirements": req}]
        feed._score_rows(rows, "", [], None, profile={"_profiles": [{"profile": profile}]})
        return rows[0]

    first = score(["python", "docker", "aws"])
    second = score(["plc", "revit"])
    assert first["matched_skills"] != second["matched_skills"]
    assert fs._inventory_occupation.cache_info().hits == 1
    assert score(["python", "docker", "aws"]) == first
