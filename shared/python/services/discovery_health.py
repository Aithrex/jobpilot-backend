"""Bounded delivery diagnostics for the existing scheduled board refresh.

A supply flag is a review cue. These are server-side US default estimates,
before browser-only filters. Never change a user's search or infer scarcity.
"""
from collections import Counter
from datetime import timedelta, timezone
import logging
import re

from services import experience_view, fit_score, inventory_feed as feed

logger = logging.getLogger(__name__)


def reach(rows, levels, titles):
    """Count unique, dated, actionable good matches on a completed board."""
    counts = Counter(jobs_7d=0, duplicate_ids=0, missing_links=0, undated=0,
                     outside_us=0, level_filtered=0, sponsor_refusal=0, unsupported=0,
                     low_score=0, related_only=0, outside_window=0)
    seen, employers, covered = set(), set(), set()
    patterns = {p: re.compile(pattern, re.I)
                for p in feed.title_phrases(titles, cap=52) if (pattern := feed.title_pattern([p]))}
    for row in rows:
        if row.get("related_opportunity"):
            counts["related_only"] += 1
            continue
        age = row.get("days_ago")
        if age is None:
            counts["undated"] += 1
            continue
        if not 0 <= age < 7:
            counts["outside_window"] += 1
            continue
        if not row.get("geo_us", True):
            counts["outside_us"] += 1
            continue
        band = experience_view._VIEW_OF_BAND.get(row.get("seniority"))
        if levels and band and band not in levels:
            counts["level_filtered"] += 1
            continue
        if row.get("sponsorship") == "refused":
            counts["sponsor_refusal"] += 1
            continue
        if not str(row.get("apply_link") or "").startswith(("https://", "http://")):
            counts["missing_links"] += 1
            continue
        key = row.get("job_id") or row["apply_link"]
        if key in seen:
            counts["duplicate_ids"] += 1
            continue
        seen.add(key)
        if not feed._supported_match(row):
            counts["unsupported"] += 1
            continue
        if (row.get("match_score") or 0) < 65:
            counts["low_score"] += 1
            continue
        counts["jobs_7d"] += 1
        employer = row.get("canonical_employer_id") or str(row.get("company") or "").casefold()
        if employer:
            employers.add(employer)
        title = row.get("title") or ""
        covered.update(p for p, rx in patterns.items() if p not in covered and rx.search(title))
    jobs = counts["jobs_7d"]
    priority = "zero" if not jobs else "thin" if jobs < 10 or len(employers) < 3 else "normal"
    # The largest observed loss within the week is a place to investigate,
    # never evidence that the user should loosen a constraint.
    losses = {
        "eligibility_or_preferences": counts["outside_us"] + counts["level_filtered"] + counts["sponsor_refusal"],
        "match_evidence": counts["unsupported"] + counts["low_score"],
        "listing_quality": counts["missing_links"] + counts["duplicate_ids"],
    }
    review = None
    if priority != "normal":
        if any(losses.values()):
            review = max(losses, key=losses.get)
        elif not jobs and (counts["outside_window"] or counts["undated"]):
            review = "fresh_supply"
        elif jobs and len(employers) < 3:
            review = "employer_breadth"
        else:
            review = "retrieval_or_supply"
    return dict(counts, employers_7d=len(employers), unmatched_phrases=len(patterns) - len(covered),
                priority=priority, review=review)


def check_sources(db, now, boards):
    """Separate stale validation from failure. Never promote a catalog entry."""
    boards = set(boards)
    result = {f"{v}:{s}": "unverified" for v, s in boards}
    fields = {"tenant": 1, "ats_vendor": 1, "state": 1, "last_checked_at": 1}
    query = {"tenant": {"$in": sorted({s for _, s in boards})}}
    for doc in db.career_sources.find(query, fields, max_time_ms=1500).limit(200):
        key = (doc.get("ats_vendor"), doc.get("tenant"))
        if key not in boards:
            continue
        state, checked = doc.get("state"), doc.get("last_checked_at")
        if state in ("validated", "empty"):
            if not checked or checked.replace(tzinfo=timezone.utc) < now - timedelta(days=30):
                state = "recheck"
        elif state not in ("blocked", "dead", "moved"):
            state = "review"
        result[":".join(key)] = state
    return result


def review_catalog(db, now):
    """Rotate through all catalog industries even when no user opens a board."""
    from services.career_pages_catalog import CAREER_PAGES_CATALOG
    # Compare the normalized identity used by the registry. The catalog
    # still keeps the employer's original casing for outbound requests.
    boards = sorted({(m["ats"].strip().lower(), m["slug"].strip().lower()) for m in CAREER_PAGES_CATALOG
                     if m.get("ats") and m.get("slug")})
    if not boards:
        return
    # One scheduled tick every ten minutes, with 24 sources per tick.
    offset = int(now.timestamp() // 600) * 24 % len(boards)
    sample = (boards + boards)[offset:offset + 24]
    states = check_sources(db, now, sample)
    logger.info("career source review states=%s follow_up=%s", dict(Counter(states.values())),
                {k: v for k, v in states.items() if v not in ("validated", "empty")})


def review_board(db, email, sig, params, tabs, seconds):
    """Run only after both sources complete. No emails or raw titles in logs."""
    if set(tabs) != {"careers", "workday"}:
        logger.warning("board delivery incomplete sources=%s", sorted(tabs))
        return
    levels = experience_view.for_user(email).get("levels") or []
    titles = params.get("titles") or []
    info = reach((r for rows in tabs.values() for r in rows), levels, titles)
    families = {fit_score.classify_role(t) for t in titles} - {None}
    query = {"user_email": email, "source": "careers", "sig": sig}
    # One small diagnostic attached to the existing expiring snapshot. Compare
    # only like searches, never retain a separate user history.
    old = db.board_snapshots.find_one(query, {"delivery.jobs_7d": 1}) or {}
    previous = (old.get("delivery") or {}).get("jobs_7d")
    info["declined"] = previous is not None and previous >= 10 and info["jobs_7d"] < previous / 2
    info["slow_build"] = seconds > 5
    db.board_snapshots.update_one(query, {"$set": {"delivery": info}})
    logger.info("board delivery families=%s stats=%s", sorted(families), info)
