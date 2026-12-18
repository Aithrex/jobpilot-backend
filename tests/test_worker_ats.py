"""Background ATS and the user-requested rescore must agree. Offline only."""
from types import SimpleNamespace

import pytest

from services import ats_score, pdf_ats_check, resume_service as rs
from services.resume_scorer import ResumeScorer


JD = {"job_title": "Engineer", "required_skills": ["Python", "SQL", "Docker"]}
RESUME = {"skills": {"Languages": ["Python", "SQL", "Docker"]},
          "experience": [{"company": "Example", "title": "Engineer", "dates": "2020 - Present",
                          "bullets": ["Built Python services on Docker for 30 teams"]}],
          "contact": {"name": "Example", "email": "x@example.org"}}


@pytest.mark.parametrize("stub", [True, False])
def test_score_saved_before_browser_settlement(mock_db, stub):
    if stub:
        mock_db.tailoring_records.insert_one(
            {"user_email": "a@example.org", "record_id": "stub", "source_job_id": "job"})
    score = {"overall": 76, "ats_before": {"score": 47}}
    rid = rs._persist_tailoring_record("a@example.org", {}, "", JD, RESUME,
                                       "extract_and_tailor", source_job_id="job", ats_scores=score)
    if stub:
        assert rid == "stub"
    row = mock_db.tailoring_records.find_one({"record_id": rid})
    assert row["ats_scores"] == row["versions"][0]["ats_scores"] == score
    assert "ats_scores" not in row["tailored_resume"]


def test_attached_assessment_reused_without_rescoring(monkeypatch):
    from services import assessment_service
    monkeypatch.setattr(assessment_service, "enabled", lambda: True)
    assessment = {"schema_version": 4, "overall": None}
    assert rs._draft_scores(None, {"ats_scores": assessment}, JD, RESUME) == assessment


def test_draft_survives_failed_scoring(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive")
    svc = SimpleNamespace(scorer=SimpleNamespace(score=fail))
    assert rs._draft_scores(svc, RESUME, JD, RESUME) is None


def test_exception_never_substitutes_keyword_coverage(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive")
    monkeypatch.setattr(ats_score, "score", fail)
    scores = ResumeScorer().score(RESUME, JD)
    assert scores["keyword_match"] > 0
    assert scores["overall"] is None and scores["overall_unavailable"]
    assert scores["ats"]["reason"] and "sensitive" not in str(scores)


def test_pdf_checker_failure_is_visible(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("sensitive")
    monkeypatch.setattr(pdf_ats_check, "check_pdf_parseability", fail)
    scores = ResumeScorer().score(RESUME, JD, pdf_bytes=b"sample")
    assert scores["pdf_parseable_score"] is None
    assert scores["overall"] is None
    assert "PDF" in scores["ats"]["reason"]
