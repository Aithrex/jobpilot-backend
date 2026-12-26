"""Join identical in-flight For-you scans across API processes.

board_requests already contains one row per active account. A bounded slot per
source points at a pending resume_jobs row. It never stores a scan result.
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone

from services import board_snapshot, fit_score
from services.resume_service import ResumeService, get_resume_service

logger = logging.getLogger(__name__)
# Keep a crashed dispatch from blocking a new attempt for the entire poll window.
_JOIN_WINDOW = timedelta(minutes=2)


def _fingerprint(db, payload):
    """Same personalization inputs as scoring, projected without resume content."""
    email = payload["user_email"]
    owner = {"user_email": email}
    active = db.users.find_one({"email": email}, {"_id": 0, "active_resume_id": 1})
    assets = list(db.resume_assets.find(owner, {
        "_id": 0, "resume_id": 1, "parsed_at": 1, "parse_status": 1, "experience_years": 1,
    }).sort("resume_id", 1))
    prefs = db.user_preferences.find_one(owner, {
        "_id": 0, "target_roles": 1, "seniority": 1, "experience_level": 1,
        "employer_policy": 1, "requires_sponsorship": 1,
    })
    visa = db.visa_profiles.find_one(owner, {
        "_id": 0, "work_authorization": 1, "visa_status": 1,
        "hide_sponsorship_restricted": 1, "hide_clearance_required": 1,
    })
    inputs = [fit_score.FIT_SCORE_VERSION, payload, active, assets, prefs, visa]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True, default=str).encode()).hexdigest()


def _lookup(svc, job_type, payload):
    """Return a reusable ID, or the previous value to compare and replace."""
    db = svc.resume_jobs.database
    email = payload["user_email"]
    key = _fingerprint(db, payload)
    slot = "scans." + job_type
    doc = db[board_snapshot.REQUESTS].find_one({"_id": email}, {slot: 1})
    if not doc:
        return None, None
    previous = (doc.get("scans") or {}).get(job_type) or {}
    old_id = previous.get("job_id")
    if old_id and previous.get("key") == key and not payload.get("force_refresh"):
        pending = svc.resume_jobs.find_one({
            "job_id": old_id, "job_type": job_type, "user_email": email,
            "status": "processing",
            "created_at": {"$gte": datetime.now(timezone.utc) - _JOIN_WINDOW},
        }, {"_id": 1})
        if pending:
            return old_id, None
    return None, (key, old_id)


def submit(job_type, payload):
    """Only the winner dispatches. Bookkeeping failures still allow a scan."""
    svc = get_resume_service()
    email = payload["user_email"]
    if not isinstance(email, str) or not email:
        raise ValueError("Missing search owner")
    job_id = None
    if board_snapshot.is_board_request(payload) and job_type in board_snapshot.SOURCES.values():
        slot = "scans." + job_type
        # A second read after losing a compare-and-set finds the winner.
        # Never retry a job insert on an ambiguous network failure.
        for _ in range(2):
            try:
                joined, replacement = _lookup(svc, job_type, payload)
            except Exception as exc:
                logger.warning("board scan lookup unavailable source=%s error=%s", job_type, type(exc).__name__)
                break
            if joined:
                if job_id:
                    # Only this request knows the unpublished ID. A lost
                    # cleanup response must never trigger a duplicate dispatch.
                    try:
                        svc.resume_jobs.delete_one({"job_id": job_id, "user_email": email,
                                                    "job_type": job_type, "status": "processing"})
                    except Exception as exc:
                        logger.warning("board scan cleanup failed source=%s error=%s", job_type, type(exc).__name__)
                logger.info("board scan joined source=%s", job_type)
                return joined
            if not replacement:
                break
            key, old_id = replacement
            if job_id is None:
                job_id = svc.create_job(job_type, payload, user_email=email)
            try:
                claimed = svc.resume_jobs.database[board_snapshot.REQUESTS].update_one(
                    {"_id": email, slot + ".job_id": old_id},
                    {"$set": {slot: {"key": key, "job_id": job_id}}},
                )
            except Exception as exc:
                logger.warning("board scan claim unavailable source=%s error=%s", job_type, type(exc).__name__)
                break
            if claimed.matched_count:
                break

    if job_id is None:
        job_id = svc.create_job(job_type, payload, user_email=email)
    try:
        ResumeService.invoke_async(job_id, job_type, payload)
    except Exception:
        svc.fail_job(job_id, "Failed to start search")
        raise
    return job_id
