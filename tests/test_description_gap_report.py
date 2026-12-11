"""scripts/description_gap_report.py counts thin bodies and unread careers pages (mongomock)."""
import importlib.util
from pathlib import Path

import mongomock

_SPEC = importlib.util.spec_from_file_location(
    "description_gap_report", Path(__file__).resolve().parents[1] / "scripts" / "description_gap_report.py")
gap = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(gap)


def _db():
    db = mongomock.MongoClient()["aspirely_db"]
    db["job_postings"].insert_many([
        {"status": "active", "source": "career-pages", "ats": "job_sitemap", "description_chars": 120},
        {"status": "active", "source": "career-pages", "ats": "job_sitemap", "description_chars": 650},
        {"status": "active", "source": "career-pages", "ats": "job_sitemap", "description_chars": 4000},
        {"status": "active", "source": "career-pages", "ats": "job_sitemap"},
        {"status": "active", "source": "oracle", "ats": "oracle", "description_chars": 50,
         "body_state": "teaser"},
        {"status": "closed", "source": "oracle", "ats": "oracle", "description_chars": 10},
    ])
    db["job_sitemap_pages"].insert_many([
        {"member_key": "pnc", "url": "a", "entry": {"kind": "job", "reader": 2}},
        {"member_key": "pnc", "url": "b", "entry": {"kind": "no_jobposting"}},
        {"member_key": "pnc", "url": "c", "entry": {"kind": "no_jobposting", "reader": 2}},
        {"member_key": "pnc", "url": "d", "entry": {"kind": "gone"}},
    ])
    return db


def test_thin_short_and_unknown_are_counted_apart_and_closed_rows_ignored():
    rows = {(r["source"], r["ats"]): r for r in gap.thin_bodies(_db())}
    cp = rows[("career-pages", "job_sitemap")]
    assert (cp["active"], cp["thin"], cp["short"], cp["unknown"], cp["teaser"]) == (4, 1, 1, 1, 0)
    oracle = rows[("oracle", "oracle")]
    assert (oracle["active"], oracle["thin"], oracle["teaser"]) == (1, 1, 1)


def test_unread_pages_split_out_verdicts_an_older_reader_gave():
    (pnc,) = gap.unread_pages(_db())
    assert pnc == {"member": "pnc", "job": 1, "no_jobposting": 2,
                   "no_jobposting_old_reader": 1, "gone": 1, "other": 0}


def test_render_reports_unknown_not_zero():
    db = _db()
    bodies = gap.thin_bodies(db)
    text = gap.render({"measured_at": "2026-12-11T00:00:00+00:00", "bodies": bodies,
                       "totals": {k: sum(r[k] for r in bodies)
                                  for k in ("active", "unknown", "thin", "short", "teaser")},
                       "pages": gap.unread_pages(db)})
    assert "1 unknown" in text and "| pnc | 1 | 2 | 1 | 1 |" in text


def test_board_breakdown_tells_budget_from_route():
    from datetime import datetime, timedelta, timezone
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    db = mongomock.MongoClient()["aspirely_db"]
    db["job_postings"].insert_many([
        {"status": "active", "ats": "phenom", "tenant": "tjx", "body_state": "teaser",
         "description_chars": 200, "canonical_url": "https://jobs.tjx.com/a",
         "first_seen_at": now - timedelta(days=3)},
        {"status": "active", "ats": "phenom", "tenant": "tjx", "body_state": "teaser",
         "description_chars": 200, "detail_misses": 2, "detail_ref": "https://jobs.tjx.com/us/en/job/1/x", "detail_next_at": now + timedelta(hours=5),
         "first_seen_at": now - timedelta(days=1)},
        {"status": "active", "ats": "phenom", "tenant": "tjx", "body_state": "full",
         "description_chars": 5000},
        {"status": "active", "ats": "ukg", "tenant": "x", "description_chars": 10},
    ])
    (tjx,) = gap.board_breakdown(db, "phenom", now)
    assert (tjx["open"], tjx["owed"], tjx["never_tried"], tjx["failed"], tjx["waiting"],
            tjx["short"]) == (3, 2, 1, 1, 1, 2)
    assert tjx["oldest_owed"] == "2026-12-08" and tjx["sample"] == "https://jobs.tjx.com/a"
    assert tjx["failed_ref"] == "https://jobs.tjx.com/us/en/job/1/x"
    assert "| tjx |" in gap.render_board("phenom", [tjx])
