"""Writer versus deterministic scorer, no model or storage calls."""
from copy import deepcopy

import pytest

from services import ats_score, prompt_rules, tailor_quality


JD = {
    "required_skills": ["Python", "SQL", "Docker"],
    "preferred_skills": ["Excel"],
    "responsibilities": ["Create Python pipelines for processing monthly customer payments at scale."],
}
WORK = "Reconciled invoices in Excel to uncover missing vendor payments before each close."


@pytest.mark.parametrize("weak", [
    "Python, SQL, Docker.",
    "  Tech stack: Python, SQL.  ",
    JD["responsibilities"][0],
    "Created Python pipelines processing monthly customer payments at scale.",
])
@pytest.mark.parametrize("section", ["experience", "projects"])
def test_real_work_leads_over_term_lists_and_job_description(weak, section):
    last = "Reviewed the audit report with the billing manager."
    draft = {section: [{"bullets": [weak, last, WORK]}]}
    source = deepcopy(draft)
    result = tailor_quality.optimize(draft, JD)
    assert draft == source
    assert result[section][0]["bullets"] == [WORK, weak, last]
    assert tailor_quality.optimize(result, JD) == result
    # The writer must not hide weak lines or bypass their deductions.
    assert ats_score.score(result, JD)["deductions"] == ats_score.score(source, JD)["deductions"]


@pytest.mark.parametrize("reverse", [True, False])
def test_do_not_lead_with_a_skill_list_when_it_is_the_only_match(reverse):
    lines = ["Reconciled invoices to uncover missing vendor payments before each close.",
             "Python, SQL, Docker."]
    draft = {"experience": [{"bullets": list(reversed(lines)) if reverse else lines.copy()}]}
    assert tailor_quality.optimize(draft, JD)["experience"][0]["bullets"] == lines


def test_repeated_skills_in_short_sections_are_deduplicated_without_losing_evidence():
    draft = {"skills": {"Languages": ["Python", "SQL", "  python  "], "Tools": ["SQL", "Docker"]},
             "experience": [{"bullets": [WORK]}]}
    result = tailor_quality.optimize(draft, JD)
    assert result["skills"] == {"Languages": ["Python", "SQL"], "Tools": ["Docker"]}
    assert result["experience"] == draft["experience"]
    before = ats_score.score(draft, JD)
    after = ats_score.score(result, JD)
    assert after["score"] > before["score"]
    assert after["skills"] == before["skills"]
    assert not any(d["key"] == "repeated" for d in after["deductions"])


def test_a_repeated_skill_cannot_leave_a_section_empty():
    draft = {"skills": {"Languages": ["Python", "SQL"], "Tools": ["Python"]}}
    assert tailor_quality.optimize(draft, JD) == draft


def test_writer_and_augmenter_require_evidence_for_individual_tools():
    system, _ = prompt_rules.augmentation_request("density")
    for instructions in (system, prompt_rules.writer_system()):
        assert "each tool" in instructions and "skills section" in instructions


def test_project_prompt_requires_a_grounded_contribution_and_outcome():
    system = prompt_rules.writer_system()
    assert "problem and the candidate's contribution" in system
    assert "outcome only when documented" in system
    assert "Never repeat the tech stack" in system
    assert "never invent numbers" in system
    assert "145-180 characters" in system
    assert "155-200 characters" in system
