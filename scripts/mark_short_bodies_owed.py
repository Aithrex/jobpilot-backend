#!/usr/bin/env python3
"""Mark open postings whose stored body is a listing summary as still owed
their full description. Dry run by default.

A vendor that gains a description route (`has_detail`) reaches NEW postings at
once, but every posting it already stored is `body_state: full`, and the
crawler never fetches a full posting again. UKG is the case this was written
for (2026-12-11): 2,822 open postings, every one holding the listing's
~800-character `BriefDescription`, while the posting page carries the whole
text.

This sets `body_state: teaser` on open postings of ONE vendor whose stored body
is under the crawler's full-body length (`FULL_LISTING_BODY_CHARS`), and clears
their retry schedule, so the crawler's own backlog (`_owed_backlog`, oldest
first, paced, `JOB_INGEST_BACKLOG_PER_MEMBER` per board per run) fetches them.
It sends no request to any employer itself.

    python scripts/mark_short_bodies_owed.py --vendor ukg            # report only
    python scripts/mark_short_bodies_owed.py --vendor ukg --apply

Only vendors whose provider declares `has_detail` are accepted: marking a
posting owed where there is no route would leave it owed forever.
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "shared" / "python"))
sys.path.insert(0, str(ROOT))


def _db():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        load_dotenv(Path.cwd() / ".env")
    except ImportError:  # pragma: no cover
        pass
    from utils.db_connect import DBConnect
    return DBConnect().get_db()


def vendor_with_route(vendor: str) -> str:
    """The vendor name if its provider fetches descriptions, else ""."""
    from services.ats_providers import registry
    provider = registry.get(str(vendor or "").strip().lower())
    return provider.vendor if provider is not None and getattr(provider, "has_detail", False) else ""


def selector(vendor: str) -> dict:
    from services.job_ingest_worker import FULL_LISTING_BODY_CHARS
    return {"status": "active", "ats": vendor, "body_state": {"$ne": "teaser"},
            "description_chars": {"$lt": int(FULL_LISTING_BODY_CHARS)}}


def run(db, vendor: str, *, apply: bool) -> dict:
    query = selector(vendor)
    coll = db["job_postings"]
    by_board = Counter(str(d.get("tenant") or "?") for d in coll.find(query, {"tenant": 1}))
    changed = 0
    if apply and by_board:
        changed = coll.update_many(query, {
            "$set": {"body_state": "teaser"},
            "$unset": {"detail_next_at": "", "detail_misses": "", "detail_last_attempt_at": ""},
        }).modified_count
    return {"vendor": vendor, "selected": sum(by_board.values()), "boards": dict(by_board),
            "changed": changed}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--vendor", required=True, help="one vendor, e.g. ukg")
    ap.add_argument("--apply", action="store_true", help="write (default: report only)")
    args = ap.parse_args(argv)
    vendor = vendor_with_route(args.vendor)
    if not vendor:
        print(f"refused: {args.vendor!r} has no description route (has_detail), "
              "so its postings could never be fetched")
        return 2
    out = run(_db(), vendor, apply=args.apply)
    print(f"{vendor}: {out['selected']:,} open postings with a body under the full length, "
          f"on {len(out['boards'])} boards")
    for tenant, n in sorted(out["boards"].items(), key=lambda kv: -kv[1])[:20]:
        print(f"  {tenant:24s} {n:6,}")
    if args.apply:
        print(f"marked owed: {out['changed']:,}. The crawler fetches them over the next runs.")
    else:
        print("dry run: nothing written. Add --apply to mark them owed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
