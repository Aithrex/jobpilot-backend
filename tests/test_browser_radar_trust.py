"""An account that is not trusted cannot decide alone what other people see."""
import time
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

from _vg_support import current_db
from services import browser_radar_service as radar
from services import browser_radar_trust as trust
from services import job_ingest_worker as w
from services import job_inventory_service as inv

A, B, NEW, OWNER = "a@example.com", "b@example.com", "new@example.com", "owner@example.com"
NOW = datetime.now(timezone.utc)
BODY = "<p>Requirements: 3+ years of Python and AWS. You will build backend services.</p>" * 20
COLLS = ("job_postings", "users", "job_parse_queue", radar.REPORTS, radar.BATCHES, radar.USAGE,
         radar.LEASES, radar.FLEET)
MEMBER = {"member_key": "acme", "source": w.SOURCE_WORKDAY, "vendor": "workday", "tenant": "acme",
          "wd_host": "wd5", "site": "External", "display_name": "Acme Corp", "industry": "tech"}


@pytest.fixture()
def db(monkeypatch):
    d = current_db()
    for c in COLLS:
        d[c].delete_many({})
    radar.reset_stats_cache()
    monkeypatch.setattr(w, "registry_members",
                        lambda s: [dict(MEMBER)] if w.normalize_source(s) == w.SOURCE_WORKDAY else [])
    monkeypatch.setenv("BROWSER_RADAR_CONTRIBUTORS", OWNER)
    monkeypatch.delenv("BROWSER_RADAR_CONTRIBUTORS_SCOPE", raising=False)
    monkeypatch.delenv("BROWSER_RADAR_INGEST", raising=False)
    for email, days in ((A, 30), (B, 31), (NEW, 1)):
        d.users.insert_one({"_id": ObjectId.from_datetime(NOW - timedelta(days=days)), "email": email})
    yield d
    for c in COLLS:
        d[c].delete_many({})


def post(title="Backend Engineer", place="US, CA, Santa Clara", path="JR1"):
    return {"title": title, "externalPath": f"/job/US/Backend_{path}", "bulletFields": ["JR1"],
            "postedOn": "Posted Today", "locationsText": place, "timeType": "Full time"}


def send(email, p=None, body=None):
    p = p or post()
    details = [{"externalPath": p["externalPath"], "jobPostingInfo": {"jobDescription": body}}] if body else []
    out = radar.ingest_batch(email, {"batch_id": f"batch-{time.monotonic_ns()}", "boards": [
        {"tenant": "acme", "wd_host": "wd5", "site": "External", "domain": "myworkdayjobs.com",
         "search_text": "x", "postings": [p], "details": details}]}, now=NOW)
    return out["postings"]


def held():
    return inv.get_posting("workday", "acme:JR1")


def test_one_account_cannot_add_a_posting(db):
    assert send(A)["pending"] == 1 and held() is None
    assert send(A)["pending"] == 1 and held() is None


def test_a_second_account_confirms_it(db):
    send(A)
    out = send(B)
    assert out["created"] == 1 and out["pending"] == 0 and held()["status"] == "active"


@pytest.mark.parametrize("other", [post(title="Pay a fee"), post(place="US, TX, Austin"), post(path="JR2")])
def test_a_different_report_confirms_nothing(db, other):
    send(A)
    assert send(B, other)["pending"] == 1 and held() is None


@pytest.mark.parametrize("who", [NEW, "nobody@example.com"])
def test_a_young_or_unknown_account_never_counts(db, who):
    assert send(who)["pending"] == 1
    assert send(A)["pending"] == 1 and held() is None


def test_one_accounts_description_is_not_used(db):
    send(A, body="<p>Wire the fee to this address.</p>" * 20)
    send(B)
    assert held()["body_state"] == "teaser"
    assert send(A, body="<p>Wire the fee to this address.</p>" * 20)["updated"] == 0
    assert held()["body_state"] == "teaser"


def test_two_accounts_with_the_same_description_fill_it(db):
    send(A, body=BODY)
    send(B, body=BODY)
    assert held()["body_state"] == "full"


def test_a_description_can_be_confirmed_after_the_posting(db):
    send(A)
    send(B)
    assert send(A, body=BODY)["touched"] == 1 and held()["body_state"] == "teaser"
    assert send(B, body=BODY)["updated"] == 1 and held()["body_state"] == "full"


def test_one_account_cannot_reopen_a_closed_posting(db):
    send(OWNER)
    inv.close_posting("workday", "acme:JR1", reason="unverified", now=NOW)
    assert send(A)["pending"] == 1 and held()["status"] != "active"
    assert send(B)["reopened"] == 1 and held()["status"] == "active"


def test_one_account_still_refreshes_an_open_posting(db):
    send(OWNER, body=BODY)
    assert send(A)["touched"] == 1
    assert db[radar.REPORTS].count_documents({}) == 0


def test_a_trusted_account_writes_at_once(db):
    assert send(OWNER, body=BODY)["created"] == 1 and held()["body_state"] == "full"


def test_a_failed_check_confirms_nothing(db, monkeypatch):
    send(A)
    monkeypatch.setattr(trust, "_established", lambda *a: (_ for _ in ()).throw(RuntimeError("down")))
    assert send(B)["pending"] == 1 and held() is None


def test_dry_run_records_no_report(db, monkeypatch):
    monkeypatch.setenv("BROWSER_RADAR_INGEST", "dry_run")
    send(A)
    assert db[radar.REPORTS].count_documents({}) == 0


def test_reports_hold_no_email_and_at_most_two_names(db):
    send(A)
    send(B)
    for doc in db[radar.REPORTS].find({}):
        assert len(doc["by"]) == 2 and "example.com" not in str(doc) and doc["expire_at"]


def test_admin_sees_what_waits(db):
    send(A)
    out = radar.uploads_summary(7)
    assert out["pending_reports"] == 1 and out["rows"][0]["pending"] == 1
