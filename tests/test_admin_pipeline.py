"""Admin tracker metrics, with the real auth gate and an isolated mongomock database."""
from datetime import datetime

import mongomock
import pytest
from _vg_support import load_service_app
from flask_jwt_extended import create_access_token
from utils.db_connect import DBConnect


@pytest.fixture()
def db(monkeypatch):
    db = mongomock.MongoClient().aspirely_db
    monkeypatch.setattr(DBConnect, "get_db", lambda self: db)
    db.users.insert_many([
        {"email": "admin@example.test", "is_admin": True},
        {"email": "a@example.test", "daily_tailor_limit": 9},
        {"email": "b@example.test"},
    ])
    return db


@pytest.fixture()
def get(db):
    app = load_service_app("auth")
    client = app.test_client()

    def read(path, actor="admin@example.test"):
        with app.app_context():
            token = create_access_token(identity=actor)
        return client.get("/api/admin/" + path, headers={"Authorization": f"Bearer {token}"})

    return read


@pytest.mark.parametrize("path", ["stats", "users", "user/a@example.test"])
def test_admin_only(get, path):
    assert get(path, "b@example.test").status_code == 403


def test_pipeline_is_per_person_not_per_resume_or_saved_job(get, db):
    for i, status in enumerate([
        "applied", "rejected", "interview", "applied", "offer", "withdrawn", "ghosted",
        "draft", "saved", "skipped", "applied",
    ]):
        db.tailoring_records.insert_one({
            "user_email": "a@example.test", "record_id": str(i), "deleted": i == 10,
            "source_job_id": "same" if i < 2 else None,
            "application": {
                "status": status, "updated_at": datetime(2026, 1, i + 1),
                "stage_dates": {"interviewing": datetime(2025, 12, 30)} if i == 1 else {},
                "notes": "sensitive-notes",
            },
        })
    db.tailoring_records.insert_one({
        "user_email": "b@example.test", "source_job_id": "same", "application": {"status": "applied"},
        "source": "pipeline_stub",
    })
    db.resume_assets.insert_one({
        "user_email": "b@example.test", "owner_type": "user", "parse_status": "parsed",
    })
    db.applications.insert_one({"user_email": "a@example.test", "status": "submitted"})
    users = get("users")
    assert "sensitive-notes" not in users.get_data(as_text=True)
    by_email = {r["email"]: r for r in users.get_json()["users"]}
    a = by_email["a@example.test"]
    assert a["daily_tailor_limit_effective"] == 9
    assert a["pipeline"] == {
        "total": 6, "in_progress": 2, "reached_interview": 3, "reached_offer": 1,
        "by_status": {"applied": 1, "interviewing": 1, "rejected": 1, "offer": 1, "withdrawn": 1, "ghosted": 1},
        "last_updated_at": "2026-01-07T00:00:00Z",
    }
    assert by_email["b@example.test"]["pipeline"]["total"] == 1
    assert by_email["b@example.test"]["tailoring_sessions"] == 0
    assert by_email["b@example.test"]["has_parsed_resume"] is True
    assert by_email["admin@example.test"]["pipeline"]["total"] == 0
    stats = get("stats").get_json()
    assert stats["total_applications"] == stats["pipeline"]["total"] == 7
    assert stats["applications_by_status"] == {**a["pipeline"]["by_status"], "applied": 2}
    assert stats["pipeline"]["in_progress"] == 3
    assert get("user/a@example.test").get_json()["pipeline"] == a["pipeline"]


def test_detail_counts_past_the_100_record_preview_limit(get, db):
    db.tailoring_records.insert_many([
        {"user_email": "a@example.test", "application": {"status": "rejected"}}
        for _ in range(105)
    ])
    detail = get("user/a@example.test").get_json()
    assert len(detail["tailoring_records"]) == 100
    assert detail["pipeline"]["by_status"] == {"rejected": 105}
    assert detail["user"]["tailoring_sessions"] == 105


def test_user_search_is_literal_before_limit(get, db):
    db.users.insert_one({"email": "other@example.test", "name": "A. Person"})
    assert [u["email"] for u in get("users?q=A.%20Person").get_json()["users"]] == ["other@example.test"]
    assert get("users?q=.*").get_json()["users"] == []


def test_missing_pipeline_is_not_zero(get, monkeypatch):
    from services import admin_metrics_service as ops
    def unavailable(*args, **kwargs):
        raise RuntimeError("simulated read error")
    monkeypatch.setattr(ops, "tracker_pipelines", unavailable)
    assert get("stats").get_json()["pipeline"] is None
    assert all(user["pipeline"] is None for user in get("users").get_json()["users"])
    assert get("user/a@example.test").get_json()["pipeline"] is None


def test_distinct_applications_and_unidentified_postings_do_not_merge(get, db):
    for i, (posting, app_id) in enumerate([
        ("job", "first"), ("job", "second"), ("", None), ("", None),
    ]):
        db.tailoring_records.insert_one({
            "user_email": "a@example.test", "record_id": str(i), "source_job_id": posting,
            "application": {"status": "applied", "application_id": app_id},
        })
    assert get("stats").get_json()["pipeline"]["total"] == 4


def test_detail_only_returns_fields_used_by_tracker_preview(get, db):
    db.tailoring_records.insert_one({
        "user_email": "a@example.test", "record_id": "1",
        "jd_analysis": {"company": "Acme", "job_title": "Engineer"},
        "application": {"status": "rejected", "notes": "private", "interview_dates": [datetime(2026, 1, 3)]},
        "versions": [{"tailored_resume": "private"}], "jd_text": "private",
    })
    detail = get("user/a@example.test").get_json()
    row = detail["tailoring_records"][0]
    assert row["jd_analysis"]["company"] == "Acme"
    assert row["application"]["status"] == "rejected"
    assert "private" not in str(row)
    assert detail["pipeline"]["reached_interview"] == 1
