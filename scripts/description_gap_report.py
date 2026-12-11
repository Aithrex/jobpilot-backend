#!/usr/bin/env python3
"""How many OPEN postings still lack a real job description, and why.

Read-only: it runs aggregations and writes nothing to the database. Run it
against production yourself (it reads `.env` like the other ops scripts):

    python scripts/description_gap_report.py [--markdown out.md] [--json out.json]

`description_health` (the 98%/99% watchdog) counts only postings the crawler
KNOWS it owes a body (`body_state: teaser`). It cannot see:

* bodies that are stored but too short to be a job description
  (`description_chars` under 300 or under 1,000), by vendor;
* careers-site pages the sitemap reader looked at and could not read
  (`job_sitemap_pages`, kind `no_jobposting`), by site, and whether that
  verdict came from an older reader that the next run will retry.

This report counts both. A missing `description_chars` is reported as
unknown, never as zero.
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "shared" / "python"))
sys.path.insert(0, str(ROOT))

THIN = 300
SHORT = 1000


def _db():
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env")
        load_dotenv(Path.cwd() / ".env")     # run from a worktree: the checkout's .env
    except ImportError:  # pragma: no cover - dotenv is a runtime dependency
        pass
    from utils.db_connect import DBConnect
    return DBConnect().get_db()


def thin_bodies(db) -> List[Dict[str, Any]]:
    """Open postings per (source, ats): how many bodies are thin or short."""
    rows = db["job_postings"].aggregate([
        {"$match": {"status": "active"}},
        {"$project": {"source": 1, "ats": 1, "body_state": 1,
                      "chars": {"$ifNull": ["$description_chars", -1]}}},
        {"$group": {
            "_id": {"source": "$source", "ats": "$ats"},
            "active": {"$sum": 1},
            "unknown": {"$sum": {"$cond": [{"$lt": ["$chars", 0]}, 1, 0]}},
            "thin": {"$sum": {"$cond": [{"$and": [{"$gte": ["$chars", 0]},
                                                   {"$lt": ["$chars", THIN]}]}, 1, 0]}},
            "short": {"$sum": {"$cond": [{"$and": [{"$gte": ["$chars", THIN]},
                                                    {"$lt": ["$chars", SHORT]}]}, 1, 0]}},
            "teaser": {"$sum": {"$cond": [{"$eq": ["$body_state", "teaser"]}, 1, 0]}},
        }},
    ], allowDiskUse=True)
    out = [{"source": r["_id"].get("source"), "ats": r["_id"].get("ats"),
            **{k: int(r[k]) for k in ("active", "unknown", "thin", "short", "teaser")}}
           for r in rows]
    out.sort(key=lambda r: -(r["thin"] + r["short"]))
    return out


def unread_pages(db) -> List[Dict[str, Any]]:
    """Per careers site: what the sitemap reader made of its job pages."""
    from services.ats_providers.job_sitemap import READER_VERSION
    rows = db["job_sitemap_pages"].aggregate([
        {"$group": {
            "_id": {"member": "$member_key", "kind": "$entry.kind",
                    "old": {"$lt": [{"$ifNull": ["$entry.reader", 1]}, READER_VERSION]}},
            "n": {"$sum": 1}}},
    ], allowDiskUse=True)
    by_member: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        key = r["_id"]
        m = by_member.setdefault(key.get("member") or "?", {"member": key.get("member") or "?",
                                                            "job": 0, "no_jobposting": 0,
                                                            "no_jobposting_old_reader": 0,
                                                            "gone": 0, "other": 0})
        kind = key.get("kind") or "other"
        if kind == "no_jobposting" and key.get("old"):
            m["no_jobposting_old_reader"] += int(r["n"])
        m[kind if kind in m else "other"] += int(r["n"])
    out = list(by_member.values())
    out.sort(key=lambda m: -m["no_jobposting"])
    return out


def board_breakdown(db, ats: str, now: datetime = None) -> List[Dict[str, Any]]:
    """One vendor, per board (tenant): what is owed and whether it was ever tried.

    `never_tried` = owed with no recorded attempt (a budget problem);
    `failed` = owed and attempted at least once (a route problem). The sample
    link is a short body's apply link, to look at by hand."""
    # Stored datetimes come back naive (UTC); compare like with like.
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(tzinfo=None)
    rows = db["job_postings"].aggregate([
        {"$match": {"status": "active", "ats": str(ats)[:60]}},
        {"$project": {
            "tenant": 1, "employer_name": 1, "canonical_url": 1, "detail_ref": 1, "first_seen_at": 1,
            "owed": {"$eq": ["$body_state", "teaser"]},
            "tried": {"$gt": [{"$ifNull": ["$detail_misses", 0]}, 0]},
            "waiting": {"$gt": [{"$ifNull": ["$detail_next_at", now]}, now]},
            "chars": {"$ifNull": ["$description_chars", -1]}}},
        {"$group": {
            "_id": "$tenant", "employer": {"$first": "$employer_name"},
            "open": {"$sum": 1},
            "owed": {"$sum": {"$cond": ["$owed", 1, 0]}},
            "never_tried": {"$sum": {"$cond": [{"$and": ["$owed", {"$eq": ["$tried", False]}]}, 1, 0]}},
            "failed": {"$sum": {"$cond": [{"$and": ["$owed", "$tried"]}, 1, 0]}},
            "waiting": {"$sum": {"$cond": [{"$and": ["$owed", "$waiting"]}, 1, 0]}},
            "short": {"$sum": {"$cond": [{"$and": [{"$gte": ["$chars", 0]},
                                                    {"$lt": ["$chars", SHORT]}]}, 1, 0]}},
            "oldest_owed": {"$min": {"$cond": ["$owed", "$first_seen_at", None]}},
            "sample": {"$max": {"$cond": [{"$and": [{"$gte": ["$chars", 0]},
                                                     {"$lt": ["$chars", SHORT]}]},
                                          "$canonical_url", None]}},
            "failed_ref": {"$max": {"$cond": [{"$and": ["$owed", "$tried"]},
                                              "$detail_ref", None]}},
        }},
    ], allowDiskUse=True)
    out = []
    for r in rows:
        oldest = r.get("oldest_owed")
        out.append({"tenant": r["_id"], "employer": r.get("employer"),
                    **{k: int(r[k]) for k in ("open", "owed", "never_tried", "failed",
                                              "waiting", "short")},
                    "oldest_owed": oldest.isoformat()[:10] if hasattr(oldest, "isoformat") else None,
                    "sample": r.get("sample"), "failed_ref": r.get("failed_ref")})
    out.sort(key=lambda b: -(b["owed"] + b["short"]))
    return out


def render_board(ats: str, boards: List[Dict[str, Any]]) -> str:
    lines = [f"# {ats}: per board", "",
             "`never tried` = owed, no fetch attempted yet (budget). `failed` = attempted "
             "and came back empty (route). `waiting` = retry not due yet.", "",
             "| Board | Employer | Open | Owed | Never tried | Failed | Waiting | "
             f"Under {SHORT} chars | Oldest owed | Sample short link | A failed page |",
             "|---|---|---:|---:|---:|---:|---:|---:|---|---|---|"]
    for b in boards[:40]:
        lines.append(f"| {b['tenant']} | {b['employer'] or ''} | {b['open']} | {b['owed']} "
                     f"| {b['never_tried']} | {b['failed']} | {b['waiting']} | {b['short']} "
                     f"| {b['oldest_owed'] or ''} | {b['sample'] or ''} | {b['failed_ref'] or ''} |")
    return "\n".join(lines) + "\n"


def render(report: Dict[str, Any]) -> str:
    lines = [f"# Description gap ({report['measured_at']})", "",
             f"Open postings with a stored body under {THIN} characters are **thin**; "
             f"{THIN} to {SHORT} are **short**. `unknown` = no length recorded.", "",
             "| Source | ATS | Open | Thin | Short | Unknown | Teaser (owed) |",
             "|---|---|---:|---:|---:|---:|---:|"]
    for r in report["bodies"][:40]:
        lines.append(f"| {r['source']} | {r['ats']} | {r['active']} | {r['thin']} | {r['short']} "
                     f"| {r['unknown']} | {r['teaser']} |")
    t = report["totals"]
    lines += ["", f"**All sources:** {t['active']} open, {t['thin']} thin, {t['short']} short, "
                  f"{t['unknown']} unknown, {t['teaser']} owed.", "",
              "## Careers-site pages the sitemap reader could not read", "",
              "| Site (member) | Read as job | Not a job | Of which older reader | Gone |",
              "|---|---:|---:|---:|---:|"]
    for m in report["pages"][:60]:
        lines.append(f"| {m['member']} | {m['job']} | {m['no_jobposting']} "
                     f"| {m['no_jobposting_old_reader']} | {m['gone']} |")
    if not report["pages"]:
        lines.append("| (no pages cached yet) | | | | |")
    lines += ["", "Pages under an older reader are read again on the next crawl run, "
                  "so that column shrinks on its own."]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--markdown")
    ap.add_argument("--json")
    ap.add_argument("--board", action="append", default=[],
                    help="per-board breakdown for this ATS (repeatable), e.g. phenom")
    args = ap.parse_args()
    db = _db()
    if args.board:
        text = "\n".join(render_board(a, board_breakdown(db, a)) for a in args.board)
        print(text)
        if args.markdown:
            Path(args.markdown).write_text(text, encoding="utf-8", newline="\n")
        return 0
    bodies = thin_bodies(db)
    report = {
        "measured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bodies": bodies,
        "totals": {k: sum(r[k] for r in bodies) for k in ("active", "unknown", "thin", "short", "teaser")},
        "pages": unread_pages(db),
    }
    text = render(report)
    print(text)
    if args.markdown:
        Path(args.markdown).write_text(text, encoding="utf-8", newline="\n")
    if args.json:
        Path(args.json).write_text(json.dumps(report, indent=1), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
