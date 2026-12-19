"""Marking a saved job Applied must move the Apply → Tracker card too.

Listing Apply used to write only saved_jobs. Tracker reads tailoring_records
(application.status). Single-job tailor never stored source_job_id, so the
kanban stayed on Draft (or Interested, which the UI also buckets as Draft).
"""
from datetime import datetime, timezone

from services.job_service import JobService, _norm_job_label


USER = "tracker-sync@example.com"
JOB_ID = "career-pages:req-42"


def _posting():
    return {
        "job_id": JOB_ID,
        "title": "Platform Engineer",
        "company": "Acme Corp",
        "apply_link": "https://acme.example/apply/42",
    }


def test_norm_job_label_ignores_punctuation():
    assert _norm_job_label("Acme Corp") == _norm_job_label("acme-corp")


def test_matching_role_is_not_evidence_of_the_same_posting(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.touch_pipeline(_posting(), USER, "applied")
    second = dict(_posting(), job_id="career-pages:req-99", apply_link="https://acme.example/apply/99")
    svc.touch_pipeline(second, USER, "applied")
    svc.update_saved_job(JOB_ID, status="rejected", user_email=USER)
    rows = list(mock_db.tailoring_records.find({"user_email": USER}))
    assert {r["source_job_id"]: r["application"]["status"] for r in rows} == {
        JOB_ID: "rejected", "career-pages:req-99": "applied",
    }


def test_applied_saved_job_moves_unlinked_tailoring_record(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.save_job(_posting(), user_email=USER)
    mock_db["tailoring_records"].insert_one({
        "record_id": "rec-1",
        "user_email": USER,
        "jd_analysis": {"job_title": "Platform Engineer", "company": "Acme Corp"},
        "application": {"status": "draft"},
        "created_at": datetime.now(timezone.utc),
    })

    svc.update_saved_job(JOB_ID, status="applied", user_email=USER)

    rec = mock_db["tailoring_records"].find_one({"record_id": "rec-1"})
    assert rec["application"]["status"] == "applied"
    assert rec["source_job_id"] == JOB_ID


def test_does_not_downgrade_interviewing_tracker_card(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.save_job(_posting(), user_email=USER)
    mock_db["tailoring_records"].insert_one({
        "record_id": "rec-2",
        "user_email": USER,
        "source_job_id": JOB_ID,
        "jd_analysis": {"job_title": "Platform Engineer", "company": "Acme Corp"},
        "application": {"status": "interviewing"},
        "created_at": datetime.now(timezone.utc),
    })

    svc.update_saved_job(JOB_ID, status="applied", user_email=USER)

    rec = mock_db["tailoring_records"].find_one({"record_id": "rec-2"})
    assert rec["application"]["status"] == "interviewing"


def test_applied_without_existing_record_creates_stub(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.touch_pipeline(_posting(), USER, "applied")
    rec = mock_db["tailoring_records"].find_one({"source_job_id": JOB_ID})
    assert rec is not None
    assert rec["application"]["status"] == "applied"
    assert rec["application"]["resume_used"] == "base"
    assert rec.get("tailored_resume") in (None, {})


def test_save_lands_in_saved_column(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.save_job(_posting(), user_email=USER)
    rec = mock_db["tailoring_records"].find_one({"source_job_id": JOB_ID})
    assert rec["application"]["status"] == "saved"


def test_opened_promotes_saved_to_draft(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.touch_pipeline(_posting(), USER, "saved")
    svc.touch_pipeline(_posting(), USER, "opened")
    rec = mock_db["tailoring_records"].find_one({"source_job_id": JOB_ID})
    assert rec["application"]["status"] == "draft"


def test_tailor_merges_into_existing_stub(mock_db):
    mock_db["saved_jobs"].delete_many({})
    mock_db["tailoring_records"].delete_many({})
    svc = JobService()
    svc.touch_pipeline(_posting(), USER, "applied")
    from services.resume_service import _persist_tailoring_record

    _persist_tailoring_record(
        USER,
        {"filename": "base.pdf"},
        "JD text",
        {"job_title": "Platform Engineer", "company": "Acme Corp"},
        {"summary": "tailored"},
        "extract_and_tailor",
        source_job_id=JOB_ID,
    )
    recs = list(mock_db["tailoring_records"].find({"user_email": USER}))
    assert len(recs) == 1
    rec = recs[0]
    assert rec["application"]["status"] == "applied"
    assert rec["application"]["resume_used"] == "tailored"
    assert rec["tailored_resume"]["summary"] == "tailored"

