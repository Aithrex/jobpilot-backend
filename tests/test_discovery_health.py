from datetime import UTC, datetime, timedelta

import mongomock

from services import fit_score, job_ingest_worker as worker


def test_medical_abbreviations_preserve_explicit_authorization():
    assert not fit_score.resume_needs_sponsorship("CPT and ICD-10 coding")
    assert not fit_score.resume_needs_sponsorship("HCPCS, CPT, modifiers")
    assert fit_score.resume_needs_sponsorship("CPT and ICD-10 coding. I need sponsorship")
    assert fit_score.resume_needs_sponsorship("Student visa, F-1 CPT. ICD-10 coding")
    assert fit_score.resume_needs_sponsorship("F1 CPT")
    assert fit_score.classify_role("Coder - Outpatient") == "medical_coding"
    assert fit_score.classify_role("Cardio Certified Coder II") == "medical_coding"


def test_employer_additions_have_one_supported_route():
    members = worker._load_career_members()
    for vendor, slug in [("greenhouse", "luminishealth"), ("ashby", "hadrian-automation"),
                         ("greenhouse", "machindustries"), ("lever", "rocketship"),
                         ("ashby", "fathom")]:
        assert sum(worker._identity_of(m) == (vendor, slug, "") for m in members) == 1


def test_reach_tracks_openings_and_missing_evidence():
    from services import discovery_health as health

    row = dict(job_id="1", company="A", days_ago=2, apply_link="https://example.test/1",
               title="Medical Coder", seniority="mid", match_score=79, fit={"eligibility": "eligible"})
    rows = [row, row, dict(row, job_id="2", apply_link="https://example.test/2"),
            dict(row, job_id="3", days_ago=7), dict(row, job_id="4", related_opportunity=True),
            dict(row, job_id="5", geo_us=False), dict(row, job_id="6", seniority="staff"),
            dict(row, job_id="7", fit={"eligibility": "ineligible"}),
            dict(row, job_id="8", sponsorship="refused"), dict(row, job_id="9", apply_link="")]
    info = health.reach(rows, ["mid"], ["Medical Coder", "DRG Validator"])
    assert info["jobs_7d"] == 2 and info["employers_7d"] == 1
    assert info["unmatched_phrases"] == 1 and info["duplicate_ids"] == 1
    assert info["missing_links"] == 1 and info["priority"] == "thin"
    assert info["outside_us"] == info["level_filtered"] == info["sponsor_refusal"] == 1
    assert info["unsupported"] == 1
    assert info["review"] == "eligibility_or_preferences"
    weak = health.reach([dict(row, match_score=52)], [], [])
    assert weak["review"] == "match_evidence" and weak["low_score"] == 1
    assert health.reach([dict(row, days_ago=8)], [], [])["review"] == "fresh_supply"
    assert health.reach([], [], [])["review"] == "retrieval_or_supply"
    assert health.reach([], [], [])["priority"] == "zero"
    assert health.reach([dict(row, days_ago=None, first_seen_days_ago=1)], [], [])["undated"] == 1


def test_catalog_review_matches_normalized_tenant_without_rewriting_the_source(monkeypatch):
    from services import career_pages_catalog, discovery_health as health
    board = {"ats": "smartrecruiters", "slug": "MixedCase"}
    monkeypatch.setattr(career_pages_catalog, "CAREER_PAGES_CATALOG", [board])
    result = []
    monkeypatch.setattr(health, "check_sources", lambda db, now, boards: result.extend(boards) or {})
    health.review_catalog(mongomock.MongoClient().db, datetime.now(UTC))
    assert set(result) == {("smartrecruiters", "mixedcase")}
    assert board["slug"] == "MixedCase"


def test_source_review_distinguishes_unknown_stale_failing_and_empty():
    from services import discovery_health as health

    now = datetime.now(UTC)
    db = mongomock.MongoClient().db
    for tenant, state in [("empty", "empty"), ("active", "validated"), ("broken", "blocked"),
                          ("old", "validated"), ("review", "content_validated")]:
        db.career_sources.insert_one(dict(tenant=tenant, ats_vendor="greenhouse", state=state,
                                          last_checked_at=now - timedelta(days=40 if tenant == "old" else 1)))
    assert health.check_sources(db, now, [("greenhouse", k) for k in
           ("empty", "active", "broken", "old", "review", "missing")]) == {
        "greenhouse:empty": "empty", "greenhouse:active": "validated", "greenhouse:broken": "blocked",
        "greenhouse:old": "recheck", "greenhouse:review": "review", "greenhouse:missing": "unverified"}
