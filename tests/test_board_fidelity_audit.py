"""Compare a personalized inventory replay with the saved board, offline."""
from datetime import datetime, timezone

import pytest

from scripts import board_fidelity_audit as audit
from services import board_snapshot, job_ingest_worker


@pytest.fixture
def account(mock_db, monkeypatch):
    email = "audit@example.test"
    params = board_snapshot.params_of({"titles": ["Data Engineer"], "tz_offset_minutes": 0})
    mock_db.board_requests.insert_one({"_id": email, "params": params})
    monkeypatch.setattr(audit.job_title_seed, "search_titles_view", lambda *_: {
        "resume_titles": ["Data Intern"], "match_titles": ["Data Engineer", "Analytics Engineer"]})
    monkeypatch.setattr(audit.feed, "_build_profile", lambda *_: {"_profiles": [
        {"profile": {"families": {"data_engineering"}, "declared_target_roles": ["ETL Developer"]}}]})
    monkeypatch.setattr(audit.experience_view, "for_user", lambda _: {"levels": ["mid"]})
    monkeypatch.setattr(job_ingest_worker, "registry_members", lambda src: [
        {"display_name": "Acme Inc."}, {"display_name": "Catalog Only"}] if src == "workday" else [])
    ids = ["live", "duplicate", "different", "review", "overseas"]
    for jid in ids:
        mock_db.job_postings.insert_one({
            "job_id": jid, "source_job_id": "wd:" + jid, "tenant": "acme", "source": "workday",
            "title_raw": "ETL Developer", "employer_name": "Acme", "role_family": "data_engineering",
            "status": "active", "cost_class": "free", "seniority": "mid",
            "locations": [{"raw": "London, UK", "country_code": "GB"} if jid == "overseas"
                          else {"raw": "Austin, TX", "country_code": "US"}],
            "posted_at": datetime.now(timezone.utc), "posted_at_confidence": "exact"})
    try:
        yield email, params
    finally:
        mock_db.job_postings.delete_many({"job_id": {"$in": ids}})
        mock_db.board_requests.delete_one({"_id": email})
        mock_db.board_snapshots.delete_many({"user_email": email})


def test_single_account_audit_distinguishes_replay_snapshot_variants_and_review(account, monkeypatch):
    email, params = account
    board_snapshot.save(email, "workday", board_snapshot.signature(params),
                        {"jobs": [{"job_id": "different"}]}, built_by="scan")

    def replay(tab, payload):
        assert payload["board"] == "for_you" and payload["user_email"] == email
        assert payload["tz_offset_minutes"] == 0 and payload["titles"] == ["Data Engineer"]
        if tab != "workday":
            return None
        base = {"company": "Acme", "title": "ETL Developer", "seniority": "mid", "days_ago": 0}
        return {"jobs": [
            dict(base, job_id="live", source_variants=[{"job_id": "duplicate"}]),
            dict(base, job_id="review", related_opportunity=True),
            dict(base, job_id="overseas", geo_us=False),
        ]}

    monkeypatch.setattr(audit.feed, "build_feed", replay)
    report = audit.audit_user(email, employers=["Acme", "Catalog Only", "Absent"])
    assert report["unsearched_seed_phrases"] == ["analytics engineer"]
    assert report["shown"]["today"] == 1
    assert report["by_title"]["etl developer"] == {
        "eligible": 4, "replay": 3, "default_view": 2, "snapshot": 1}
    assert report["by_employer"]["acme"] == report["by_title"]["etl developer"]
    assert report["registry_sources"] == {
        "acme": ["workday"], "catalog-only": ["workday"], "absent": []}
    assert not report["by_employer"]["catalog-only"]
    assert report["truth"]["title_listed"] == 3
    assert report["truth"]["excluded"] == {"not_us": 1}
    assert report["missing"] == {"unexplained": 1}


def test_missing_account_is_not_reported_as_a_successful_audit(monkeypatch):
    monkeypatch.setattr(audit, "ONLY", "no-such-user@example.test")
    with pytest.raises(SystemExit, match="No matching user"):
        audit.main()


def test_read_only_guard_blocks_mutations_and_restores_driver():
    from types import SimpleNamespace

    from pymongo.collection import Collection

    original = Collection.update_one
    with audit._prevent_writes(), pytest.raises(RuntimeError, match="read-only audit"):
        Collection.update_one(SimpleNamespace(name="test"), {}, {})
    assert Collection.update_one is original


def test_long_search_recovers_a_misfiled_opening_from_a_parsed_resume(monkeypatch):
    """Exercise the real title seed, scorer and both inventory tabs together."""
    import mongomock

    db = mongomock.MongoClient().db
    monkeypatch.setattr(audit.DBConnect, "get_db", lambda self: db)
    now = datetime.now(timezone.utc)
    email = "clinical-replay@example.test"
    role = "Emergency Department Registered Nurse"
    skills = ["patient care", "medication administration", "electronic health records",
              "patient assessment", "triage", "critical care"]
    description = ("Provide direct patient care in the emergency department. "
                   "Requirements: 2 years of nursing experience. "
                   "Required skills: " + ", ".join(skills) + ".")
    db.users.insert_one({"email": email, "active_resume_id": "clinical"})
    db.resume_assets.insert_one({
        "user_email": email, "resume_id": "clinical", "parse_status": "parsed",
        "experience_years": 3, "parsed_at": now, "structured": {
            "skills": {"clinical": skills}, "experience": [
                {"title": role, "dates": "Jan 2022 - Jan 2025", "bullets": [description]}],
            "education": [{"degree": "BS Nursing"}]}})
    db.user_preferences.insert_one({"user_email": email, "target_roles": [role],
                                    "experience_level": "Mid-level"})
    titles = [f"{area} {specialty} Nurse"
              for area in ("Adult", "Pediatric", "Community", "Outpatient")
              for specialty in ("Critical Care", "Primary Care", "Intensive Care", "Behavioral Health",
                                "Home Health", "Mental Health", "Acute Care", "Wound Care",
                                "Palliative Care", "Urgent Care")]
    params = board_snapshot.params_of({"titles": titles, "tz_offset_minutes": 0})
    db.board_requests.insert_one({"_id": email, "params": params})
    req = audit.fit_score.extract_requirements(description, role)
    for source in ("workday", "career-pages"):
        # Enough ordinary rows for the inventory path. Only a title search
        # can recover the extra opening under its stale stored occupation.
        for n in range(26):
            target = n == 25
            key = f"{source}-{n}"
            db.job_postings.insert_one({
                "job_id": key, "source_job_id": key, "source": source, "tenant": key,
                "canonical_url": f"https://example.test/jobs/{key}", "employer_name": key,
                "role_family": "operations" if target else "nursing",
                "title_raw": role if target else "Acute Care Nurse",
                "status": "active", "cost_class": "free", "seniority": "mid",
                "posted_at": now, "posted_at_confidence": "exact",
                "description_chars": len(description), "requirements": req,
                "locations": [{"raw": "Austin, TX", "country_code": "US"}]})
    report = audit.audit_user(email)
    assert report["resume_titles"] == [role]
    assert report["titles"][0] == role and role not in report["request_titles"]
    assert report["by_title"][role.lower()] == {"eligible": 2, "replay": 2, "default_view": 2}
    assert report["truth"]["title_coverage"] == "100%"
