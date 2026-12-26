"""Keep inventory scans away from interactive Gunicorn threads."""
from concurrent.futures import Future
from concurrent.futures.process import BrokenProcessPool
import os
from unittest.mock import Mock

import pytest

from services import resume_service as rs


@pytest.mark.parametrize("job_type,isolated", [
    ("workday_jobs", True), ("career_pages", True),
    ("mnc_jobs", False), ("upload_parse", False),
])
def test_dispatch(monkeypatch, job_type, isolated):
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("ISOLATE_INVENTORY_SCANS", "1")
    threads = Mock()
    monkeypatch.setattr(rs, "_async_pool", lambda: threads)
    from services import board_process as bp
    scans = Mock()
    monkeypatch.setattr(bp, "submit", scans)
    payload = {"user_email": "a@example.com", "titles": ["Engineer"]}
    rs.ResumeService.invoke_async("job-1", job_type, payload)
    if isolated:
        scans.assert_called_once_with("job-1", job_type, payload)
        threads.submit.assert_not_called()
    else:
        threads.submit.assert_called_once_with(rs._process_job, "job-1", job_type, payload)
        scans.assert_not_called()


def test_without_opt_in_dispatches_in_process(monkeypatch):
    monkeypatch.delenv("ISOLATE_INVENTORY_SCANS", raising=False)
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    pool = Mock()
    monkeypatch.setattr(rs, "_async_pool", lambda: pool)
    rs.ResumeService.invoke_async("id", "career_pages", {})
    pool.submit.assert_called_once_with(rs._process_job, "id", "career_pages", {})


def test_real_pool_uses_one_separate_lower_priority_process():
    from services import board_process as bp
    # Child does no database work and never imports the production gateway.
    with bp._new_pool() as pool:
        ids = [pool.submit(os.getpid) for _ in range(4)]
        children = {f.result(timeout=30) for f in ids}
        assert len(children) == 1 and os.getpid() not in children
        if hasattr(os, "nice"):
            assert pool.submit(os.nice, 0).result(timeout=10) >= min(os.nice(0) + 8, 19)


def test_broken_worker_replaced_and_failed_job_settled_once(monkeypatch, mock_db):
    from services import board_process as bp
    old = Mock()
    old.submit.side_effect = BrokenProcessPool()
    monkeypatch.setattr(bp, "_pool", old)
    new = Mock()
    future = Future()
    new.submit.return_value = future
    monkeypatch.setattr(bp, "_new_pool", lambda: new)
    bp.submit("lost", "workday_jobs", {})
    new.submit.assert_called_once_with(rs._process_job, "lost", "workday_jobs", {})
    mock_db.resume_jobs.insert_one({"job_id": "lost", "status": "processing", "payload": {}})
    future.set_exception(BrokenProcessPool())
    row = mock_db.resume_jobs.find_one({"job_id": "lost"})
    assert row["status"] == "failed"
    assert "payload" not in row and row["expire_at"]


def test_late_failure_preserves_completed_result(mock_db):
    from services import board_process as bp
    mock_db.resume_jobs.insert_one({"job_id": "done", "status": "completed", "result": {"ok": True}})
    future = Future()
    future.set_exception(BrokenProcessPool())
    bp._settle_error("done", future)
    assert mock_db.resume_jobs.find_one({"job_id": "done"})["status"] == "completed"


def test_no_process_capacity_falls_back_to_normal_job_handler(monkeypatch):
    from services import board_process as bp
    monkeypatch.delenv("AWS_LAMBDA_FUNCTION_NAME", raising=False)
    monkeypatch.setenv("ISOLATE_INVENTORY_SCANS", "1")
    pool = Mock()
    monkeypatch.setattr(rs, "_async_pool", lambda: pool)
    monkeypatch.setattr(bp, "submit", Mock(side_effect=OSError()))
    rs.ResumeService.invoke_async("job", "workday_jobs", {})
    pool.submit.assert_called_once_with(rs._process_job, "job", "workday_jobs", {})
