"""Adversarial evidence checks for the local scorer. No models, network or DB."""
from datetime import date

import pytest

from services import ats_score


TODAY = date(2026, 12, 18)
JD = {
    "job_title": "Data Engineer",
    "required_skills": ["Python", "SQL", "AWS", "Docker"],
    "responsibilities": ["Run Python and SQL workloads on AWS"],
}


def _score(lines, jd=JD):
    resume = {
        "contact": {"name": "Taylor", "email": "test@example.org", "phone": "555-0123"},
        "summary": "Data Engineer using Python and SQL to build warehouse jobs.",
        "skills": {"Tools": JD["required_skills"]},
        "experience": [{"title": "Data Engineer", "company": "Example",
                        "dates": "Mar 2022 - Present", "bullets": lines}],
        "education": [{"degree": "BS Computer Science"}],
    }
    return ats_score.score(resume, jd, today=TODAY)


def _component(result, key):
    return next(c for c in result["components"] if c["key"] == key)


@pytest.mark.parametrize("lines", [
    ["Python", "SQL", "AWS", "Docker"],
    ["Tech stack: Python, SQL.", "AWS | Docker 100%"],
    ["Used Python and SQL", "Tools: Docker / AWS"],
])
def test_splitting_keyword_lists_into_short_bullets_cannot_prove_work(lines):
    result = _score(lines)
    assert result["skills"]["proven"] == []
    assert set(result["skills"]["listed_only"]) == set(JD["required_skills"])
    assert any(d["key"] == "skill_dump" for d in result["deductions"])
    assert any(c["key"] == "must_have" for c in result["caps"])
    assert result["score"] <= 65
    assert _component(result, "impact")["points"] == 0
    assert "0 of 1 duties" in _component(result, "nice_to_have")["note"]


def test_a_quantified_list_cannot_count_as_an_outcome_or_a_duty():
    lines = ["Used Python, SQL, AWS and Docker across 50 tools"]
    result = _score(lines)
    assert _component(result, "impact")["points"] == 0
    assert "0 of 1 duties" in _component(result, "nice_to_have")["note"]


def test_copied_metrics_cannot_count_as_impact():
    line = "Deployed 200 Python pipelines processing transactions on AWS for our accounting team"
    result = _score([line], dict(JD, responsibilities=[line]))
    assert any(d["key"] == "copied" for d in result["deductions"])
    assert _component(result, "impact")["points"] == 0


def test_adding_a_quantified_list_never_improves_real_work_or_hides_the_reason():
    line = "Migrated Python jobs to SQL, cutting run time by 30%."
    before = _score([line])
    after = _score([line, "Tech stack: Python, SQL 100%"])
    assert _component(after, "impact")["points"] < _component(before, "impact")["points"]
    assert "skill lists" in _component(after, "impact")["note"]
    assert after["score"] <= before["score"]


def test_short_actions_and_real_results_still_qualify_even_after_a_list():
    result = _score(["Tech stack: Python, SQL.",
                     "Migrated Python jobs to SQL, cutting run time by 30%.",
                     "Deployed Docker on AWS."])
    assert set(result["skills"]["proven"]) == set(JD["required_skills"])
    assert _component(result, "must_have")["points"] == 36 * (1 + 1 + 0.75 + 0.75) / 4
    assert _component(result, "impact")["points"] > 0


def test_project_list_alone_does_not_prove_a_skill():
    resume = {"projects": [{"name": "Warehouse", "bullets": ["Python"]}]}
    assert ats_score.skill_evidence(resume, "Python", TODAY)["tier"] == "listed"
    resume["projects"][0]["bullets"] = ["Automated reconciliation with Python"]
    assert ats_score.skill_evidence(resume, "Python", TODAY)["tier"] == "project"


def test_without_job_criteria_we_still_decline_to_guess_a_score():
    result = _score(["Python"], {})
    assert result["score"] is None
    assert result["band"] == "unavailable"
    assert result["reason"]
