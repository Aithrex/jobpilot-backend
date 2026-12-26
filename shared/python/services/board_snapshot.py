"""The For-you board, built ahead of time and kept warm.

Opening the board used to start three scans and wait for them: the two
inventory tabs score up to ~8,000 postings each, and the MNC tab crawls about
seventy employers live. On Lambda each scan had a function to itself. On the
Oracle box they share one API process, so every open, by every user, paid for
all three at once and the page waited on the slowest.

Now the board is a stored answer:

* `board_requests` holds, per user, the exact request their board last made
  (titles, scope, timezone). The board records it on every open.
* `board_snapshots` holds one built tab per (user, tab), stamped with the
  request's signature and the time it was built.
* The scheduler runs `refresh_due` every ten minutes, on the worker, and
  rebuilds each recently active user's board once it is `REFRESH_MINUTES` old,
  one user at a time, through the SAME `run_board_source` a live scan runs.
  A live scan's result is saved here too, so the two never disagree.
* Opening the board reads the snapshot (`load`). A FRESH one is the answer and
  no scan starts. A stale one is shown at once while a scan replaces it.

Fresh means: built from this exact request, within `FRESH_SECONDS`, and on the
viewer's current calendar day. The last rule exists because a card's "Today"
is the viewer's calendar day; a board built at 23:50 must not call yesterday's
postings today.

Both collections are additive. Dropping them returns the board to scanning on
every open, and nothing else reads them.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from bson import BSON
from bson.errors import InvalidBSON

from services import fit_score

logger = logging.getLogger(__name__)

REQUESTS = "board_requests"
SNAPSHOTS = "board_snapshots"

#: Board key (what the frontend calls a source) -> `_process_job` job type.
SOURCES: Dict[str, str] = {
    "workday": "workday_jobs",
    "careers": "career_pages",
    "mncs": "mnc_jobs",
}
_KEY_OF_JOB = {job: key for key, job in SOURCES.items()}

#: The value the frontend puts in a scan's `board` field for this surface.
BOARD_FOR_YOU = "for_you"


def _env_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.getenv(name, "") or default))
    except (TypeError, ValueError):
        return default


REFRESH_MINUTES = _env_int("BOARD_REFRESH_MINUTES", 30)
#: A snapshot is served as the answer up to this age. One scheduler tick (10
#: minutes) past the refresh period, so a board that is due but not yet rebuilt
#: is still served rather than re-scanned by every tab that opens meanwhile.
FRESH_SECONDS = (REFRESH_MINUTES + 10) * 60
#: Older than this, a snapshot is not shown at all.
MAX_SERVE_SECONDS = _env_int("BOARD_MAX_SERVE_HOURS", 24) * 3600
#: Users whose board opened within this many days are kept warm.
ACTIVE_DAYS = _env_int("BOARD_ACTIVE_DAYS", 14)
#: Rows expire on their own (a TTL index on `expire_at`).
KEEP_DAYS = _env_int("BOARD_KEEP_DAYS", 3)
#: Board activity closer together than this is ONE visit. The open page
#: re-scans every 30 minutes, so a visit is "active" while that keeps going and
#: ends when the board has been quiet this long.
VISIT_GAP_MINUTES = _env_int("BOARD_VISIT_GAP_MINUTES", 120)

#: The request fields that decide what a board contains. Everything else in a
#: scan payload (force_refresh, the email) is not part of the answer.
_PARAM_KEYS = ("titles", "industries", "companies", "location", "remote_only",
               "us_only", "min_salary", "include_unknown_salary",
               "tz_offset_minutes")


def _db():
    from utils.db_connect import DBConnect
    return DBConnect().get_db()


_INDEXED = False


def _ensure_indexes(db) -> None:
    global _INDEXED
    if _INDEXED:
        return
    try:
        db[SNAPSHOTS].create_index("expire_at", expireAfterSeconds=0,
                                   name="ttl_expire_at")
        db[SNAPSHOTS].create_index("user_email", name="user_email")
        db[REQUESTS].create_index("requested_at", name="requested_at")
    except Exception as exc:  # pragma: no cover - an index is an optimisation
        logger.warning("board_snapshot: index ensure failed: %s", type(exc).__name__)
    _INDEXED = True


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _tz_offset(params: Dict[str, Any]) -> int:
    from services.workday_jobs_service import _clamp_tz_offset
    return _clamp_tz_offset(params.get("tz_offset_minutes"))


def params_of(payload: Dict[str, Any]) -> Dict[str, Any]:
    """The answer-deciding part of a scan payload, normalised."""
    out: Dict[str, Any] = {}
    for key in _PARAM_KEYS:
        value = payload.get(key)
        if key in ("titles", "industries", "companies"):
            value = [str(v).strip() for v in (value or []) if str(v or "").strip()]
        elif key == "location":
            value = str(value or "").strip()
        elif key in ("remote_only",):
            value = bool(value)
        elif key == "us_only":
            value = True if value is None else bool(value)
        elif key == "tz_offset_minutes":
            value = _tz_offset(payload)
        elif key == "min_salary":
            # 0, None and "" all mean "no floor" to every engine.
            try:
                value = float(value) if value else None
            except (TypeError, ValueError):
                value = None
            value = value or None
        elif key == "include_unknown_salary":
            # Unset means keep unpriced rows (`inventory_feed.build_feed`).
            value = True if value is None else bool(value)
        out[key] = value
    # The board is the whole market (2026-11-16): every country, remote or
    # not, each card tagged, and the browser filters by place. So place and
    # remote never make a different board, and a country change, or an older
    # client still sending them, never misses the stored one.
    out.update(location="", remote_only=False, us_only=True)
    return out


def signature(params: Dict[str, Any]) -> str:
    """Stable id of a request. Title ORDER is kept: the crawl searches the
    first few titles, so a reordered list is a different request."""
    canon = dict(params)
    for key in ("titles", "industries", "companies"):
        canon[key] = [str(v).strip().casefold() for v in (canon.get(key) or [])]
    canon["location"] = str(canon.get("location") or "").casefold()
    blob = json.dumps(canon, sort_keys=True, default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:20]


def _local_day(at: datetime, tz_offset_minutes: int):
    return (at + timedelta(minutes=tz_offset_minutes)).date()


def is_board_request(payload: Dict[str, Any]) -> bool:
    return str(payload.get("board") or "") == BOARD_FOR_YOU and bool(payload.get("user_email"))


# --------------------------------------------------------------------------
# Writes
# --------------------------------------------------------------------------

def record_request(payload: Dict[str, Any]) -> Optional[str]:
    """Remember the request a user's board just made. Returns its signature.

    Called on every open, so `requested_at` is also "last seen on the board",
    which is what decides who is kept warm.
    """
    email = str(payload.get("user_email") or "")
    if not email:
        return None
    params = params_of(payload)
    sig = signature(params)
    db = _db()
    _ensure_indexes(db)
    now = _now()
    update: Dict[str, Any] = {"params": params, "sig": sig, "requested_at": now}
    # "New since your last visit": a new visit starts when the board has been
    # quiet for VISIT_GAP_MINUTES, and everything the crawler found after the
    # PREVIOUS visit's last activity is new to this one. Kept per user on the
    # server, so it agrees across devices.
    prev = db[REQUESTS].find_one({"_id": email}, {"requested_at": 1})
    last = _aware((prev or {}).get("requested_at"))
    if last is not None and (now - last).total_seconds() >= VISIT_GAP_MINUTES * 60:
        update["seen_through"] = last
    db[REQUESTS].update_one(
        {"_id": email},
        {"$set": update, "$setOnInsert": {"created_at": now}},
        upsert=True,
    )
    return sig


def seen_through(email: str) -> Optional[str]:
    """End of the user's previous board visit (ISO), or None on a first visit."""
    if not email:
        return None
    doc = _db()[REQUESTS].find_one({"_id": email}, {"seen_through": 1}) or {}
    at = _aware(doc.get("seen_through"))
    return at.isoformat() if at else None


# Large tabs can be several MB. Keep the original fields for the evidence
# refresh, Browser Radar and old processes during rolling deployments. A
# single projection below sends only one representation over the DB link.
_PACK_LIMIT = 15_000_000  # reserve room for metadata under Mongo's 16 MiB cap


def _pack(result: Dict[str, Any], built_at: datetime) -> Optional[Dict[str, Any]]:
    raw = BSON.encode(result)
    if len(raw) < 128_000 or len(raw) >= _PACK_LIMIT:
        return None
    compressed = zlib.compress(raw, level=1)
    if len(compressed) * 2 > len(raw) or len(raw) + len(compressed) > _PACK_LIMIT:
        return None
    return {"built_at": built_at, "data": compressed}


def _unpack(data: bytes) -> Dict[str, Any]:
    reader = zlib.decompressobj()
    raw = reader.decompress(data, _PACK_LIMIT)
    if not reader.eof or reader.unused_data or len(raw) >= _PACK_LIMIT:
        raise ValueError("Invalid or oversized board tab")
    return BSON(raw).decode()


def save(email: str, key: str, sig: str, result: Dict[str, Any], *,
         built_by: str, seconds: Optional[float] = None) -> Optional[tuple[datetime, Optional[int]]]:
    """Store one built tab. Sized like a poll response, so a stored board can
    always be served."""
    if key not in SOURCES or not isinstance(result, dict) or result.get("preview"):
        return
    from services.resume_service import fit_feed_result
    db = _db()
    _ensure_indexes(db)
    result = fit_feed_result(result)
    now = _now()
    selector = {"_id": f"{email}|{key}"}
    update = {"$set": {
        "user_email": email, "source": key, "sig": sig,
        "score_version": fit_score.FIT_SCORE_VERSION,
        "result": result, "packed": _pack(result, now),
        "built_at": now, "built_by": built_by,
        "build_seconds": round(seconds, 2) if seconds is not None else None,
        "expire_at": now + timedelta(days=KEEP_DAYS),
    }}
    if key == "careers":
        # Never associate a previous measurement with new or partial results.
        update["$unset"] = {"delivery": ""}
        old = db[SNAPSHOTS].find_one_and_update(
            selector, update, upsert=True, projection={"sig": 1, "delivery.jobs_7d": 1}) or {}
        previous = (old.get("delivery") or {}).get("jobs_7d") if old.get("sig") == sig else None
        return now, previous
    db[SNAPSHOTS].update_one(selector, update, upsert=True)
    return None


def save_from_scan(payload: Dict[str, Any], job_type: str, result: Any) -> bool:
    """A live For-you scan just finished: keep its result as the snapshot."""
    key = _KEY_OF_JOB.get(job_type)
    if not key or not isinstance(result, dict) or not is_board_request(payload):
        return False
    if result.get("ok") is False or result.get("preview"):
        return False
    sig = signature(params_of(payload))
    save(str(payload["user_email"]), key, sig, result, built_by="scan")
    return True


# --------------------------------------------------------------------------
# Reads
# --------------------------------------------------------------------------

def load(payload: Dict[str, Any], *, now: Optional[datetime] = None,
         include_preview: bool = False) -> Dict[str, Any]:
    """The stored board for this exact request, with its age.

    `fresh` is True only when ALL tabs are present, built from this request,
    scored by the current engine, within `FRESH_SECONDS`, and on the viewer's current calendar day. A tab
    built from another request is never returned.
    """
    now = now or _now()
    email = str(payload.get("user_email") or "")
    params = params_of(payload)
    sig = signature(params)
    tz = int(params["tz_offset_minutes"])
    out: Dict[str, Any] = {
        "available": False, "fresh": False, "built_at": None, "age_seconds": None,
        "refresh_minutes": REFRESH_MINUTES, "sources": {k: None for k in SOURCES},
        "seen_through": None,
    }
    if not email:
        return out
    out["seen_through"] = seen_through(email)
    oldest: Optional[datetime] = None
    all_fresh = True
    # Never serve a prior scorer's cards while the scheduled rebuild catches up.
    coll = _db()[SNAPSHOTS]
    match = {"user_email": email, "sig": sig, "score_version": fit_score.FIT_SCORE_VERSION,
             "built_at": {"$gte": now - timedelta(seconds=MAX_SERVE_SECONDS)}}
    # An old worker can replace result and built_at without replacing packed.
    # Use the copy only for the exact build written atomically with it.
    projection = {"source": 1, "built_at": 1, "result": {"$cond": [
        {"$eq": ["$packed.built_at", "$built_at"]},
        {"$ifNull": ["$packed.data", "$result"]}, "$result"]}}
    for doc in coll.aggregate([{"$match": match}, {"$project": projection}]):
        key = doc.get("source")
        built = _aware(doc.get("built_at"))
        if key not in SOURCES or built is None:
            continue
        age = (now - built).total_seconds()
        if age > MAX_SERVE_SECONDS:
            continue
        result = doc.get("result")
        if not isinstance(result, dict):
            try:
                if not isinstance(result, bytes):
                    raise ValueError("Missing board payload")
                result = _unpack(result)
            except (InvalidBSON, ValueError, zlib.error):
                logger.warning("board snapshot: unreadable packed tab source=%s", key)
                original = coll.find_one(dict(match, _id=doc["_id"], built_at=built), {"result": 1})
                result = (original or {}).get("result")
        out["sources"][key] = result
        oldest = built if oldest is None or built < oldest else oldest
        if age > FRESH_SECONDS or _local_day(built, tz) != _local_day(now, tz):
            all_fresh = False
    present = [k for k, v in out["sources"].items() if v is not None]
    if not present:
        if include_preview and params["titles"]:
            try:
                from services import board_preview
                preview = board_preview.build(payload)
                if preview:
                    out["sources"].update(preview)
                    out.update(available=True, preview=True)
            except Exception as exc:
                logger.warning("board preview unavailable: %s", type(exc).__name__)
        return out
    out["available"] = True
    out["fresh"] = all_fresh and len(present) == len(SOURCES)
    out["built_at"] = oldest.isoformat() if oldest else None
    out["age_seconds"] = int((now - oldest).total_seconds()) if oldest else None
    return out


# --------------------------------------------------------------------------
# The scheduled refresh
# --------------------------------------------------------------------------

def _is_due(email: str, sig: str, tz: int, now: datetime, db) -> bool:
    built: List[datetime] = []
    for doc in db[SNAPSHOTS].find({"user_email": email, "sig": sig,
                                   "score_version": fit_score.FIT_SCORE_VERSION},
                                  {"source": 1, "built_at": 1}):
        at = _aware(doc.get("built_at"))
        if doc.get("source") in SOURCES and at is not None:
            built.append(at)
    if len(built) < len(SOURCES):
        return True
    oldest = min(built)
    # A few minutes early, so a board rebuilt on one tick is not a hair short
    # of due on the next and left to age past FRESH_SECONDS.
    if (now - oldest).total_seconds() >= REFRESH_MINUTES * 60 - 300:
        return True
    return _local_day(oldest, tz) != _local_day(now, tz)


def build_user(email: str, params: Dict[str, Any], sig: str) -> Dict[str, Any]:
    """Overlap external employer checks with the two serial inventory builds."""
    from services.resume_service import run_board_source

    payload = dict(params, user_email=email, board=BOARD_FOR_YOU, force_refresh=False)
    report: Dict[str, Any] = {}
    inventory_tabs = {}
    measurement = None
    build_seconds = 0.0
    wall_start = time.monotonic()
    partial = 0

    def timed_build(job_type):
        started = time.monotonic()
        result = run_board_source(job_type, dict(payload))
        return result, time.monotonic() - started

    # Keep one board in flight. Only external I/O gets its own lane, so this
    # does not fan out the CPU-heavy inventory scans or add provider requests.
    with ThreadPoolExecutor(max_workers=1) as pool:
        external = pool.submit(timed_build, SOURCES["mncs"])
        for key, job_type in SOURCES.items():
            try:
                result, took = external.result() if key == "mncs" else timed_build(job_type)
            except Exception as exc:
                logger.warning("board refresh: %s for %s failed: %s",
                               key, email[:3] + "***", type(exc).__name__)
                report[key] = "failed"
                continue
            if isinstance(result, dict) and result.get("ok") is not False:
                if (result.get("errors") or (result.get("diagnostics") or {}).get("task_errors")
                        or (result.get("tenants_done") or 0) < (result.get("tenants_total") or 0)):
                    partial += 1
                saved = save(email, key, sig, result, built_by="refresh", seconds=took)
                if key == "careers":
                    measurement = saved
                report[key] = len(result.get("jobs") or [])
                if key in {"careers", "workday"}:
                    inventory_tabs[key] = result.get("jobs") or []
                    build_seconds += took
                    try:
                        from services import opportunity_recall
                        opportunity_recall.audit(email, key, result.get("jobs") or [])
                    except Exception as exc:
                        logger.warning("board recall audit unavailable source=%s error=%s",
                                       key, type(exc).__name__)
            else:
                report[key] = "empty"
    logger.info("board refresh wall_ms=%d partial_sources=%d failed_sources=%d",
                round((time.monotonic() - wall_start) * 1000), partial,
                sum(value in ("empty", "failed") for value in report.values()))
    try:
        from services import discovery_health
        discovery_health.review_board(_db(), email, sig, params, inventory_tabs, build_seconds, measurement)
    except Exception as exc:
        logger.warning("board delivery audit unavailable error=%s", type(exc).__name__)
    return report


_DUTY_INDEX_READY = False


def _ensure_duty_index(db):
    """Small partial index, built by the scheduled worker outside user requests."""
    global _DUTY_INDEX_READY
    if _DUTY_INDEX_READY:
        return
    try:
        db.job_postings.create_index(
            [("requirements.duty_families", 1), ("source", 1), ("posted_at", -1)],
            name="active_duty_source_date",
            partialFilterExpression={"status": "active", "requirements.duty_families": {"$exists": True}})
        _DUTY_INDEX_READY = True
    except Exception as exc:
        logger.warning("board duty index unavailable: %s", type(exc).__name__)


def _refresh_evidence(db, now, deadline):
    """Prioritize recent affected cards during a reader upgrade.

    The normal shard and Muse queues process the long tail. Reuse their full
    stored-body path and content-hash guard. Never fetch during a user request.
    """
    from collections import Counter, defaultdict
    from pymongo.errors import ExecutionTimeout
    from services import job_ingest_worker as worker, job_inventory_service as inv

    cap = min(300, worker.REREAD_PER_SHARD)
    if cap <= 0 or time.monotonic() >= deadline:
        return
    query = {
        "status": inv.STATUS_ACTIVE, "body_state": worker.BODY_FULL,
        "posted_at": {"$gte": now - timedelta(days=2)},
        "requirements.extractor_version": {"$lt": inv.EXTRACTOR_VERSION},
        "locations.country_code": {"$in": ["US", "", None]},
    }
    fields = {"source": 1, "source_job_id": 1, "content_hash": 1, "title_raw": 1,
              "description_ref": 1, "description_text": 1}
    # Use the existing status/date index. Only retrieve bodies for selected
    # rows. Prioritize titles affected by changes in the current reader.
    anchors = (r"\b(?:systems? engineer|development engineer|test automation engineer|"
               r"hardware developer|data center|technical specialist|robotics|compiler|"
               r"quantitative researcher|ios|android|software engineering intern)\b")
    missing = {"seniority": {"$in": ["unknown", None, ""]}}
    # Undated postings are eligible by first sighting, never a made-up date.
    priority = r"\b(?:developer l\d|document control|barista|software engineer,? back[ -]?end)\b"
    # Use the indexed posting ids from recently built boards for older jobs.
    # A month-wide regex and array scan can exhaust the entire reread budget.
    import re
    affected = re.compile(r"\b(?:software|solutions?|forward deployed|cloud support|"
                          r"systems?|infrastructure|triage) engineer\b", re.I)
    clinical = re.compile(r"\b(?:coder|coding (?:specialist|coordinator|auditor|compliance|quality|data)|"
                          r"(?:medical|inpatient|outpatient|risk adjustment|professional) coding|"
                          r"drg (?:reviewer|validator)|(?:risk adjustment|hcc) auditor|clinical documentation)\b", re.I)
    urgent, thin_rows, related, clinical_ids = {}, {}, {}, {}
    projection = {"result.jobs." + key: 1 for key in
                  ("job_id", "title", "fit.hard_constraints.type", "fit.hard_constraints.status")}
    try:
        snapshots = db[SNAPSHOTS].find(
            {"source": {"$in": ["workday", "careers"]}, "built_at": {"$gte": now - timedelta(days=1)}},
            projection, max_time_ms=3500).limit(32)
        for snap in snapshots:
            for row in (snap.get("result") or {}).get("jobs") or []:
                jid = row.get("job_id")
                if isinstance(jid, str) and clinical.search(row.get("title") or ""):
                    clinical_ids[jid] = None
                if not isinstance(jid, str) or not affected.search(row.get("title") or ""):
                    continue
                gaps = (row.get("fit") or {}).get("hard_constraints") or []
                thin = any(c.get("type") == "job_evidence" and c.get("status") == "missing"
                           for c in gaps if isinstance(c, dict))
                if thin or re.search(r"\b(?:forward deployed|solutions?|triage) engineer\b", row["title"], re.I):
                    (urgent if "software" in row["title"].lower() else thin_rows)[jid] = None
                else:
                    related[jid] = None
    except ExecutionTimeout:
        logger.info("board refresh using available candidate ids after snapshot timeout")

    month = {"posted_at": {"$gte": now - timedelta(days=30)}}
    from services import opportunity_recall
    # Scope the scoring upgrade to dated, recent specialist jobs. Reuse the
    # existing time/row budget and content hash checks instead of invalidating
    # requirements for the entire inventory.
    upgrade = {
        "requirements.extractor_version": {"$lte": inv.EXTRACTOR_VERSION},
        "requirements.score_version": {"$nin": ["fit-v2.27", "fit-v2.28", fit_score.FIT_SCORE_VERSION]},
    }
    # Give undated listings and stale interdisciplinary roles an independent
    # chance before a high-volume recent family fills every slot.
    batches = [
        # Coding roles span many legacy families. Reuse the unique job id index.
        {**upgrade, **month, "requirements.score_version": {"$ne": fit_score.FIT_SCORE_VERSION},
         "job_id": {"$in": list(clinical_ids)[:500]},
         "title_raw": {"$regex": clinical.pattern, "$options": "i"}},
        # A role lost to an incorrect senior level can be absent from every board.
        {**upgrade, "posted_at": {"$gte": now - timedelta(days=8)},
         "role_family": "hardware_engineering",
         "title_raw": {"$regex": r"\bengineer (?:i\s*/\s*ii|\(entry[ ,/-]+(?:staff|senior)|"
                                 r"associate\s*[-–]\s*principal)\b", "$options": "i"}},
        # These titles can be absent from every snapshot until the worker
        # rechecks clinical evidence and credential requirements.
        {**upgrade, **month, "requirements.score_version": {"$ne": fit_score.FIT_SCORE_VERSION},
         "role_family": {"$in": ["accounting", "legal", "physician"]},
         "title_raw": {"$regex": r"(?:^coder\b|\b(?:risk adjustment|hcc) auditor\b)", "$options": "i"}},
        {**upgrade, "posted_at": {"$gte": now - timedelta(days=8)},
         "role_family": "software_engineering",
         "title_raw": {"$regex": r"^distribution (?:planning )?engineer \(entry\b", "$options": "i"}},
        {"posted_at": None, "first_seen_at": month["posted_at"],
         "role_family": {"$in": ["security", "data_engineering"]},
         "title_raw": {"$regex": r"\b(?:security specialist|database engineer)\b", "$options": "i"}},
        # Limit ambiguous management titles to avoid flooding the refresh queue.
        {**month, "role_family": {"$in": ["hardware_engineering", "other", "hospitality"]},
         "title_raw": {"$regex": r"\b(?:product engineer|engineer,? product|aiml resident|"
                                  r"graduate program(?:me)?.{0,35}(?:data|ai)|perception engineer|"
                                  r"lead assistant manager|technical staff.{0,12}ai/ml)\b", "$options": "i"}},
        {**month, "role_family": "data_science",
         "title_raw": {"$regex": r"\b(?:data scientist.{0,15}\bai|applied ai ml)\b", "$options": "i"}},
        {**month, "role_family": "data_science", "seniority": {"$in": ["entry", "unknown"]},
         "requirements.required_skills": {"$in": ["scikit-learn", "tensorflow", "pytorch"]},
         "title_raw": {"$regex": r"\b(?:data scientist|machine learning research engineer)\b", "$options": "i"}},
    ]
    batches += [{**month, "job_id": {"$in": list(ids)[:1500]}}
               for ids in (urgent, thin_rows, related) if ids]
    batches += [
        {**month, "title_raw": {"$regex": opportunity_recall.PRIORITY, "$options": "i"}},
        {**month, "requirements.required_skills": "patient assessment",
         "role_family": {"$in": ["software_engineering", "devops", "other"]},
         "title_raw": {"$regex": r"\b(?:engineer|developer|administrator|technician)\b", "$options": "i"}},
        {"title_raw": {"$regex": r"\b(?:site reliability engineer|applications? engineer|"
                                  r"member of (?:the )?technical staff|full[ -]stack developer|"
                                  r"software engineer,? commerce|wafer yield|voice ai)\b", "$options": "i"}},
        {"title_raw": {"$regex": r"\b(?:devops|data engineer|software development engineer|"
                                  r"system development engineer|software engineer$)\b", "$options": "i"}},
        {**missing, "posted_at": None, "first_seen_at": query["posted_at"], "cost_class": "free",
         "title_raw": {"$regex": r"engineer|developer|specialist|analyst", "$options": "i"}},
        {**missing, "title_raw": {"$regex": priority, "$options": "i"}},
        {"title_raw": {"$regex": anchors, "$options": "i"}},
        {**missing, "title_raw": {"$regex": r"engineer|developer|scientist|analyst", "$options": "i"}},
        missing,
    ]
    pending = defaultdict(list)
    chosen = set()
    upgrades_left = 64
    for match in batches:
        if len(chosen) >= cap or time.monotonic() >= deadline:
            break
        by_seen = "first_seen_at" in match
        try:
            if "role_family" in match and "cost_class" not in match:
                # Keep earlier inventory without a cost tag eligible.
                match = dict(match, cost_class={"$in": [*inv.COST_CLASSES, None]})
            rows = db.job_postings.find({**query, **match}, fields, max_time_ms=3500)
            if "role_family" in match and not by_seen:
                rows = rows.hint("active_role_cost_posted_at")
            if "job_id" not in match:
                rows = rows.sort("first_seen_at" if by_seen else "posted_at", -1)
            refresh_skills = "requirements.score_version" in match
            if refresh_skills and not upgrades_left:
                continue
            limit = min(cap, 32, upgrades_left) if refresh_skills else (20 if by_seen else cap)
            for doc in rows.limit(limit):
                if doc["_id"] in chosen or doc.get("source") not in worker.SOURCES:
                    continue
                if refresh_skills:
                    upgrades_left -= 1
                    doc["_refresh_skills"] = True
                pending[doc["source"]].append((doc, doc.get("title_raw") or ""))
                chosen.add(doc["_id"])
                if len(chosen) >= cap:
                    break
        except ExecutionTimeout:
            # Keep work already selected and leave time for the worker to parse it.
            logger.info("board evidence query timed out, retaining %d selected rows", len(chosen))
            if chosen:
                break
    counts = Counter()
    # Share the time budget across sources even when a large source is first.
    for offset in range(0, max(map(len, pending.values()), default=0), 20):
        for source, batch in pending.items():
            if offset < len(batch):
                worker._reread_stored(source, batch[offset:offset + 20], deadline=deadline,
                                      stop=None, counts=counts, now=now)
    if pending:
        logger.info("board evidence refresh: %s", dict(counts))


def refresh_due(*, budget_seconds: float = 540.0,
                now: Optional[datetime] = None) -> Dict[str, Any]:
    """Rebuild the boards that are due, oldest request first, within budget.

    Users are processed one at a time so the refresh never holds more than one
    board in memory. `behind` counts the due boards the budget did not reach;
    if it stays above zero the cadence is too tight for the box.
    """
    now = now or _now()
    started = time.monotonic()
    db = _db()
    _ensure_indexes(db)
    cutoff = now - timedelta(days=ACTIVE_DAYS)
    try:
        from services import discovery_health
        discovery_health.review_domains(db, now)
    except Exception as exc:
        logger.warning("domain review unavailable error=%s", type(exc).__name__)
    try:
        discovery_health.review_catalog(db, now)
    except Exception as exc:
        logger.warning("catalog review unavailable error=%s", type(exc).__name__)
    due: List[Dict[str, Any]] = []
    for req in db[REQUESTS].find({"requested_at": {"$gte": cutoff}}).sort("requested_at", -1):
        params = req.get("params") or {}
        sig = req.get("sig") or signature(params)
        if not params.get("titles"):
            continue
        if _is_due(req["_id"], sig, int(params.get("tz_offset_minutes") or 0), now, db):
            due.append({"email": req["_id"], "params": params, "sig": sig})
    if due and budget_seconds >= 60:
        _ensure_duty_index(db)
        try:
            _refresh_evidence(db, now, started + min(30, budget_seconds / 10))
        except Exception as exc:
            logger.warning("board evidence refresh skipped: %s", type(exc).__name__)
    built = 0
    for item in due:
        # At least one board per tick, so a slow box still makes progress.
        if built and time.monotonic() - started >= budget_seconds:
            break
        build_user(item["email"], item["params"], item["sig"])
        built += 1
    summary = {"due": len(due), "built": built, "behind": len(due) - built,
               "seconds": round(time.monotonic() - started, 1)}
    logger.info("board refresh: %s", summary)
    return summary
