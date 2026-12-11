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
    args = ap.parse_args()
    db = _db()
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
