"""The tester export runs offline here. Only the private output may contain addresses."""
import pytest

from _vg_support import current_db


@pytest.fixture
def db(monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_CONSENT_MODE", "testing")
    db = current_db()
    for name in ("gmail_access", "gmail_connections", "users"):
        db[name].delete_many({})
    return db


def test_default_project_never_plans_test_users(db, monkeypatch, capsys):
    from scripts import gmail_test_users as planner
    monkeypatch.delenv("GOOGLE_OAUTH_CONSENT_MODE", raising=False)
    assert planner.main([]) != 0
    assert "production" in capsys.readouterr().err


def registered(email, **updates):
    return {"email": email, "email_verified": True, "status": "active", **updates}


def test_preview_no_addresses_or_writes(db, capsys):
    from scripts import gmail_test_users as planner

    db.users.insert_many([
        registered("signup@gmail.com"), registered("old@gmail.com", email_verified=False),
        registered("erased@gmail.com", is_deleted=True), registered("disabled@gmail.com", status="disabled"),
        registered("custom@example.test"), registered("user@gmail.com", email_verified=False,
            oauth_identities={"google": {"email": "other@gmail.com", "email_verified": True}}),
    ])
    before = list(db.users.find())
    assert planner.main([]) == 0
    output = capsys.readouterr()
    assert "@" not in output.out + output.err
    assert "eligible=1" in output.out
    assert "custom_domains_held=1" in output.out
    assert list(db.users.find()) == before
    assert not db.gmail_access.count_documents({})


def test_export_deduplicates_and_respects_consumed_quota(db, tmp_path, capsys):
    from scripts import gmail_test_users as planner

    db.users.insert_many([
        registered("a.lready+job@gmail.com"), registered("Connected@gmail.com"),
        registered("known@gmail.com"), registered("z@gmail.com"), registered("b@gmail.com"),
        registered("verified@example.test", email_verified=False,
                   oauth_identities={"google": {"email": "verified@example.test", "email_verified": True}}),
        registered("other@gmail.com"),
    ])
    db.gmail_access.insert_many([
        {"state": "approved", "google_email": "known@gmail.com"},
        {"state": "requested", "google_email": "z@gmail.com", "user_email": "z@gmail.com"},
        {"state": "requested", "google_email": "different@gmail.com", "user_email": "other@gmail.com"},
    ])
    db.gmail_connections.insert_one({"gmail_address": "connected@gmail.com"})
    snapshot = tmp_path / "current.txt"
    snapshot.write_text("ALREADY@gmail.com, Already@gmail.com\n")
    output = tmp_path / "new.txt"
    args = ["--existing", str(snapshot), "--used", "99", "--output", str(output)]
    assert planner.main(args) == 0
    assert output.read_text().strip() == "z@gmail.com"
    assert planner.main(args) != 0, "never overwrite the owner's file"
    second = tmp_path / "next.txt"
    snapshot.write_text("ALREADY@gmail.com\nz@gmail.com\n")
    assert planner.main(["--existing", str(snapshot), "--used", "2", "--output", str(second)]) == 0
    assert set(second.read_text().strip().split(",")) == {"verified@example.test", "b@gmail.com"}
    assert db.gmail_access.count_documents({"state": "requested"}) == 2
    logs = capsys.readouterr()
    assert "@" not in logs.out + logs.err


def test_export_requires_snapshot_and_used_and_respects_smaller_limit(db, tmp_path, monkeypatch):
    from scripts import gmail_test_users as planner

    db.users.insert_one(registered("new@example.test"))
    output = tmp_path / "new.txt"
    args = ["--output", str(output), "--include-custom-domains"]
    with pytest.raises(SystemExit):
        planner.main(args)
    current = tmp_path / "existing.txt"
    current.write_text("malformed")
    args += ["--existing", str(current), "--used", "1"]
    assert planner.main(args) != 0
    assert not output.exists()
    current.write_text("existing@example.test")
    monkeypatch.setenv("GMAIL_TEST_USER_LIMIT", "1")
    assert planner.main(args) == 0
    assert not output.exists()
    monkeypatch.setenv("GMAIL_TEST_USER_LIMIT", "2")
    assert planner.main(args) == 0
    assert output.read_text().strip() == "new@example.test"
