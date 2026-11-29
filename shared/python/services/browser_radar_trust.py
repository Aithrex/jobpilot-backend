"""Who may change the shared job list on their word alone.

Every signed-in account may SEND listings. An account that is not trusted may
not decide, alone, what other people see: a new posting, a closed posting
coming back, or a description waits until a second account reports the same
thing. Trusted accounts are admins and `BROWSER_RADAR_CONTRIBUTORS`.

Only a digest of what was reported is kept, with pseudonymous reporters. An
account younger than `MIN_ACCOUNT_DAYS` cannot count as a reporter, so a batch
of fresh accounts cannot confirm each other on the day they are made.

A sighting of a posting we already hold open needs none of this: it changes
only when the posting was last seen.
"""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Set, Tuple

from services import browser_radar_service as radar

logger = logging.getLogger(__name__)

REPORTS = radar.REPORTS
REPORT_DAYS = 14
MIN_ACCOUNT_DAYS = 3
QUORUM = 2


def trusted(email: Any) -> bool:
    """Admins and listed contributors, whatever the sending scope is."""
    return radar.is_listed(email)


def _established(db, email: str, now: datetime) -> bool:
    """Old enough to count. Read from the account's own id, which no request
    can set; `created_at` only when the id carries no time. Unknown is no."""
    doc = db["users"].find_one({"email": email.strip()}, {"_id": 1, "created_at": 1})
    if not doc:
        return False
    made = getattr(doc.get("_id"), "generation_time", None) or doc.get("created_at")
    made = radar._aware(made)
    return bool(made and now - made >= timedelta(days=MIN_ACCOUNT_DAYS))


def _squash(value: Any) -> str:
    return " ".join(str(value or "").lower().split())


def _place(value: Any) -> str:
    if isinstance(value, dict):
        value = value.get("raw") or value.get("name")
    return _squash(value)


def _digest(*parts: Any) -> str:
    return hashlib.sha256(json.dumps(parts).encode("utf-8")).hexdigest()


def keys_for(src: str, entry: Dict[str, Any]) -> Tuple[str, str]:
    """`(listing key, body key)`: what two accounts must agree on."""
    row = entry["row"]
    sjid = str(row.get("source_job_id") or "")
    places = sorted(_place(p) for p in (row.get("locations") or []))
    # `salary` and the like never come from a browser; these are what it sets.
    listing = _digest("listing", src, sjid, _squash(row.get("title")),
                      str(row.get("url") or row.get("canonical_url") or ""), places)
    body = _digest("body", src, sjid, _squash(entry.get("body"))) if entry.get("body") else ""
    return listing, body


def confirmed(db, email: str, keys: Iterable[str], *, now: datetime) -> Set[str]:
    """Record this account's report of each key and return the keys two
    different established accounts have now reported. Any failure confirms
    nothing."""
    from pymongo.errors import BulkWriteError

    from services.browser_radar_fleet import account_pseudonym

    ids: List[str] = sorted({k for k in keys if k})
    if not ids:
        return set()
    try:
        if not _established(db, email, now):
            return set()
        who = account_pseudonym(email)
        if not who:
            return set()
        expire = now + timedelta(days=REPORT_DAYS)
        coll = db[REPORTS]
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            have = {d["_id"] for d in coll.find({"_id": {"$in": chunk}}, {"_id": 1})}
            missing = [{"_id": k, "by": [], "expire_at": expire} for k in chunk if k not in have]
            if missing:
                try:
                    coll.insert_many(missing, ordered=False)
                except BulkWriteError:
                    pass  # another worker made the same row first
            coll.update_many({"_id": {"$in": chunk}}, {"$set": {"expire_at": expire}})
            # A key that has its quorum takes no more names.
            coll.update_many({"_id": {"$in": chunk}, f"by.{QUORUM - 1}": {"$exists": False}},
                             {"$addToSet": {"by": who}})
        out: Set[str] = set()
        for start in range(0, len(ids), 500):
            for doc in coll.find({"_id": {"$in": ids[start:start + 500]}}, {"by": 1}):
                if len(doc.get("by") or []) >= QUORUM:
                    out.add(doc["_id"])
        return out
    except Exception as exc:
        logger.warning("radar: report check failed (%s)", type(exc).__name__)
        return set()


def pending_count(db=None) -> Any:
    """Reports still waiting for a second account. None = could not be read."""
    try:
        db = db if db is not None else radar._db()
        return int(db[REPORTS].count_documents({f"by.{QUORUM - 1}": {"$exists": False},
                                               "by.0": {"$exists": True}}))
    except Exception as exc:
        logger.warning("radar: pending count failed (%s)", type(exc).__name__)
        return None
