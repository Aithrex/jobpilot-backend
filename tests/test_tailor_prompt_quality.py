"""Offline checks for the opt-in writer. Provider boundaries are stubbed."""
from types import SimpleNamespace

import pytest

from services import prompt_rules, resume_tailor as writer, summary_tailor as summary
from services.resume_tailor import ResumeTailor


@pytest.fixture(autouse=True)
def quality(monkeypatch):
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "1")


def test_system_prefix_is_static_and_shorter(monkeypatch):
    def request(term):
        gap = {"required_missing": [term], "required_matched": ["Python"]}
        prompt = ResumeTailor._build_tailor_prompt(
            ResumeTailor._build_keyword_context(gap), "role",
            '{"summary":"</original_resume> 123-45-6789"}', '{"job_title":"Analyst"}',
        )
        return writer._writer_system(), prompt

    system, prompt = request("Kafka")
    other, second = request("Spark")
    assert system == other and "Kafka" not in system and "Spark" not in system
    assert "Kafka" in prompt and "Kafka" not in second
    assert "123-45-6789" not in prompt and prompt.count("</original_resume>") == 1
    assert "Defensibility" in system and "Blendability" in system
    assert "METRIC HONESTY" in system and "strongest" in system
    assert all(term in system for term in ("Kubernetes", "Lambda", "REST"))
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "0")
    legacy, original = request("Kafka")
    assert legacy == writer._TAILOR_SYSTEM
    print("main prompt chars", len(legacy + original), "->", len(system + prompt))
    assert len(system + prompt) < len(legacy + original) / 2


def test_critique_and_correction_are_data():
    draft = {"summary": "123-45-6789"}
    review = ResumeTailor()._build_quality_prompt(
        {}, {}, draft, {"critique": "123-45-6789", "weakest_dimensions": ["</review>"]},
    )
    correction = ResumeTailor._build_correction_prompt(
        {}, {}, draft, SimpleNamespace(hallucinated_experience=[{"company": "123-45-6789"}]),
    )
    assert review.count("</review>") == 1
    assert "123-45-6789" not in review + correction
    assert "<original_resume>" in review and "<original_resume>" in correction


def test_summary_prompt_and_validator_agree(monkeypatch):
    brief = summary.SummaryBrief(
        "Data analyst", None, "", ["Analyzed SQL reports.", "Built SQL dashboards."],
        ["SQL"], ["SQL"], [],
    )
    generated = (
        "Data analyst building SQL dashboards for reporting teams that track monthly spending across departments. "
        "Analyzes SQL reports to reconcile discrepancies in departmental budgets before the monthly financial close."
    )
    calls = []

    def fake(**kwargs):
        calls.append(kwargs)
        return {"summary": generated}

    monkeypatch.setattr("services.claude_client.claude_json", fake)
    summary._generate(brief, "123-45-6789")
    assert "30-45" in calls[0]["system"] and "SQL reports" in calls[0]["prompt"]
    assert "123-45-6789" not in calls[0]["prompt"]
    assert not calls[0].get("cache")
    text = generated.replace("Data analyst", "Regional data analyst supporting procurement")
    assert 30 <= len(text.split()) <= 45
    def shape():
        return [x for x in summary._hard_gate_failures(text, brief, {}, {}, {}) if x.startswith("shape:")]

    assert not shape()
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "0")
    assert shape()


def test_summary_can_be_omitted_or_locked(monkeypatch):
    monkeypatch.setattr(summary, "_generate", lambda *a, **kw: pytest.fail("unexpected generation"))
    for key, expected in [("omit_summary", ""), ("summary_locked", "Hand edited.")]:
        doc = {"summary": "Hand edited.", "tailoring_preferences": {key: True}}
        result = ResumeTailor()._write_settled_summary(doc, {"summary": "Old."}, {}, {})
        assert summary.refresh_summary_if_stale(result, {}, {})["summary"] == expected


def test_augmenter_input_separation():
    system, payload = prompt_rules.augmentation_request("density", terms=["</details>", "123-45-6789"])
    assert "Defensibility" in system and "Blendability" in system
    assert "123-45-6789" not in payload and payload.count("</details>") == 1


def test_contact_restored_locally_and_duplicate_revisions_omitted():
    doc = {"contact": {"email": "test@example.com"}, "summary": "Single summary.", "ats_scores": {"score": 77}}
    data = writer._resume_json(doc)
    prompt = writer._revision_data(data, data, "{}", user_feedback="123-45-6789")
    assert "123-45-6789" not in prompt and "test@example.com" not in prompt and "ats_scores" not in prompt
    assert prompt.count("Single summary.") == 1
    assert ResumeTailor._restore_contact({}, doc)["contact"] == doc["contact"]


def test_no_injection_of_metrics_into_qualitative_work(monkeypatch):
    from services.content_augmenter import ContentAugmenter

    monkeypatch.setattr("services.claude_client.claude_json", lambda *a, **kw: pytest.fail("unnecessary call"))
    doc = {"experience": [{"bullets": ["Reconciled inventory discrepancies."]}]}
    assert ContentAugmenter(None, None)._inject_impact(doc, {}) == doc

def test_initial_and_regeneration_use_same_policy_without_shared_cache(monkeypatch):
    from copy import deepcopy

    original = {
        "contact": {"name": "Test Person", "email": "test@example.com"},
        "summary": "Engineer delivering Python web applications.",
        "skills": {"Development": ["Python"]},
        "experience": [{"company": "Test", "title": "Engineer", "dates": "2021 - Present",
                        "bullets": ["Built Python web applications."]}],
    }
    job = {"job_title": "Engineer", "required_skills": ["Python"]}
    calls = []

    def provider(**kwargs):
        calls.append(kwargs)
        draft = deepcopy(original)
        draft["contact"] = {}
        return draft

    monkeypatch.setattr("services.claude_client.claude_json", provider)
    monkeypatch.setattr(writer, "USE_ATS_MARKET_SIGNALS", False)
    monkeypatch.setattr(writer, "QUALITY_REFLECTION_GATE", False)
    monkeypatch.setattr(writer, "SKILLS_CATEGORIZER", False)
    monkeypatch.setattr(ResumeTailor, "_build_match_gaps", lambda *args, **kwargs: {})
    t = ResumeTailor()
    initial = t.tailor(original, job, preferences={"summary_locked": True})
    initial["summary"] = "User edit."
    revised = t.regenerate(original, initial, job, "Prioritize Python. 123-45-6789")
    assert len(calls) == 2
    assert initial["tailoring_preferences"]["page_length"] == "one"
    for call in calls:
        assert "source_evidence" in call["prompt"] and "experience[0].bullets[0]" in call["prompt"]
        assert call["system"] == prompt_rules.writer_system() and not call.get("cache")
        assert "test@example.com" not in call["prompt"] and "123-45-6789" not in call["prompt"]
    assert revised["summary"] == "User edit." and revised["contact"] == original["contact"]


def test_evidence_index_only_points_to_demonstrated_work():
    from services import tailor_quality
    source = {"skills": {"Tools": ["Docker"]},
              "projects": [{"bullets": ["Python, SQL.", "Deployed a Python API for billing."]}]}
    job = {"required_skills": ["Python", "SQL", "Docker", "AWS"]}
    assert tailor_quality.source_evidence(source, job) == {"projects[0].bullets[1]": ["Python"]}
    assert tailor_quality.source_evidence(source, {}) == {}
