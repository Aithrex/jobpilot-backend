"""HTTP through scheduled ingestion, with no network or real database."""
import copy
import hashlib
import hmac
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from _vg_support import assert_in_memory, load_service_app
from services import job_ingest_worker as worker, job_inventory_service as inventory, scheduled_jobs

PATH = "/api/jobs/webhooks/muse"
SECRET = "local-test-" + "a" * 32
TOKEN = "a7" * 32
URL = "https://acme.wd5.myworkdayjobs.com/External/job/Austin/Software-Engineer_JR1001"
BODY = ("Build reliable distributed data pipelines for our engineering team in Austin.\n"
        "Minimum qualifications\n3 years of Python experience.\nPreferred qualifications\nSQL and Docker.")


@pytest.fixture(scope="module")
def app():
    return load_service_app("jobs")


@pytest.fixture
def db(mock_db, monkeypatch):
    from services import muse_webhook
    assert_in_memory(mock_db)
    muse_webhook._events.cache_clear()
    for name in ("muse_events", "muse_coverage", "job_postings", "posting_sightings"):
        mock_db[name].delete_many({})
    monkeypatch.setenv("MUSE_WEBHOOK_SECRET", SECRET)
    monkeypatch.delenv("MUSE_WEBHOOK_AUTH", raising=False)
    monkeypatch.delenv("MUSE_WEBHOOK_KEY_SHA256", raising=False)
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "on")
    members = [{"member_key": "acme", "source": "workday", "vendor": "workday",
                "tenant": "acme", "wd_host": "wd5", "site": "External",
                "display_name": "Acme Corp", "industry": "tech"}]
    monkeypatch.setattr(worker, "registry_members", lambda s: members if s == "workday" else [])

    def forbidden(*args, **kwargs):
        pytest.fail("Muse must supply the JD. Do not fetch the job.")

    monkeypatch.setattr("requests.Session.request", forbidden)
    monkeypatch.setattr(worker, "fetch_detail", forbidden)
    monkeypatch.setattr(worker, "list_member", forbidden)
    return mock_db


@pytest.fixture
def event():
    return {"event": "job.found", "event_id": "evt_test_123", "idempotency_key": "acme:JR1001:found:v1",
            "job": {"source": "workday", "url": URL, "req_id": "JR1001", "company": "Acme Corp",
                    "posted_at": (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat(),
                    "location": "Austin, TX", "title": "Software Engineer", "description": BODY}}


def send(app, event, *, offset=0, sign=True, **override):
    stamp = int(time.time()) + offset
    event = dict(event, sent_at=datetime.fromtimestamp(stamp, timezone.utc).isoformat())
    body = json.dumps(event).encode()
    headers = {"X-Timestamp": str(stamp), "X-Job-Event": event["event"],
               "Idempotency-Key": event["idempotency_key"],
               "X-Signature": "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()}
    if not sign:
        del headers["X-Signature"]
    headers.update(override)
    return app.test_client().post(PATH, data=body, headers=headers, content_type="application/json")


def drain():
    return scheduled_jobs.dispatch_scheduled("muse_ingest")["result"]


def test_legacy_repair_reads_in_expiry_index_order(db, monkeypatch):
    from services import muse_webhook
    cursor = type(db.job_postings.find({}))
    hints = []
    original = cursor.hint

    def record_hint(self, name):
        hints.append(name)
        return original(self, name)

    monkeypatch.setattr(cursor, "hint", record_hint)
    assert muse_webhook._extend_short_expiries(db, datetime.now(timezone.utc)) == 0
    assert hints == [inventory.RETENTION_INDEX_NAME]


def test_muse_uses_month_window_and_corrects_legacy_expiry_without_redating(app, db, event):
    assert send(app, event).status_code == 202
    drain()
    doc = db.job_postings.find_one()
    published = doc["posted_at"]
    target = published + timedelta(days=30)
    assert doc["expire_at"] == target
    legacy = published + timedelta(days=7)
    db.job_postings.update_one({}, {"$set": {"expire_at": legacy}})
    for i, fields in enumerate([{"pinned": True}, {"status": "closed"}, {"origin": "crawler"}]):
        db.job_postings.insert_one({**doc, "_id": str(i), "source_job_id": str(i),
                                    "job_id": str(i), "expire_at": legacy, **fields})
    drain()
    assert db.job_postings.count_documents({"expire_at": legacy}) == 3
    assert db.job_postings.find_one({"_id": doc["_id"]})["expire_at"] == target
    drain()
    inventory.expire_aged_postings(now=(published + timedelta(days=9)).replace(tzinfo=timezone.utc))
    live = db.job_postings.find_one({"_id": doc["_id"]})
    assert live["posted_at"] == published and live["expire_at"] == target and live["status"] == "active"
    inventory.expire_aged_postings(now=(published + timedelta(days=31)).replace(tzinfo=timezone.utc))
    assert db.job_postings.find_one({"_id": doc["_id"]})["status"] == "closed"


def test_bearer_dry_run_and_delivery(app, db, event, monkeypatch):
    monkeypatch.delenv("MUSE_WEBHOOK_SECRET")
    monkeypatch.setenv("MUSE_WEBHOOK_AUTH", "bearer")
    monkeypatch.setenv("MUSE_WEBHOOK_KEY_SHA256", hashlib.sha256(TOKEN.encode()).hexdigest())
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "dry_run")
    auth = dict(sign=False, Authorization="Bearer " + TOKEN)
    assert send(app, event, **auth).get_json() == {"status": "dry_run", "stored": False}
    assert not db.muse_events.find_one()
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "on")
    assert send(app, event, **auth, offset=-600).status_code == 400
    assert send(app, event, **auth, offset=600).status_code == 400
    assert send(app, event, **auth, offset=-600, **{"X-Timestamp": str(int(time.time()))}).status_code == 400
    assert send(app, event, **auth, **{"X-Timestamp": ""}).status_code == 400
    assert send(app, dict(event, event="job.filed"), **auth).status_code == 400
    assert send(app, event, **auth).status_code == 202
    assert send(app, event, **auth).get_json()["status"] == "duplicate"
    assert TOKEN not in str(db.muse_events.find_one())
    assert drain()["created"] == 1
    assert db.job_postings.find_one()["description_text"] == BODY


def test_sender_error_precedence_and_failed_duplicate(app, db, event, monkeypatch):
    monkeypatch.setenv("MUSE_WEBHOOK_AUTH", "bearer")
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "off")
    monkeypatch.setenv("MUSE_WEBHOOK_KEY_SHA256", hashlib.sha256(TOKEN.encode()).hexdigest())
    disabled = app.test_client().post(PATH)
    assert disabled.status_code == 503
    assert disabled.get_json() == {"status": "webhook_disabled"}
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "on")
    assert send(app, event, offset=-600, sign=False).status_code == 403
    auth = dict(sign=False, Authorization="Bearer " + TOKEN)
    bad = send(app, event, **auth, offset=-600, **{"X-Job-Event": "job.closed"})
    assert bad.get_json()["error"] == "unsupported_event"
    bad = send(app, event, **auth, offset=-600, **{"Idempotency-Key": "other"})
    assert bad.get_json()["error"] == "key_mismatch"
    assert send(app, event, **auth).status_code == 202
    assert send(app, event, **auth).get_json() == {"status": "duplicate"}
    db.muse_events.update_one({"_id": event["idempotency_key"]}, {"$set": {"state": "failed"}})
    assert send(app, event, **auth).get_json() == {"status": "duplicate", "state": "failed"}
    event["job"]["title"] = "Changed"
    assert send(app, event, **auth).status_code == 409


def test_auth_methods_are_exclusive_and_fail_closed(app, db, event, monkeypatch):
    monkeypatch.setenv("MUSE_WEBHOOK_KEY_SHA256", hashlib.sha256(TOKEN.encode()).hexdigest())
    auth = "Bearer " + TOKEN
    assert send(app, event, sign=False, Authorization=auth).status_code == 403
    assert send(app, event, Authorization=auth).status_code == 403
    monkeypatch.setenv("MUSE_WEBHOOK_AUTH", "bearer")
    assert send(app, event).status_code == 403
    assert send(app, event, Authorization=auth).status_code == 403
    for header in ("", "Basic " + TOKEN, "Bearer " + "1" * 64, auth + ", " + auth, TOKEN):
        assert send(app, event, sign=False, Authorization=header).status_code == 403
    for digest in ("", "bad", "z" * 64):
        monkeypatch.setenv("MUSE_WEBHOOK_KEY_SHA256", digest)
        assert send(app, event, sign=False, Authorization=auth).status_code == 503
        assert drain()["disabled"]
    monkeypatch.setenv("MUSE_WEBHOOK_AUTH", "unknown")
    assert send(app, event).status_code == 503
    assert not db.muse_events.find_one()


def test_no_fetch_and_exactly_one_card(app, db, event):
    assert send(app, event).status_code == 202
    assert not db.job_postings.find_one()
    assert send(app, event, offset=-4).status_code == 200
    assert db.muse_events.count_documents({}) == 1
    assert drain()["created"] == 1
    doc = db.job_postings.find_one()
    assert doc["status"] == "active" and doc["body_state"] == "full"
    assert doc["source_job_id"] == "acme:JR1001" and doc["origin"] == "muse"
    assert doc["canonical_url"] == URL and doc["description_text"] == BODY
    assert "python" in doc["requirements"]["required_skills"]
    assert "sql" in doc["requirements"]["preferred_skills"]
    assert "job" not in db.muse_events.find_one()
    assert send(app, event).status_code == 200
    event.update(event_id="evt_second", idempotency_key="another-delivery")
    event["job"]["url"] = URL.replace("/External", "/en-US/External") + "?utm_source=a#apply"
    assert send(app, event).status_code == 202
    drain()
    assert db.job_postings.count_documents({}) == 1
    assert db.job_postings.find_one()["job_id"] == doc["job_id"]


@pytest.mark.parametrize("key,value", [
    ("description", None), ("description", "link only"), ("description", "x" * 40001),
    ("posted_at", None), ("posted_at", "2039-02-01"), ("url", URL + "/apply"),
    ("url", "http://127.0.0.1/x"), ("url", URL + "?token=private"),
    ("url", URL.replace("acme.", "other.")), ("source", "linkedin"),
    ("req_id", "unrelated"), ("title", {"$gt": ""}), ("reason", "application details"),
])
def test_invalid_never_queued(app, db, event, key, value):
    event["job"][key] = value
    assert send(app, event).status_code == 400
    assert not db.muse_events.find_one()


def test_signature_replay_and_private_events(app, db, event, monkeypatch):
    assert send(app, event, **{"X-Signature": "sha256=" + "0" * 64}).status_code == 403
    assert send(app, event, offset=-600).status_code == 403
    assert send(app, event, offset=-600, **{"X-Timestamp": str(int(time.time()))}).status_code == 403
    assert send(app, event, offset=650).status_code == 403
    assert send(app, event, **{"Idempotency-Key": "different"}).status_code == 400
    for kind in ("job.queued", "job.rejected", "job.skipped", "job.filed", "job.closed"):
        assert send(app, dict(event, event=kind)).status_code == 400
    monkeypatch.delenv("MUSE_WEBHOOK_SECRET")
    assert send(app, event).status_code == 503
    assert not db.muse_events.find_one()


def test_no_live_writes_by_default(app, db, event, monkeypatch):
    monkeypatch.delenv("MUSE_WEBHOOK_MODE")
    assert send(app, event).status_code == 503
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "dry_run")
    assert send(app, event).get_json()["status"] == "dry_run"
    assert not db.muse_events.find_one() and not db.job_postings.find_one()


def test_conflict_and_recovery(app, db, event, monkeypatch):
    assert send(app, event).status_code == 202
    changed = copy.deepcopy(event)
    changed["job"]["title"] = "Other job"
    assert send(app, changed).status_code == 409
    assert send(app, dict(event, idempotency_key="different-key")).status_code == 409
    with monkeypatch.context() as ctx:
        ctx.setattr(inventory, "upsert_posting", lambda *a, **kw: 1 / 0)
        assert drain()["retry"] == 1
    db.muse_events.update_one({}, {"$set": {"due_at": datetime.now(timezone.utc) - timedelta(minutes=5)}})
    drain()
    assert db.job_postings.count_documents({}) == 1


def test_never_resurrect_confirmed_dead_posting(app, db, event):
    send(app, event)
    drain()
    db.job_postings.update_one({}, {"$set": {"status": "closed", "closed_reason": "link-dead"}})
    assert send(app, dict(event, event_id="evt_repost", idempotency_key="repost-123")).status_code == 202
    drain()
    assert db.job_postings.find_one()["status"] == "closed"


def test_existing_crawler_id_and_description_win(app, db, event):
    raw = worker._listing_row(worker.registry_members("workday")[0], "REQ-77",
                              title="Software Engineer", url=URL, location="Austin, TX",
                              posted_at=datetime.now(timezone.utc) - timedelta(days=1),
                              description=BODY)
    inventory.upsert_posting(dict(raw, body_state="full"))
    event["job"]["description"] = BODY.replace("Python", "Java")
    assert send(app, event).status_code == 202
    assert drain()["already_listed"] == 1
    assert db.job_postings.count_documents({}) == 1
    doc = db.job_postings.find_one()
    assert doc["source_job_id"] == "acme:REQ-77" and doc["description_text"] == BODY


def test_distinct_requisitions_same_title(app, db, event):
    assert send(app, event).status_code == 202
    event.update(event_id="evt_next", idempotency_key="second-req")
    event["job"].update(url=URL.replace("JR1001", "JR2002"), req_id="JR2002")
    assert send(app, event).status_code == 202
    assert drain()["created"] == 2
    assert len(db.job_postings.distinct("job_id")) == 2


def test_account_title_is_public_and_duplicate_delivery_is_idempotent(app, db, event):
    url = URL.replace("Austin/Software-Engineer", "Pune-India/Account-Transitions-Analyst")
    event["job"].update(title="Account Transitions Analyst", location="Pune, India", url=url)
    assert send(app, event).status_code == 202
    assert send(app, event).get_json()["status"] == "duplicate"
    assert drain()["created"] == 1
    assert db.job_postings.find_one()["canonical_url"] == url


@pytest.mark.parametrize("suffix", [
    "account/Account-Transitions-Analyst_JR1001", "Account-Transitions-Analyst_JR1001/apply",
    "Account-Transitions-Analyst_JR1001?token=private", "account_JR1001",
    "Account-Transitions-Analyst%2Flogin_JR1001", "Account-Transitions-Analyst_JR1001?email=private",
])
def test_account_title_does_not_allow_private_workday_links(app, db, event, suffix):
    event["job"]["url"] = URL.rsplit("/", 1)[0] + "/" + suffix
    assert send(app, event).status_code == 400
    assert not db.muse_events.find_one()


def test_parse_recovery_uses_signed_text(app, db, event, monkeypatch):
    assert send(app, event).status_code == 202
    with monkeypatch.context() as ctx:
        ctx.setattr(worker, "_persist_requirements", lambda *a, **kw: False)
        assert drain()["retry"] == 1
    monkeypatch.setattr(inventory, "stored_description", lambda *a: pytest.fail("use inbox JD"))
    db.muse_events.update_one({}, {"$set": {"due_at": datetime.now(timezone.utc) - timedelta(minutes=5)}})
    drain()
    assert db.job_postings.find_one()["requirements"]["required_years"] == 3
    assert db.job_postings.count_documents({}) == 1


def test_already_expired_and_invalid_content(app, db, event):
    event["job"]["posted_at"] = "2022-01-01"
    assert send(app, event).status_code == 400
    assert app.test_client().post(PATH, data="x" * 262145,
                                  content_type="application/json").status_code == 413
    assert app.test_client().post(PATH, data="x", content_type="text/plain").status_code == 415
    assert db.muse_events.count_documents({}) == 0


def test_database_outage_is_retryable(app, db, event, monkeypatch):
    def unavailable(*args, **kwargs):
        raise RuntimeError("offline")
    monkeypatch.setattr(type(db.muse_events), "insert_one", unavailable)
    assert send(app, event).status_code == 503
    assert db.muse_events.count_documents({}) == 0


def test_relative_date_and_compensation(app, db, event):
    observed = datetime.now(timezone.utc).replace(microsecond=0) - timedelta(hours=4)
    event["job"].update(posted_at=None, posted_on="Posted 2 Days Ago", observed_at=observed.isoformat(),
                        comp={"min": 106900, "max": 229400, "currency": "USD", "period": "year"})
    assert send(app, event).status_code == 202
    assert drain()["created"] == 1
    doc = db.job_postings.find_one()
    assert doc["posted_at"].replace(tzinfo=timezone.utc) == observed - timedelta(days=2)
    assert doc["posted_at_confidence"] == inventory.CONFIDENCE_RELATIVE
    assert doc["compensation"]["min"] == 106900
    assert doc["compensation"]["max"] == 229400


@pytest.mark.parametrize("field,value", [
    ("description", "Verify you are human " * 10), ("description", "<html>" + BODY + "</html>"),
    ("comp", {"min": "100", "currency": "USD"}), ("comp", {"currency": "USD", "min": float("nan")}),
    ("posted_at", "2026-01-01not-a-date"), ("req_id", "JR1002"), ("fit_score", 100)])
def test_reject_invalid_values(app, db, event, field, value):
    event["job"][field] = value
    assert send(app, event).status_code == 400
    assert db.muse_events.count_documents({}) == 0


def test_registered_site_named_apply_is_not_application_form(app, db, event, monkeypatch):
    board = dict(worker.registry_members("workday")[0], site="apply")
    monkeypatch.setattr(worker, "registry_members", lambda source: [board] if source == "workday" else [])
    event["job"]["url"] = URL.replace("/External/", "/apply/")
    assert send(app, event).status_code == 202
    assert drain()["created"] == 1
    assert db.job_postings.find_one()["canonical_url"] == event["job"]["url"]
    event["job"]["url"] += "/apply"
    assert send(app, event).status_code == 400


def test_muse_stored_license_and_stale_refresh(app, db, event, monkeypatch):
    from services import fit_score
    job = event["job"]
    job.update(title="Regional Sales Consultant", description=(
        "What you'll do:\nMake sales calls and develop sales strategy.\n"
        "Qualifications:\nRegistered with Series 7 & 63 or 66 licenses"))
    assert send(app, event).status_code == 202
    assert drain()["created"] == 1
    doc = db.job_postings.find_one()
    resume = {"skills": ["Salesforce", "Prospecting"], "experience": [{"title": job["title"]}]}

    def stored_score():
        req = db.job_postings.find_one()["requirements"]
        return fit_score.score(resume, {"title": job["title"], "requirements": req})

    assert stored_score()["eligibility"] == fit_score.INELIGIBLE
    resume["certifications"] = ["Series 7", "Series 66"]
    assert stored_score()["eligibility"] == fit_score.ELIGIBLE
    db.job_postings.update_one({"_id": doc["_id"]}, {"$set": {
        "requirements.extractor_version": inventory.EXTRACTOR_VERSION - 1,
        "requirements.licenses": []}})
    monkeypatch.setattr(inventory, "stored_description", lambda *_: job["description"])
    assert drain()["reread_parsed"] == 1
    updated = db.job_postings.find_one()
    assert updated["requirements"]["licenses"] == doc["requirements"]["licenses"]
    assert updated["last_seen_at"] == doc["last_seen_at"]
    assert "reread_parsed" not in drain()


@pytest.mark.parametrize("title,body,prior,expected", [
    ("Data and Integration Architect", "Build APIs and middleware.", "hardware_engineering",
     "software_engineering"),
    ("Bakery Clerk", "Contact human resources for help.", "hr", "retail"),
    ("Market Grille Cook", "Contact human resources for help.", "hr", "hospitality"),
    ("Cloud Network Engineer", "Manage cloud networks.", "it_support", "devops"),
    ("Principal Engineer, Analog Design Engineering", "Analog circuits.", "software_engineering",
     "hardware_engineering"),
    ("Customer Engineer", "As a Field Service Engineer, maintain semiconductor equipment.",
     "software_engineering", "hardware_engineering"),
    ("Senior .NET Developer", "Develop C# APIs.", "other", "software_engineering"),
    ("Senior Developer 1", "Design Golang microservices for a real-time analysis pipeline.",
     "hardware_engineering", "software_engineering"),
    ("Lead IT Applications Architect", "Design C# and Angular applications at a steel plant.",
     "hardware_engineering", "software_engineering"),
])
def test_muse_upgrade_updates_retrieval_and_scoring_together(app, db, event, title, body, prior, expected):
    from services import fit_score
    event["job"].update(title=title, description=body + "\n" + BODY)
    assert send(app, event).status_code == 202
    drain()
    doc = db.job_postings.find_one()
    db.job_postings.update_one({"_id": doc["_id"]}, {"$set": {
        "role_family": prior, "requirements.extractor_version": inventory.EXTRACTOR_VERSION - 1,
        "tech.role_families": ["technical_leadership"]}})
    assert drain()["reread_parsed"] == 1
    new = db.job_postings.find_one()
    assert new["role_family"] == expected
    assert fit_score.effective_role_family(new["requirements"], title) == expected
    if expected == "hardware_engineering":
        assert "technical_leadership" not in new["tech"]["role_families"]
        assert new["requirements"]["engineering_specialty"]
    elif title.startswith("Senior Developer"):
        assert "software_engineering" in new["tech"]["role_families"]
        assert "software_engineering" in fit_score.job_taxonomy(
            {}, new["requirements"], title)["role_families"]


def test_muse_postings_are_not_sent_to_outbound_probes(app, db, event):
    assert send(app, event).status_code == 202
    drain()
    assert not inventory.find_for_liveness_probe("workday")
    assert not inventory.find_owed_details("workday", ["acme"], now=datetime.now(timezone.utc), limit=10)


def test_documented_sender_example(app, db, event):
    spec = Path(__file__).parents[1] / "docs" / "specs" / "muse-webhook.md"
    sample = json.loads(spec.read_text(encoding="utf-8").split("```json")[1].split("```")[0])
    sample["job"]["posted_at"] = event["job"]["posted_at"]
    assert send(app, sample).status_code == 202
    assert drain()["created"] == 1
    assert db.job_postings.find_one()["description_text"] == sample["job"]["description"]
    assert send(app, sample).get_json()["status"] == "duplicate"


def test_muse_dotted_skills_round_trip_and_legacy_scores(app, db, event):
    from services import fit_score as fit
    skills = ["node.js", "asp.net", "next.js", "express.js"]
    event["job"].update(title="Software Engineer", description=(
        "Minimum qualifications\nRequired experience with Node.js and ASP.NET.\n"
        "Preferred qualifications\nNext.js and Express.js.\n" + BODY))
    assert send(app, event).status_code == 202
    assert drain()["created"] == 1
    stored = db.job_postings.find_one()["requirements"]
    assert set(skills) <= set(stored["required_skills"] + stored["preferred_skills"])
    assert inventory._safe_skills(["Node.js", "node_js", "other_name", {"$gt": 1}]) == [
        "node.js", "other_name"]
    assert inventory._safe_str("some.path") == "some_path"
    legacy = dict(stored, score_version="fit-v2.13", required_skills=["node_js", "asp_net"],
                  preferred_skills=["next_js", "express_js", "other_name"])
    clean = dict(legacy, required_skills=skills[:2], preferred_skills=skills[2:] + ["other_name"])
    resume = {"experience": [{"title": "Software Engineer", "bullets": [
        "Built web apps with Node.js, ASP.NET, Next.js and Express.js."]}]}

    def check(req):
        return fit.score(resume, {"title": "Software Engineer", "requirements": req})

    assert check(legacy) == check(clean)
    assert set(skills) <= set(check(legacy)["matched_skills"])
    assert legacy["required_skills"] == ["node_js", "asp_net"]
    # A row already on today's extractor still needs a one-time storage repair.
    db.job_postings.update_one({}, {"$set": {
        "requirements.required_skills": ["node_js", "asp_net"],
        "requirements.preferred_skills": ["next_js", "express_js"]}})
    counts = drain()
    assert counts.get("reread_reused", 0) + counts.get("reread_parsed", 0) == 1
    fixed = db.job_postings.find_one()["requirements"]
    assert set(skills) <= set(fixed["required_skills"] + fixed["preferred_skills"])
    assert not any(v for k, v in drain().items() if k.startswith("reread"))


def test_muse_prioritizes_software_and_reserves_regular_slots(db, monkeypatch):
    from services import muse_webhook as muse
    monkeypatch.setattr(worker, "REREAD_PER_SHARD", 3)
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        doc["source_job_id"] for doc, _ in rows))
    for i, title in enumerate(["Sales Rep"] * 4 + ["Senior .NET Developer", "Software Engineer",
                                                "Backend Developer", "Software Engineer"]):
        db.job_postings.insert_one({"source_job_id": str(i), "source": "workday",
            "origin": "muse", "title_raw": title, "status": "active", "role_family": "other",
            "body_state": worker.BODY_FULL, "requirements": {
                "extractor_version": inventory.EXTRACTOR_VERSION - (i != 7)}})
    db.job_postings.update_one({"source_job_id": "6"}, {"$set": {
        "seniority": "senior", "requirements.jd.experience.min_years": 3}})
    muse._refresh_stored(db, {}, time.monotonic() + 10)
    assert seen[0] == "6"
    assert len(set(seen)) == len(seen) == 3
    assert set(seen[:2]) <= {"4", "5", "6"}
    assert seen[2] in {"0", "1", "2", "3"}


def test_prioritize_refresh_of_stale_technical_and_store_roles(db, monkeypatch):
    from services import muse_webhook as muse
    monkeypatch.setattr(worker, "REREAD_PER_SHARD", 4)
    seen = []
    monkeypatch.setattr(worker, "_reread_stored", lambda src, rows, **kw: seen.extend(
        doc["source_job_id"] for doc, _ in rows))
    for i, title in enumerate(["Sales Rep"] * 5 + ["Data and Integration Architect",
                                                  "Cloud Network Engineer", "Bakery Clerk"]):
        db.job_postings.insert_one({"source_job_id": str(i), "source": "workday",
            "origin": "muse", "title_raw": title, "status": "active", "role_family": "other",
            "body_state": worker.BODY_FULL, "requirements": {
                "extractor_version": inventory.EXTRACTOR_VERSION - 1}})
    muse._refresh_stored(db, {}, time.monotonic() + 10)
    assert set(seen[:3]) == {"5", "6", "7"}
    assert len(seen) == 4


def test_muse_progress_is_separate_fresh_and_idempotent(app, db, monkeypatch):
    from services import muse_webhook as muse
    monkeypatch.setenv("MUSE_WEBHOOK_AUTH", "bearer")
    monkeypatch.setenv("MUSE_WEBHOOK_KEY_SHA256", hashlib.sha256(TOKEN.encode()).hexdigest())
    auth = dict(sign=False, Authorization="Bearer " + TOKEN)
    now = datetime.now(timezone.utc)
    counts = dict(registered=1958, completed=400, partial=300, failed=80, restricted=2,
                  unvisited=1176, measured_at=now.isoformat())
    ev = dict(event="workday.coverage", event_id="cov_10", idempotency_key="cov:10", coverage=counts)
    assert muse.coverage_status()["available"] is False
    assert send(app, ev, sign=False).status_code == 403
    for invalid in [dict(failed=-1), dict(extra=0), dict(completed=True), dict(partial=301),
                    dict(measured_at=(now + timedelta(hours=2)).isoformat())]:
        assert send(app, dict(ev, coverage=dict(counts, **invalid)), **auth).status_code == 400
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "dry_run")
    assert send(app, ev, **auth).get_json()["stored"] is False
    assert not db.muse_coverage.find_one()
    monkeypatch.setenv("MUSE_WEBHOOK_MODE", "on")
    assert send(app, ev, **auth).get_json()["status"] == "recorded"
    assert send(app, ev, **auth).get_json()["status"] == "duplicate"
    assert send(app, dict(ev, coverage=dict(counts, failed=81, completed=399)), **auth).status_code == 409
    older = dict(counts, completed=399, failed=81, measured_at=(now - timedelta(minutes=15)).isoformat())
    assert send(app, dict(ev, event_id="cov_9", idempotency_key="cov:9", coverage=older), **auth).status_code == 200
    assert not db.muse_events.find_one() and not db.job_postings.find_one()
    result = muse.coverage_status()
    assert result["visited"] == 782 and result["completed"] == 400 and not result["stale"]
    assert muse.coverage_status(now=now + timedelta(hours=1))["stale"]
