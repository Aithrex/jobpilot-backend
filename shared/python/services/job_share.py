"""Opt-in job links. Only a crawler-verified registry listing can reach the feed."""
from __future__ import annotations

import hashlib
import logging
import re
import time
import uuid
from datetime import timedelta
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

from pymongo.errors import DuplicateKeyError

from services import browser_radar_posting as posting
from services import browser_radar_service as radar
from services import job_inventory_service as inventory
from services import posting_identity

logger = logging.getLogger(__name__)

_PRIVATE_PATH = re.compile(
    r"(?:^|/)(?:apply|application[s]?|candidate[s]?|candidate-home|candidatehome|myjobs|"
    r"login|signin|sign-in|account|profile|dashboard|confirmation|confirmed|thank-?you|"
    r"submitted|status|success|auth|invite|interview|onboarding|resume|tokens?)(?:[./;_-]|$)", re.I)
_PRIVATE_PARAM = re.compile(
    r"token|email|password|secret|session|signature|candidate|applicant|application|auth|"
    r"accesskey|^code$|^key$|^sig$|^jwt$|^ticket$", re.I)
_JOB_PATH = re.compile(
    r"(?:^|/)(?:jobs?|careers?|positions?|openings?|vacanc(?:y|ies)|requisitions?|"
    r"opportunit(?:y|ies)|postings?|roles?|job-details?|jobdetail|viewjob)(?:/|$)", re.I)
_JOB_HOST = re.compile(r"(?:^|[.-])(?:jobs?|careers?|recruiting|workable|myworkdayjobs|"
                       r"greenhouse|ashbyhq|lever|smartrecruiters|icims|jobvite|bamboohr)(?:[.-]|$)", re.I)
_IDS = posting_identity._JOB_ID_PARAMS - {"token"}
_INVALID = "Use the public job posting link, without sign-in or application details."


def clean_link(raw):
    """Strip tracking before queueing. Reject personal paths, ambiguous IDs and secrets."""
    def invalid():
        return radar.RadarError(400, "invalid_request", _INVALID)

    if not isinstance(raw, str) or len(raw) > posting.MAX_URL_CHARS or re.search(r"[\x00-\x1f\\]", raw):
        raise invalid()
    try:
        parts = urlsplit(raw.strip())
        path = unquote(parts.path)
        host = (parts.hostname or "").lower().rstrip(".")
        if (parts.scheme != "https" or parts.port not in (None, 443) or "@" in parts.netloc
                or not posting._public_host(host) or not re.search(r"[a-z]$", host)
                or host == "aspirely.me" or host.endswith(".aspirely.me")
                or _PRIVATE_PATH.search(path) or ".." in path.split("/")
                or re.search(r"[%@\\?#;\x00-\x1f]", path) or "//" in path
                or re.search(r"%2f", parts.path, re.I)):
            raise invalid()
        ids = {}
        for name, value in parse_qsl(parts.query, keep_blank_values=True, max_num_fields=64):
            key = name.lower()
            if _PRIVATE_PARAM.search(key):
                raise invalid()
            if key in _IDS:
                if key in ids or not posting._QUERY_VALUE_RE.fullmatch(value):
                    raise invalid()
                ids[key] = value
        if len(ids) > 1 or posting_identity.fragment_job_id(raw):
            raise invalid()
        if not (_JOB_PATH.search(path) or _JOB_HOST.search(host) or ids.keys() - {"id", "pid", "r_id", "req"}):
            raise invalid()
        if host in ("linkedin.com", "www.linkedin.com"):
            match = re.fullmatch(r"/jobs/view/(?:[^/]+-)?(\d{6,})/?", path)
            job = ids.get("currentjobid")
            if match and job and match[1] != job:
                raise invalid()
            if match or (path.startswith("/jobs/") and job and job.isdigit()):
                return "https://www.linkedin.com/jobs/view/" + (match[1] if match else job)
        link = "https://" + host + (parts.path.rstrip("/") or "/")
        # Radar's validation rejects unsafe characters and credentials. Preserve
        # job ID parameters beyond the subset that its browser clients use.
        clean = posting.clean_url(link)["url"]
        if clean != link:
            raise invalid()
        return clean + ("?" + urlencode(ids) if ids else "")
    except ValueError:
        raise invalid() from None


def prepare(email, data):
    if not isinstance(data, dict) or set(data) != {"url"}:
        raise radar.RadarError(400, "invalid_request", _INVALID)
    url = clean_link(data["url"])
    if posting._gate(email) != radar.MODE_ON:
        raise radar.RadarError(409, "ingest_off", "Job sharing is paused.")
    db = radar._db()
    radar._ensure_indexes(db)
    now = radar._utcnow()
    hour, _, end, _ = posting._windows(now)
    if not posting._take(db, f"{email}|share|{hour}", "shares", 20, end + timedelta(days=1)):
        raise radar.RadarError(429, "rate_limited", "Please try sharing again next hour.")
    return {"url": url, "user_email": email}


def _active_url(db, url):
    identity = inventory.compute_dedupe_identity(
        employer_id="", ats="", source="", source_job_id="", canonical_url=url,
        content_hash="", title_normalized="")
    if not identity["canonical_url_key"]:
        return False
    return db.job_postings.find_one({
        "status": inventory.STATUS_ACTIVE, "dedupe_group_id": identity["dedupe_group_id"],
        "canonical_url_key": identity["canonical_url_key"],
    }, {"_id": 1}) is not None


def _pending(db, key, url, resolved, now):
    # A link alone has no content to corroborate. Keep it separate from
    # Radar reports so repeated clicks never count toward its trust quorum.
    db[posting.STAGED].update_one(
        {"_id": "link:" + key},
        {"$setOnInsert": {"first_seen_at": now, "state": posting.STATE_OBSERVED,
                          "check_after": now + timedelta(hours=1),
                          "kind": "shared_link", "url": url, "host": urlsplit(url).hostname,
                          "vendor": resolved["vendor"]},
         "$set": {"last_seen_at": now, "expire_at": now + timedelta(days=posting.STAGED_KEEP_DAYS)}},
        upsert=True)
    return {"status": "pending"}


def _check_board(db, resolved, clean, email, now):
    """Fetch only from registry configuration. Never follow the submitted URL."""
    w = radar._worker()
    member = dict(resolved["member"])
    source = member["source"]
    wanted = f"{member['member_key']}:{resolved['raw_id']}" if resolved["raw_id"] else ""
    cutoff = now - timedelta(days=w.FRESHNESS_BOUNDARY_DAYS)
    earliest = min(cutoff, now - timedelta(days=inventory.EARLY_CAREER_MAX_AGE_DAYS))
    policy = w.HostPolicy()
    deadline = time.monotonic() + 18
    try:
        rows = w.list_member(member, cutoff=earliest, policy=policy, deadline=deadline, now=now)
    except (ValueError, OSError, TimeoutError):
        return "pending"
    # Exact board ID wins. A board may key a Workday posting by a different
    # bulletField, or publish a branded URL with the job ID in its query.
    row = next((r for r in rows if wanted and r["source_job_id"] == wanted), None)
    if row is None:
        if wanted and source != w.SOURCE_WORKDAY:
            return "pending"
        target = inventory.canonical_url_key(resolved["apply_url"] or clean)
        matches = [r for r in rows if target and inventory.canonical_url_key(r["url"]) == target]
        if len(matches) != 1:
            return "pending"
        row = matches[0]
    sjid = row["source_job_id"]
    if not sjid.startswith(member["member_key"] + ":") or not row.get("title") or not row.get("url"):
        return "unsupported"
    if _active_url(db, row["url"]):
        return "already_listed"
    existing = inventory.get_posting(source, sjid)
    if existing and existing.get("status") == inventory.STATUS_ACTIVE:
        return "already_listed"
    body = w.fetch_detail(row, member, policy=policy, deadline=deadline)
    full = w._listing_description_is_complete(row, member) or (
        len(body) >= w.MIN_USABLE_DESCRIPTION_CHARS and body != row.get("description"))
    if not radar.enabled() or radar.ingest_mode() != radar.MODE_ON:
        return "unavailable"
    decision = radar._write_rows(
        db, source, [{"row": row, "member": member, "body": body, "full": full}],
        mode=radar.MODE_ON, now=now, counts=radar._empty_counts(), written=[],
        fresh_cutoff=cutoff, email=email, verified_listing=True).get(sjid)
    if decision in ("created", "reopened", "updated", "touched"):
        return "added" if decision in ("created", "reopened") else "already_listed"
    return "unavailable"


def process(email, url, *, now=None):
    if posting._gate(email) != radar.MODE_ON:
        return {"status": "unavailable"}
    return _resolve_link(email, url, now or radar._utcnow())


def _resolve_link(email, url, now, *, retry=False):
    clean = clean_link(url)
    info = posting.clean_url(clean)
    info["url"] = clean
    resolved = posting.resolve(info)
    member = resolved["member"]
    db = radar._db()
    if member and resolved["raw_id"]:
        doc, _ = posting._held(db, resolved)
        if doc:
            if doc.get("status") == inventory.STATUS_ACTIVE:
                return {"status": "already_listed"}
            if doc.get("closed_reason") in radar.NO_REOPEN_REASONS:
                return {"status": "unavailable"}
        identity = (member["source"], member["member_key"], resolved["raw_id"])
    else:
        if not resolved["raw_id"] and (resolved["has_rule"] or not posting_identity.is_job_specific_url(clean)):
            return {"status": "unsupported"}
        identity = (inventory.canonical_url_key(resolved["apply_url"] or clean) or clean,)
    if _active_url(db, clean) or (resolved["apply_url"] and _active_url(db, resolved["apply_url"])):
        return {"status": "already_listed"}
    key = hashlib.sha256(repr(identity).encode()).hexdigest()

    def pending():
        return {"status": "pending"} if retry else _pending(db, key, clean, resolved, now)

    if not member:
        return pending()
    if not retry and db[posting.STAGED].find_one(
            {"_id": "link:" + key, "check_after": {"$gt": now}}, {"_id": 1}):
        return {"status": "pending"}

    # One short lease per posting across users and processes. Expiration also
    # handles a worker dying mid-check. Mongo's _id index arbitrates the race.
    leases = db[radar.USAGE]
    lease_id = "share:" + key
    token = uuid.uuid4().hex
    try:
        leases.update_one({"_id": lease_id, "expire_at": {"$lte": now}},
                          {"$set": {"token": token, "expire_at": now + timedelta(minutes=2)}},
                          upsert=True)
    except DuplicateKeyError:
        return {"status": "checking"}
    try:
        status = _check_board(db, resolved, clean, email, now)
        if status == "pending":
            return pending()
        if status in ("already_listed", "added"):
            db[posting.STAGED].delete_one({"_id": "link:" + key})
        return {"status": status}
    finally:
        leases.delete_one({"_id": lease_id, "token": token})


def retry_pending(*, now=None):
    """Check a bounded batch against inventory and newly registered boards.

    A scheduled retry can never extend retention or supply a second reporter.
    """
    now = now or radar._utcnow()
    counts = {"checked": 0, "resolved": 0}
    if not radar.enabled() or radar.ingest_mode() != radar.MODE_ON:
        return counts
    staged = radar._db()[posting.STAGED]
    deadline = time.monotonic() + 90
    due = {"kind": "shared_link", "check_after": {"$lte": now}, "expire_at": {"$gt": now}}
    for row in staged.find(due, {"url": 1}).sort("check_after", 1).limit(50):
        if time.monotonic() >= deadline:
            break
        claim = staged.update_one({**due, "_id": row["_id"]},
                                  {"$set": {"check_after": now + timedelta(hours=12)}})
        if not claim.matched_count:
            continue
        counts["checked"] += 1
        try:
            result = _resolve_link("", row["url"], now, retry=True)
            if result["status"] in ("added", "already_listed", "unavailable", "unsupported"):
                staged.delete_one({"_id": row["_id"], "kind": "shared_link"})
                counts["resolved"] += 1
        except Exception as exc:
            logger.warning("Job link recheck failed (%s)", type(exc).__name__)
    return counts
