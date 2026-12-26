"""A reload should join an equivalent live board scan even across API workers."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier

import pytest

from _vg_support import current_db, load_service_app
from services import board_snapshot, fit_score, resume_service

EMAIL = "scan@example.com"
BODY = {"board": "for_you", "titles": ["Developer", "Backend Engineer"]}


@pytest.fixture(autouse=True)
def clean():
    db = current_db()
    collections = ("board_requests", "resume_jobs", "resume_assets", "users", "user_preferences", "visa_profiles")
    for name in collections:
        db[name].delete_many({})
    yield
    for name in collections:
        db[name].delete_many({})


@pytest.fixture
def dispatched(monkeypatch):
    calls = []
    monkeypatch.setattr(resume_service.ResumeService, "invoke_async",
                        staticmethod(lambda *args: calls.append(args)))
    return calls


@pytest.mark.parametrize("path", ["workday", "career-pages", "mnc"])
def test_reload_joins_active_scan_and_forced_refresh_bypasses_it(path, dispatched):
    from flask_jwt_extended import create_access_token
    app = load_service_app("jobs")
    with app.app_context():
        token = create_access_token(identity=EMAIL)
    client = app.test_client()

    def post(**overrides):
        response = client.post("/api/jobs/" + path + "/search",
                               json=dict(BODY, **overrides),
                               headers={"Authorization": f"Bearer {token}"})
        assert response.status_code == 202
        return response.get_json()["job_id"]

    first = post()
    assert post() == first
    assert post(force_refresh=True) != first
    assert post(board="other") != post(board="other")
    assert len(dispatched) == 4


def _start(email=EMAIL, source="workday_jobs", **overrides):
    from services import board_scan
    payload = dict(BODY, user_email=email, **overrides)
    board_snapshot.record_request(payload)
    return board_scan.submit(source, payload)


def test_simultaneous_submissions_dispatch_exactly_one_and_do_not_leave_orphans(monkeypatch, dispatched):
    # Force each caller to see an empty slot before either can win.
    gate = Barrier(2)
    original = resume_service.ResumeService.create_job

    def create(*args, **kwargs):
        job = original(*args, **kwargs)
        gate.wait(timeout=5)
        return job

    monkeypatch.setattr(resume_service.ResumeService, "create_job", create)
    with ThreadPoolExecutor(max_workers=2) as pool:
        ids = list(pool.map(lambda _: _start(), range(2)))
    assert ids[0] == ids[1]
    assert len(dispatched) == current_db().resume_jobs.count_documents({}) == 1
    assert dispatched[0][0] == ids[0]


def test_changed_inputs_never_join_existing_scan(monkeypatch, dispatched):
    db = current_db()
    seen = [_start(), _start(email="another@example.com"), _start(source="mnc_jobs")]
    db.users.insert_one({"email": EMAIL, "active_resume_id": "r1"})
    seen.append(_start())
    db.resume_assets.insert_one({"user_email": EMAIL, "resume_id": "r1", "parse_status": "parsed"})
    seen.append(_start())
    db.resume_assets.update_one({"resume_id": "r1"}, {"$set": {"parsed_at": datetime.now(timezone.utc)}})
    seen.append(_start())
    db.user_preferences.insert_one({"user_email": EMAIL, "target_roles": ["Engineer"]})
    seen.append(_start())
    db.visa_profiles.insert_one({"user_email": EMAIL, "work_authorization": "us_citizen"})
    seen.append(_start())
    monkeypatch.setattr(fit_score, "FIT_SCORE_VERSION", "next")
    seen.append(_start())
    seen.append(_start(titles=list(reversed(BODY["titles"]))))
    assert len(set(seen)) == len(seen) == len(dispatched)


@pytest.mark.parametrize("change", [
    {"status": "completed"}, {"status": "failed"}, {"user_email": "another@example.com"},
    {"job_type": "mnc_jobs"}, {"created_at": datetime.now(timezone.utc) - timedelta(minutes=16)},
])
def test_unusable_job_cannot_be_reused(change, dispatched):
    first = _start()
    current_db().resume_jobs.update_one({"job_id": first}, {"$set": change})
    assert _start() != first
    assert len(dispatched) == 2


def test_dispatch_error_does_not_poison_later_attempts(monkeypatch, dispatched):
    def fail(*args):
        raise RuntimeError("dispatch failed")

    with monkeypatch.context() as scoped:
        scoped.setattr(resume_service.ResumeService, "invoke_async", staticmethod(fail))
        with pytest.raises(RuntimeError, match="dispatch failed"):
            _start()
    assert current_db().resume_jobs.find_one()["status"] == "failed"
    assert _start() == dispatched[0][0]


def test_join_failure_uses_original_dispatch_path(monkeypatch, dispatched):
    from services import board_scan

    def fail(*args):
        raise RuntimeError("preferences unavailable")

    first = _start()
    monkeypatch.setattr(board_scan, "_fingerprint", fail)
    assert _start() != first
    assert len(dispatched) == 2


def test_job_creation_error_is_not_retried(monkeypatch, dispatched):
    attempts = []

    def fail(*args, **kwargs):
        attempts.append(args)
        raise RuntimeError("uncertain insert")

    monkeypatch.setattr(resume_service.ResumeService, "create_job", fail)
    with pytest.raises(RuntimeError, match="uncertain insert"):
        _start()
    assert len(attempts) == 1
    assert not dispatched
