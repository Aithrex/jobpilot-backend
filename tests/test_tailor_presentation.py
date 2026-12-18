from copy import deepcopy

import pytest

from services import tailor_quality as quality

JD = {"required_skills": ["Python"], "preferred_skills": ["PostgreSQL"]}
DRAFT = {
    "skills": {"Languages": [f"Skill {i}" for i in range(45)] + ["Python", "PostgreSQL"]},
    "experience": [{"title": "Developer", "company": "A", "dates": "2022 - Present",
                    "bullets": ["Prepared the weekly release notes for the operations team.",
                                "Built Python tests to validate the monthly billing exports."]}],
}


def test_local_pass_retains_terms_and_original():
    source = deepcopy(DRAFT)
    result = quality.optimize(source, JD)
    assert source == DRAFT
    assert result["experience"][0]["bullets"][0].startswith("Built Python")
    assert len(result["skills"]["Languages"]) == 40
    assert {"Python", "PostgreSQL"} <= set(result["skills"]["Languages"])
    assert quality.optimize(result, JD) == result


@pytest.mark.parametrize("key", ["locked_fact_ids", "omitted_fact_ids", "locked_skills"])
def test_respects_locks(key):
    source = dict(DRAFT, tailoring_preferences={key: ["locked"]})
    assert quality.optimize(source, JD) == source


def test_unknown_job_keeps_original():
    assert quality.optimize(DRAFT, {}) == DRAFT


def test_no_automatic_change_to_pins():
    draft = deepcopy(DRAFT)
    draft["experience"][0]["pinned_bullets"] = [draft["experience"][0]["bullets"][0]]
    assert quality.optimize(draft, JD)["experience"] == draft["experience"]


def test_export_regression_restores_unmodified_draft(monkeypatch):
    from services.content_manifest import build_manifest

    draft = deepcopy(DRAFT)
    draft["content_manifest"] = build_manifest(draft).to_dict()
    monkeypatch.setattr(quality, "_export_ok", lambda *args: False)
    assert quality.finalize_selected(draft, JD, object()) is draft


@pytest.mark.parametrize("rollout,editing", [(False, False), (True, False), (True, True)])
def test_verification_sees_the_final_order(monkeypatch, rollout, editing):
    from types import SimpleNamespace
    from services import content_selection, resume_service, summary_tailor

    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", str(rollout))
    monkeypatch.setattr(summary_tailor, "refresh_summary_if_stale", lambda r, *args: r)
    monkeypatch.setattr(resume_service, "_apply_visibility_patch", lambda r, *args: r)
    monkeypatch.setattr(content_selection, "select_resume_content", lambda r, **kwargs: r)
    monkeypatch.setattr(resume_service, "_attach_screener", lambda *args: None)
    calls = []

    def inspect(result, *args, **kwargs):
        calls.append(result["experience"][0]["bullets"][0])
        return {"status": "skipped"}

    monkeypatch.setattr(resume_service, "_attach_verification", inspect)
    monkeypatch.setattr(quality, "finalize_selected", lambda r, jd, renderer: quality.optimize(r, jd))
    service = SimpleNamespace(augmenter=SimpleNamespace(augment=lambda r, *args, **kwargs: r))
    result = resume_service._finalize_tailored_result(
        service, "", deepcopy(DRAFT), DRAFT, JD, preserve_edits=editing,
    )
    assert calls == [result["experience"][0]["bullets"][0]]
    assert calls[0].startswith("Built Python") == (rollout and not editing)



def test_rollout_scores_without_model_even_if_legacy_reviews_enabled(monkeypatch):
    from services import ats_score, resume_scorer, resume_tailor
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "1")
    monkeypatch.setenv("ATS_AI_REVIEW_ENABLED", "true")
    monkeypatch.setenv("EVIDENCE_TAILORING_ENABLED", "false")
    monkeypatch.setenv("ASSESSMENT_V2_ENABLED", "false")
    monkeypatch.setattr(resume_tailor, "QUALITY_REFLECTION_GATE", True)

    def unexpected(*args, **kwargs):
        pytest.fail("model judging must stay off")

    monkeypatch.setattr(resume_scorer.ResumeScorer, "_ai_scores", unexpected)
    monkeypatch.setattr(resume_tailor.ResumeTailor, "_judge_quality", unexpected)
    draft = resume_tailor.ResumeTailor()._finalize_with_quality(lambda r: r, DRAFT, DRAFT, JD)
    scores = resume_scorer.ResumeScorer().score(draft, JD)
    assert scores["ats"]["score"] == ats_score.score(draft, JD)["score"]
