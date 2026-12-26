"""Isolate full inventory scans from Gunicorn's request threads.

One lazy, lower-priority child per Gunicorn worker. Spawn keeps client sockets,
locks and database connections out of the child. The existing job handler writes
progress and results directly, so large boards never cross the process pipe.
"""
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import datetime, timedelta, timezone
import logging
import multiprocessing
import os
import threading

logger = logging.getLogger(__name__)
_lock = threading.Lock()
_pool = None


def _initialize():
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s:%(levelname)s:%(name)s:%(message)s")
    if hasattr(os, "nice"):
        os.nice(8)


def _new_pool():
    return ProcessPoolExecutor(max_workers=1, mp_context=multiprocessing.get_context("spawn"),
                               initializer=_initialize)


def _settle_error(job_id, future):
    # Ordinary scan exceptions are already handled by _process_job. A process
    # crash may occur *after* complete_job, so transition only pending jobs.
    if not future.cancelled() and future.exception() is None:
        return
    from utils.db_connect import DBConnect
    logger.error("Inventory worker interrupted job %s", job_id)
    now = datetime.now(timezone.utc)
    DBConnect().get_db().resume_jobs.update_one(
        {"job_id": job_id, "status": "processing"},
        {"$set": {"status": "failed", "error": "Search interrupted. Please retry.",
                  "completed_at": now, "expire_at": now + timedelta(days=1)},
         "$unset": {"payload": ""}},
    )


def submit(job_id, job_type, payload):
    from services.resume_service import _process_job
    global _pool
    with _lock:
        if _pool is None:
            _pool = _new_pool()
        try:
            future = _pool.submit(_process_job, job_id, job_type, payload)
        except BrokenProcessPool:
            # Only retry a rejected submission. Never replay an accepted job.
            _pool.shutdown(wait=False)
            _pool = _new_pool()
            future = _pool.submit(_process_job, job_id, job_type, payload)
    future.add_done_callback(lambda done: _settle_error(job_id, done))
