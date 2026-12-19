"""Read-only comparison of verified registrations with Google OAuth testers."""
from __future__ import annotations

import re

from services.gmail_access_service import normalize_address, require_testing, seat_limit
from utils.db_connect import DBConnect

PROVIDERS = ("google", "github", "linkedin", "microsoft", "apple")


def _key(address: str) -> str:
    """Group personal Gmail aliases only. Workspace addresses can differ by dots."""
    name, domain = address.split("@")
    if domain in {"gmail.com", "googlemail.com"}:
        return name.split("+")[0].replace(".", "") + "@gmail.com"
    return address


def _snapshot(text: str) -> set[str]:
    addresses = set()
    for item in re.split(r"[\s,;]+", text):
        if not item:
            continue
        address = normalize_address(item)
        if not address:
            raise ValueError("Invalid tester snapshot")
        addresses.add(_key(address))
    return addresses


def _plan(db, known: set[str], include_custom_domains: bool):
    """Use matching verified identities as in auth._email_is_verified. Read no tokens."""
    requested = {}
    linked = set()
    for row in db.gmail_connections.find({}, {"gmail_address": 1, "user_email": 1}):
        address = normalize_address(row.get("gmail_address"))
        if address:
            known.add(_key(address))
        linked.add(normalize_address(row.get("user_email")))
    for row in db.gmail_access.find({"state": {"$in": ["approved", "requested"]}},
                                    {"user_email": 1, "google_email": 1, "state": 1}):
        account = normalize_address(row.get("user_email"))
        address = normalize_address(row.get("google_email"))
        if row["state"] == "approved":
            if address:
                known.add(_key(address))
            linked.add(account)
        elif account:
            requested[account] = address

    fields = {"email": 1, "email_verified": 1}
    for provider in PROVIDERS:
        for field in ("email", "email_verified"):
            fields[f"oauth_identities.{provider}.{field}"] = 1
    query = {"is_deleted": {"$ne": True}, "status": {"$in": [None, "active"]}}
    candidates = {}
    held = 0
    alternate = 0
    # Requesters first, then oldest registrations. Stable order across reruns.
    for user in db.users.find(query, fields).sort([("created_at", 1), ("_id", 1)]):
        email = normalize_address(user.get("email"))
        if not email or email in linked or _key(email) in known:
            continue
        identities = user.get("oauth_identities")
        verified = {
            provider for provider, identity in (identities.items() if isinstance(identities, dict) else [])
            if isinstance(identity, dict) and identity.get("email_verified") is True
            and normalize_address(identity.get("email")) == email
        }
        if user.get("email_verified") is not True and not verified:
            continue
        if email in requested and requested[email] != email:
            alternate += 1
            continue
        if email.endswith(("@gmail.com", "@googlemail.com")):
            name = email.split("@")[0].split("+")[0]
            if not re.fullmatch(r"[a-z0-9]+(?:\.[a-z0-9]+)*", name):
                continue
            address = name + "@gmail.com"
        elif "google" in verified or include_custom_domains:
            address = email
        else:
            held += 1
            continue
        key = _key(address)
        if key not in candidates or email in requested:
            candidates[key] = (email not in requested, address)
    return [address for _, address in sorted(candidates.values(), key=lambda item: item[0])], held, alternate


def preview(existing: str, used: int, *, include_custom_domains: bool = False) -> dict:
    """Plan only. Addresses are returned only to the authenticated admin or local owner."""
    require_testing()
    if not isinstance(existing, str) or len(existing) > 32000 or type(used) is not int or not 0 <= used <= 100:
        raise ValueError("Supply the tester list and quota used (0 to 100).")
    listed = _snapshot(existing)
    if used < len(listed) or (used and not listed):
        raise ValueError("Check the tester list and the quota used in Google Cloud.")
    eligible, held, alternate = _plan(DBConnect().get_db(), listed, include_custom_domains)
    limit = min(100, seat_limit())
    consumed = max(len(listed), used)
    batch = eligible[:max(0, limit - consumed)]
    return {
        "eligible": len(eligible), "custom_domains_held": held, "alternate_requests_held": alternate,
        "known_or_consumed": consumed, "limit": limit, "deferred": len(eligible) - len(batch),
        "addresses": batch,
    }
