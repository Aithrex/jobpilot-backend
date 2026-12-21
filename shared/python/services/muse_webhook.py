"""Authenticated public Workday events. No outbound job fetches or applicant data."""
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from urllib.parse import urlsplit

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from services import browser_radar_posting as posting, browser_radar_service as radar
from services import job_ingest_worker as worker, job_inventory_service as inventory, job_share
from utils.db_connect import DBConnect
from utils.security import get_rate_limiter

logger = logging.getLogger(__name__)
MAX_BYTES = 256 * 1024
EVENT = "job.found"
COVERAGE_EVENT = "workday.coverage"
BOARD_STATES = ("completed", "partial", "failed", "restricted", "unvisited")
FIELDS = {"company": 200, "title": 300, "location": 300, "req_id": 80,
          "posted_at": 40, "url": posting.MAX_URL_CHARS, "source": 20, "description": 40000}
OPTIONAL = {"employment_type": 40, "observed_at": 40, "posted_on": 40}
KEY = re.compile(r"[a-zA-Z0-9:_./-]{1,180}")
UTC = timezone.utc


class Refusal(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status, self.code = status, code


def _mode():
    mode = os.environ.get("MUSE_WEBHOOK_MODE", "off")
    auth = os.environ.get("MUSE_WEBHOOK_AUTH", "hmac")
    if mode in ("dry_run", "on"):
        if auth == "bearer":
            digest = os.environ.get("MUSE_WEBHOOK_KEY_SHA256", "")
            if re.fullmatch("[a-f0-9]{64}", digest):
                return mode, auth, bytes.fromhex(digest)
        elif auth == "hmac":
            secret = os.environ.get("MUSE_WEBHOOK_SECRET", "").strip().encode()
            if len(secret) >= 32:
                return mode, auth, secret
    return "off", "", b""


def _timestamp(value, *, date_ok=False):
    if not isinstance(value, str):
        raise Refusal(400, "invalid_date")
    try:
        if date_ok and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return datetime.fromisoformat(value).replace(tzinfo=UTC)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    raise Refusal(400, "invalid_date")


def _object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Refusal(400, "duplicate_field")
    return obj


def _envelope(raw, headers, now, auth):
    try:
        event = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
    except (ValueError, RecursionError):
        raise Refusal(400, "invalid_json") from None
    if not isinstance(event, dict):
        raise Refusal(400, "invalid_envelope")
    field = "coverage" if event.get("event") == COVERAGE_EVENT else "job"
    if set(event) != {"event", "event_id", "idempotency_key", "sent_at", field}:
        raise Refusal(400, "invalid_envelope")
    if event["event"] not in (EVENT, COVERAGE_EVENT) or headers.get("X-Job-Event") != event["event"]:
        raise Refusal(400, "unsupported_event")
    for name in ("event_id", "idempotency_key"):
        if not isinstance(event[name], str) or not KEY.fullmatch(event[name]):
            raise Refusal(400, "invalid_identifier")
    if event["idempotency_key"] != headers.get("Idempotency-Key"):
        raise Refusal(400, "key_mismatch")
    # Muse distinguishes clock problems from rejected credentials. Legacy
    # HMAC senders treat timestamp failures as a signature failure.
    stamp = headers.get("X-Timestamp", "")
    if (not re.fullmatch(r"[0-9]{10}", stamp) or abs(int(now.timestamp()) - int(stamp)) > 300
            or int(_timestamp(event["sent_at"]).timestamp()) != int(stamp)):
        raise Refusal(400 if auth == "bearer" else 403, "invalid_timestamp")
    return event


def _resolve(url):
    resolved = posting.resolve(posting.clean_url(url))
    if (resolved["vendor"] != "workday" or not resolved["member"]
            or resolved["member"]["source"] != worker.SOURCE_WORKDAY
            or not resolved["raw_id"] or not resolved["path"] or not resolved["apply_url"]):
        raise Refusal(400, "unknown_workday_posting")
    return resolved


def _public_link(raw):
    # Workday can use "apply" as the board name and "Account-..." as
    # a job title. Exempt those positions only. The generic private-link
    # guard still checks all other segments and query parameters, and
    # _resolve verifies the original URL against the registered board.
    try:
        parts = urlsplit(raw)
        host = parts.hostname or ""
        path = parts.path
        if host.endswith(".myworkdayjobs.com"):
            path = re.sub(r"^(/(?:[a-zA-Z]{2}-[a-zA-Z]{2}/)?)apply(?=/job/)", r"\1External", path)
        if host.endswith((".myworkdayjobs.com", ".myworkdaysite.com")) and "/job/" in path:
            path = re.sub(r"(?i)/account-(?=[a-z0-9][^/]*_[a-z0-9][a-z0-9.-]{0,79}/?$)",
                          "/JobTitle-", path)
        if path != parts.path:
            checked = job_share.clean_link(parts._replace(path=path).geturl())
            return urlsplit(checked)._replace(path=parts.path.rstrip("/")).geturl()
        return job_share.clean_link(raw)
    except (radar.RadarError, ValueError):
        raise Refusal(400, "invalid_url") from None


def _pay(comp):
    if (not isinstance(comp, dict) or set(comp) != {"min", "max", "currency", "period"}
            or not re.fullmatch("[A-Z]{3}", str(comp["currency"]))
            or comp["period"] not in ("year", "hour", "month", "week")
            or not all(type(comp[k]) in (int, float) and 0 < comp[k] <= 100_000_000
                       for k in ("min", "max")) or comp["max"] < comp["min"]):
        raise Refusal(400, "invalid_comp")
    return comp


def _validate(job, now):
    if not isinstance(job, dict) or set(job) - FIELDS.keys() - OPTIONAL.keys() - {"comp"}:
        raise Refusal(400, "unexpected_job_fields")
    clean = {}
    if job.get("comp") is not None:
        clean["comp"] = _pay(job["comp"])
    for field, maximum in {**FIELDS, **OPTIONAL}.items():
        value = job.get(field)
        if value is None and (field in OPTIONAL or field == "posted_at"):
            continue
        if (not isinstance(value, str) or not value.strip() or len(value) > maximum
                or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)):
            raise Refusal(400, "invalid_" + field)
        clean[field] = value.strip()
    if clean["source"] != "workday":
        raise Refusal(400, "unsupported_source")
    if "posted_at" not in clean:
        from services.workday_cxs_fetcher import _approx_iso_from_relative

        observed = _timestamp(clean.get("observed_at"))
        label = clean.get("posted_on", "")
        if (observed > now or not re.fullmatch(
                r"(?:posted )?(?:today|yesterday|[0-9]{1,2} days? ago)", label, re.I)):
            raise Refusal(400, "invalid_relative_date")
        clean["posted_at"] = _approx_iso_from_relative(label, now=observed)
    elif "posted_on" in clean or "observed_at" in clean:
        raise Refusal(400, "ambiguous_date")
    posted = _timestamp(clean["posted_at"], date_ok=True)
    if posted > now:
        raise Refusal(400, "future_posting")
    if posted < now - timedelta(days=max(inventory.EARLY_CAREER_MAX_AGE_DAYS,
                                          worker.FRESHNESS_BOUNDARY_DAYS)):
        raise Refusal(400, "aged_out")
    # Plain text only. Carry section breaks all the way into fit_score.
    body = clean["description"]
    if (len(" ".join(body.split())) < worker.MIN_USABLE_DESCRIPTION_CHARS
            or re.search(r"</?[a-zA-Z][^>]*>", body)
            or re.search(r"(?i)cf-chl-|cf-mitigated|just a moment\.\.\.|verify you are human", body)):
        raise Refusal(400, "expected_full_text")
    clean["url"] = _public_link(clean["url"])
    resolved = _resolve(clean["url"])
    if resolved["raw_id"] != clean["req_id"]:
        raise Refusal(400, "req_id_mismatch")
    clean["url"] = resolved["apply_url"]
    # The display name, tenant and final URL come from Aspirely's registry.
    return clean


@lru_cache(maxsize=2)
def _events(db):
    events = db.muse_events
    events.create_index("event_id", unique=True)
    events.create_index("due_at")
    events.create_index("expire_at", expireAfterSeconds=0)
    return events


def _record_coverage(event, now, mode):
    """One immutable observation per pass. Retry timestamps never refresh the measurement."""
    report = event["coverage"]
    if not isinstance(report, dict) or set(report) != {"registered", "measured_at", *BOARD_STATES}:
        raise Refusal(400, "invalid_coverage")
    if (any(type(report[k]) is not int or not 0 <= report[k] <= 100_000
            for k in ("registered", *BOARD_STATES))
            or not report["registered"] or sum(report[k] for k in BOARD_STATES) != report["registered"]):
        raise Refusal(400, "invalid_counts")
    measured = _timestamp(report["measured_at"])
    if measured > now + timedelta(minutes=5) or measured < now - timedelta(days=1):
        raise Refusal(400, "invalid_measurement")
    if mode == "dry_run":
        return {"status": "dry_run", "stored": False}, 200
    col = DBConnect().get_db().muse_coverage
    col.create_index("event_id", unique=True)
    col.create_index("measured_at")
    col.create_index("expire_at", expireAfterSeconds=0)
    key = event["idempotency_key"]
    digest = hashlib.sha256(json.dumps(report, sort_keys=True).encode()).hexdigest()
    try:
        col.insert_one({**report, "_id": key, "event_id": event["event_id"], "digest": digest,
                        "measured_at": measured, "received_at": now, "expire_at": now + timedelta(days=30)})
    except DuplicateKeyError:
        if not col.find_one({"_id": key, "event_id": event["event_id"], "digest": digest}, {"_id": 1}):
            raise Refusal(409, "idempotency_conflict") from None
        return {"status": "duplicate"}, 200
    return {"status": "recorded"}, 200


def coverage_status(*, now=None):
    """Expose only sender-reported board counters, separately from employer inventory."""
    try:
        report = DBConnect().get_db().muse_coverage.find_one(
            {}, sort=[("measured_at", -1), ("received_at", -1)], max_time_ms=1500)
        if report:
            measured = report["measured_at"].replace(tzinfo=UTC)
            age = max(0, ((now or datetime.now(UTC)) - measured).total_seconds())
            return {**{k: report[k] for k in ("registered", *BOARD_STATES)},
                    "visited": report["registered"] - report["unvisited"],
                    "available": True, "measured_at": measured.isoformat(),
                    "age_hours": round(age / 3600, 3), "stale": age > 45 * 60}
    except Exception as exc:
        logger.warning("Muse coverage unavailable (%s)", type(exc).__name__)
    return {"available": False, "stale": True, "measured_at": None, "age_hours": None}


def receive(request):
    mode, auth, credential = _mode()
    if mode == "off":
        return {"status": "webhook_disabled"}, 503
    headers = request.headers
    if auth == "bearer":
        token = re.fullmatch(r"(?i:Bearer) ([a-fA-F0-9]{64})", headers.get("Authorization", ""))
        if ("X-Signature" in headers or not token
                or not hmac.compare_digest(hashlib.sha256(token[1].encode()).digest(), credential)):
            raise Refusal(403, "bad_credentials")
    if request.content_length is None or request.content_length > MAX_BYTES:
        raise Refusal(413, "invalid_size")
    if request.mimetype != "application/json":
        raise Refusal(415, "expected_json")
    raw = request.get_data(cache=False)
    if auth == "hmac":
        received = headers.get("X-Signature", "")
        expected = "sha256=" + hmac.new(credential, raw, hashlib.sha256).hexdigest()
        if ("Authorization" in headers or not received.isascii()
                or not hmac.compare_digest(expected, received)):
            raise Refusal(403, "bad_signature")
    now = datetime.now(UTC)
    event = _envelope(raw, headers, now, auth)
    if get_rate_limiter().is_rate_limited("muse:authenticated", max_requests=600, window_seconds=60):
        raise Refusal(429, "rate_limited")
    if event["event"] == COVERAGE_EVENT:
        return _record_coverage(event, now, mode)
    job = _validate(event["job"], now)
    if mode == "dry_run":
        return {"status": "dry_run", "stored": False}, 200
    events = _events(DBConnect().get_db())
    key = event["idempotency_key"]
    digest = hashlib.sha256(json.dumps(job, sort_keys=True).encode()).hexdigest()
    try:
        events.insert_one({"_id": key, "event_id": event["event_id"], "digest": digest,
                           "job": job, "received_at": now, "due_at": now,
                           "state": "queued", "attempts": 0})
    except DuplicateKeyError:
        prior = events.find_one({"_id": key}, {"digest": 1, "event_id": 1, "state": 1})
        if not prior or prior["digest"] != digest or prior["event_id"] != event["event_id"]:
            raise Refusal(409, "idempotency_conflict") from None
        result = {"status": "duplicate"}
        if prior["state"] == "failed":
            result["state"] = "failed"
        return result, 200
    return {"status": "queued", "event_id": event["event_id"]}, 202


def _ingest(db, job, now):
    resolved = _resolve(job["url"])
    member = resolved["member"]
    held, sid = posting._held(db, resolved)
    if held and held.get("closed_reason") in radar.NO_REOPEN_REASONS:
        return "held"
    if not held and job_share._active_url(db, resolved["apply_url"]):
        return "already_listed"
    posted = _timestamp(job["posted_at"], date_ok=True)
    if posted < now - timedelta(days=max(inventory.EARLY_CAREER_MAX_AGE_DAYS,
                                          worker.FRESHNESS_BOUNDARY_DAYS)):
        return "aged_out"
    row = worker._listing_row(
        member, resolved["raw_id"], title=job["title"], url=resolved["apply_url"],
        location=job["location"], description=job["description"], posted_at=posted,
        posted_text=job.get("posted_on", job["posted_at"]), compensation=job.get("comp"),
        employment_type=job.get("employment_type", ""))
    if job.get("posted_on"):
        row["posted_at_confidence"] = inventory.CONFIDENCE_RELATIVE
    # _held also finds crawler records keyed by a different bulletFields[0].
    row["source_job_id"] = sid
    kept, _ = worker._admit_by_age([(member, row)], {sid: held or {}},
                                 fresh_cutoff=now - timedelta(days=worker.FRESHNESS_BOUNDARY_DAYS))
    if not kept:
        return "aged_out"
    source = worker.SOURCE_WORKDAY
    if held and posting._has_full_body(held):
        # A partner delivery cannot overwrite another source's verified JD.
        if held.get("status") != inventory.STATUS_ACTIVE:
            return "held"
        inventory.touch_seen(source, [sid], now=now)
        if not held.get("requirements") or held["requirements"].get("source_content_hash") != held["content_hash"]:
            # Recover a crash between upsert and parsing from the authenticated inbox.
            # A different delivery must never supply requirements for this JD.
            digest = inventory.compute_content_hash(
                employer_id=held["employer_id"], title_normalized=held["title_normalized"],
                locations=held["locations"], employment_type=held["employment_type"],
                description_text=job["description"])
            if digest == held["content_hash"] and not worker._persist_requirements(
                    source, sid, digest, job["description"], held["title_raw"], now=now):
                raise RuntimeError("requirements unavailable")
        return "already_listed"
    row.update(body_state=worker.BODY_FULL, detail_ref=resolved["path"],
               detail_revision=worker._detail_revision(member))
    result = inventory.upsert_posting(row, now=now, muse_delivery=True)
    if result["needs_parse"] and not worker._persist_requirements(
            source, sid, result["content_hash"], job["description"], job["title"], now=now):
        raise RuntimeError("requirements unavailable")
    return "created" if result["created"] else "updated"


def _refresh_stored(db, counts, deadline):
    """Use spare worker time to refresh stale Muse profiles from our own JD store.

    Workday crawl shards do not revisit these boards. Reuse the shard reader
    and its content-hash guard without changing listing freshness or fetching
    a Workday URL. Only consider previously parsed, active Muse documents.
    """
    if time.monotonic() >= deadline or worker.REREAD_PER_SHARD <= 0:
        return
    from services import fit_score
    legacy = list(fit_score.LEGACY_SKILL_NAMES)
    # Target affected current-reader rows too, without expiring every source.
    stale = {"source": worker.SOURCE_WORKDAY, "origin": "muse",
             "status": inventory.STATUS_ACTIVE, "body_state": worker.BODY_FULL,
             "$or": [{"requirements.extractor_version": {"$lt": inventory.EXTRACTOR_VERSION}},
                     {"requirements.extractor_version": inventory.EXTRACTOR_VERSION,
                      "$or": [{"requirements.required_skills": {"$in": legacy}},
                              {"requirements.preferred_skills": {"$in": legacy}}]}]}
    projection = {"source_job_id": 1, "content_hash": 1, "title_raw": 1,
                  "description_ref": 1, "description_text": 1}
    cap = min(60, worker.REREAD_PER_SHARD)
    # Titles catch occupations incorrectly classified by older readers. Leave
    # part of each batch for the ordinary queue and fill unused slots either way.
    priority_roles = {"$or": [
        {"title_raw": {"$regex": r"\b(software|developer|full[ -]?stack|back[ -]?end|"
                                 r"front[ -]?end|applications? architect|integration architect|"
                                 r"cloud network engineer|clerk|floral designer|stock assistant manager|"
                                 r"grille? cook|prep cook|p?harmacy technician)\b", "$options": "i"}},
        {"role_family": "software_engineering"},
    ]}
    # Recheck short minimums first. Older readers could count a degree
    # substitution as the whole minimum for a senior posting.
    short = {"seniority": "senior", "requirements.jd.experience.min_years":
             {"$gte": 0, "$lte": 4}}
    priority = list(db.job_postings.find({"$and": [stale, priority_roles, short]}, projection,
                                         max_time_ms=3000).limit(cap))
    if len(priority) < cap:
        priority.extend(db.job_postings.find({"$and": [stale, priority_roles], "$nor": [short]},
                                             projection, max_time_ms=3000).limit(cap - len(priority)))
    reserved = max(1, cap // 5) if cap > 1 else 0
    split = min(len(priority), cap - reserved)
    docs = priority[:split]
    if len(docs) < cap and time.monotonic() < deadline:
        regular = db.job_postings.find({**stale, "$nor": [priority_roles]}, projection,
                                       max_time_ms=3000).limit(cap - split)
        docs.extend(regular)
        docs.extend(priority[split:split + cap - len(docs)])
    worker._reread_stored(worker.SOURCE_WORKDAY, [(d, d["title_raw"]) for d in docs],
                          deadline=deadline, stop=None, counts=counts, now=datetime.now(UTC))


def _short_expiries(now):
    window = timedelta(days=inventory.max_age_days_for(None, origin="muse"))
    return {"source": "workday", "origin": "muse", "status": inventory.STATUS_ACTIVE,
            "pinned": {"$ne": True}, "posted_at": {"$lte": now, "$gt": now - window},
            "expire_at": {"$gt": now, "$lte": now + timedelta(days=7)},
            "$expr": {"$lt": [{"$subtract": ["$expire_at", "$posted_at"]},
                              int(window.total_seconds() * 1000)]}}


def _extend_short_expiries(db, now):
    """Repair old TTLs soonest first. Never refresh dates or reopen a job."""
    query = _short_expiries(now)
    # The status/source index requires a blocking sort over all Workday rows.
    # Stream the existing TTL index in order and stop at the first batch.
    rows = (db.job_postings.find(query, {"posted_at": 1}, max_time_ms=3000)
            .hint(inventory.RETENTION_INDEX_NAME).sort("expire_at", 1).limit(250))
    groups = defaultdict(list)
    for row in rows:
        groups[row["posted_at"]].append(row["_id"])
    changed = 0
    window = timedelta(days=inventory.max_age_days_for(None, origin="muse"))
    for posted, ids in groups.items():
        result = db.job_postings.update_many(
            {**query, "_id": {"$in": ids}, "posted_at": posted},
            {"$set": {"expire_at": posted + window}})
        changed += result.modified_count
    return changed


def drain():
    """A durable inbox. Claim one item at a time and recover expired leases."""
    if _mode()[0] != "on":
        return {"disabled": True}
    db = DBConnect().get_db()
    events = db.muse_events
    counts = Counter()
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        now = datetime.now(UTC)
        lease = uuid.uuid4().hex
        item = events.find_one_and_update(
            {"due_at": {"$lte": now}},
            {"$inc": {"attempts": 1}, "$set": {"lease": lease, "state": "processing",
                                               "due_at": now + timedelta(minutes=5)}},
            sort=[("due_at", 1)], return_document=ReturnDocument.AFTER)
        if not item:
            break
        try:
            state = _ingest(db, item["job"], now)
        except Exception as exc:
            state = "retry" if item["attempts"] < 6 else "failed"
            logger.warning("Muse ingest %s (%s)", state, type(exc).__name__)
        counts[state] += 1
        fields = {"state": state, "updated_at": now}
        unset = {"lease": ""}
        if state == "retry":
            fields["due_at"] = now + timedelta(minutes=2 ** (item["attempts"] - 1))
        else:
            unset["due_at"] = ""
            fields["expire_at"] = now + timedelta(days=30)
            if state != "failed":
                unset["job"] = ""
        events.update_one({"_id": item["_id"], "lease": lease},
                          {"$set": fields, "$unset": unset})
    try:
        if time.monotonic() < deadline:
            counts["retention_extended"] += _extend_short_expiries(db, datetime.now(UTC))
    except Exception as exc:
        logger.warning("Muse retention adjustment failed (%s)", type(exc).__name__)
    try:
        _refresh_stored(db, counts, min(deadline, time.monotonic() + 15))
    except Exception as exc:
        logger.warning("Muse stored requirement refresh failed (%s)", type(exc).__name__)
    return dict(counts)
