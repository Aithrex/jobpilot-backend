"""For You must retain eligible postings through retrieval, scoring and display."""
from datetime import datetime, timedelta, timezone

import pytest

from services import experience_view, fit_score as fit, inventory_feed as feed
from services import job_inventory_service as inv, resume_access

EMAIL = "recall@example.test"


def test_every_parsed_resume_can_win_and_switching_the_pin_updates_ties(monkeypatch):
    assets = [{"resume_id": str(i), "structured": {"i": i}} for i in range(10)]
    monkeypatch.setattr(resume_access, "list_parsed_assets", lambda email: assets)
    monkeypatch.setattr(resume_access, "get_active_resume_id", lambda email: "2")
    monkeypatch.setattr(fit, "load_target_roles", lambda email: [])
    monkeypatch.setattr(fit, "build_resume_profile", lambda cv, targets: fit._profile_from_skills(
        ["Python", "Django"] if cv["i"] == 9 else ["Excel"], ["Software Engineer"], 3))
    monkeypatch.setattr(fit, "_PROFILES_CACHE", fit.OrderedDict())
    profiles = fit.load_profiles_for_user(EMAIL)
    assert len(profiles) == 10 and profiles[0]["resume_id"] == "2"
    job = dict(title="Software Engineer", jd_text="Requirements: Python, Django.")
    assert fit.score_one_best(profiles, **job)["matched_resume"]["resume_id"] == "9"
    monkeypatch.setattr(resume_access, "get_active_resume_id", lambda email: "8")
    assert fit.load_profiles_for_user(EMAIL)[0]["resume_id"] == "8"


def test_all_resumes_share_one_job_analysis_and_keep_the_individual_verdict(monkeypatch):
    profiles = [{"resume_id": skill, "profile": fit._profile_from_skills([skill], [], 3)}
                for skill in ("Excel", "Python")]
    job = dict(title="Software Engineer", jd_text="Requirements: Python.", location="Austin, TX")
    expected = max((fit.score_one(profile=p["profile"], **job) for p in profiles),
                   key=lambda v: v["match_score"])
    calls = []
    classify = fit.job_taxonomy

    def record(*args):
        calls.append(1)
        return classify(*args)

    monkeypatch.setattr(fit, "job_taxonomy", record)
    got = fit.score_one_best(profiles, **job)
    assert {k: got[k] for k in expected} == expected
    assert len(calls) == 1


@pytest.fixture()
def board(monkeypatch):
    posts = inv._db().job_postings
    posts.delete_many({})
    monkeypatch.setattr(feed, "CANDIDATE_LIMIT", 2)
    monkeypatch.setattr(feed, "MIN_ROWS", 1)
    monkeypatch.setattr(experience_view, "for_user", lambda email: {"levels": ["mid"]})
    monkeypatch.setattr(feed, "_build_profile", lambda *args: {"_profiles": [
        {"profile": {"families": {"software_engineering"}}}]})

    def score(rows, *args, **kwargs):
        for row in rows:
            row["match_score"] = 72
            tier = "unrelated" if row["tenant"] == "unrelated" else "exact_specialty"
            row["fit"] = {"eligibility": "eligible", "role_alignment": {"tier": tier}}

    monkeypatch.setattr(feed, "_score_rows", score)
    now = datetime.now(timezone.utc)

    def add(key, title, family="software_engineering", level="mid", age=1, **extra):
        posts.insert_one(dict(
            job_id=key, tenant=key, source="workday", source_job_id="wd:" + key,
            employer_name=key, title_raw=title, status="active", cost_class="free",
            canonical_url="https://example.test/" + key, seniority=level, role_family=family,
            locations=[{"raw": "Austin, TX", "country_code": "US"}],
            description_chars=500, requirements={"required_skills": ["Python"]},
            posted_at=now - timedelta(days=age) if age is not None else None,
            first_seen_at=now, posted_at_confidence="exact" if age is not None else "unknown",
            **extra))

    yield add
    posts.delete_many({})


def _ids():
    result = feed.build_feed("workday", dict(user_email=EMAIL, board="for_you",
                                           titles=["Software Engineer", "React Developer"]))
    return {j["job_id"] for j in result["jobs"]}


def test_mid_level_recall_includes_tied_dates_unknown_levels_and_undated(board):
    for i in range(4):
        board("new" + str(i), "Software Engineer", level="senior")
    board("tied", "Backend API Platform")
    board("older", "Infrastructure Developer", age=5, level="unknown")
    board("undated", "Applications Developer", age=None)
    board("expired", "Backend API Platform", age=40)
    ids = _ids()
    assert {"tied", "older", "undated"} <= ids
    assert "expired" not in ids


def test_title_and_resume_can_correct_stale_family_even_on_a_small_board(board):
    board("base", "Software Engineer")
    board("target", "React Developer (Digital Marketing)", "other")
    board("unrelated", "React Developer (Digital Marketing)", "marketing")
    board("other", "Tax Manager", "accounting")
    assert _ids() == {"base", "target"}


def test_distinct_matching_requisitions_survive_location_rollup(board):
    board("one", "Software Engineer")
    board("two", "Software Engineer")
    inv._db().job_postings.update_many({}, {"$set": {"employer_name": "Example"}})
    assert _ids() == {"one", "two"}


def test_eligible_matches_outrank_hidden_levels_at_output_cap(monkeypatch):
    monkeypatch.setattr(experience_view, "for_user", lambda email: {"levels": ["mid"]})
    monkeypatch.setattr(feed, "GLOBAL_KEEP", 2)
    monkeypatch.setattr(feed, "OWN_LEVEL_KEEP", 1)
    rows = [{"job_id": "senior", "seniority": "senior", "match_score": 90},
            {"job_id": "other", "seniority": "senior", "match_score": 89}]
    for level in ["unknown", "mid"]:
        rows.append({"job_id": level, "seniority": level, "match_score": 70,
                     "fit": {"eligibility": "eligible", "role_alignment": {"tier": "same_family"}}})
    assert {j["job_id"] for j in feed._cap_keeping_own_level(rows, EMAIL)} == {"unknown", "mid"}


def test_unknown_taxonomy_does_not_hide_an_in_family_posting(board, monkeypatch):
    board("one", "Applications Programmer")
    board("two", "Applications Programmer")
    inv._db().job_postings.update_many({}, {"$set": {"employer_name": "Example"}})
    original = feed._score_rows

    def unknown(rows, *args, **kwargs):
        original(rows, *args, **kwargs)
        for row in rows:
            row["fit"]["role_alignment"]["tier"] = "unknown"

    monkeypatch.setattr(feed, "_score_rows", unknown)
    assert _ids() == {"one", "two"}


def test_saturated_own_level_still_fetches_preferred_titles(board, monkeypatch):
    monkeypatch.setattr(feed, "OWN_LEVEL_SLICE", 1)
    monkeypatch.setattr(feed, "TITLE_SLICE", 1)
    for i in range(6):
        board("backend" + str(i), "Backend Platform Developer")
    board("title", "Software Engineer", age=5)
    assert "title" in _ids()


def test_specialty_retrieval_requires_applied_skills_on_one_resume(board, monkeypatch):
    board("base", "Software Engineer")
    for key, title in [("bridge", "Cloud Systems Specialist"), ("noise", "Sales Associate"),
                       ("split", "Cloud Systems Specialist")]:
        board(key, title, "other", tech={"role_specialties": ["cloud_engineering"]})
        skills = ["aws", "terraform", "docker"] if key != "split" else ["aws", "java", "go"]
        inv._postings().update_one({"job_id": key}, {"$set": {"requirements.required_skills": skills}})
    for key, title in [("grid", "Grid Resilience and DC Distribution Engineer"),
                       ("lab", "Scientific Analyst, Observatory"), ("bio", "Biosignal Engineer")]:
        board(key, title, "other", tech={"role_specialties": ["cloud_engineering"]})
        inv._postings().update_one({"job_id": key},
                                   {"$set": {"requirements.required_skills": ["aws", "terraform", "docker"]}})
    monkeypatch.setattr(feed, "_build_profile", lambda *args: {"_profiles": [
        {"profile": {"families": {"software_engineering"}, "tech": {"role_specialties": ["cloud_engineering"]},
                     "experience_skills": skills}} for skills in ({"aws", "terraform", "docker"}, {"java", "go"})]})
    assert _ids() == {"base", "bridge"}


def test_missing_family_lookup_keeps_original_board(board, monkeypatch):
    board("base", "Software Engineer")
    board("target", "React Developer (Digital Marketing)", "marketing")
    original = inv.find_active_fresh

    def fail_secondary(**kwargs):
        if kwargs.get("exclude_families"):
            raise TimeoutError
        return original(**kwargs)

    monkeypatch.setattr(inv, "find_active_fresh", fail_secondary)
    assert _ids() == {"base"}


def test_overflow_keeps_additional_supported_matches_within_view(board, monkeypatch):
    monkeypatch.setattr(feed, "GLOBAL_KEEP", 2)
    for key in ["a", "b", "c"]:
        board(key, "Software Engineer")
    board("senior", "Software Engineer", level="senior")
    assert _ids() == {"a", "b", "c"}


def test_broad_search_recovers_older_own_level_roles_without_title_overlap(board, monkeypatch):
    monkeypatch.setattr(feed, "OWN_LEVEL_SLICE", 1)
    monkeypatch.setattr(feed, "TITLE_SLICE", 1)
    for i in range(7):
        board("job" + str(i), "Backend Platform Developer", age=1+i)
    assert _ids() == {"job" + str(i) for i in range(7)}


def test_unknown_alignment_needs_full_eligible_title_evidence(board, monkeypatch):
    board("match", "React Developer", "other")
    board("unrelated", "React Developer", "other")
    board("teaser", "React Developer", "other", body_state="teaser")
    board("other", "Shipping Manager", "operations")
    board("cross", "React Developer", "other")
    original = feed._score_rows

    def score(rows, *args, **kwargs):
        original(rows, *args, **kwargs)
        for row in rows:
            if row["tenant"] != "unrelated":
                row["fit"]["role_alignment"] = {"tier": "unknown",
                                                 "cross_domain": row["tenant"] == "cross"}

    monkeypatch.setattr(feed, "_score_rows", score)
    assert _ids() == {"match"}


def test_bank_title_uses_resolved_employer_before_scoring(board, monkeypatch):
    board("bank", "Software Engineer - Vice President", level="executive")
    col = inv._db().job_postings
    col.update_one({"tenant": "bank"}, {"$set": {"employer_name": "NUTMEG CONTAINER CORPORATION",
                   "requirements.job_level": "executive", "requirements.required_years": 5}})
    seen = []
    original = feed._score_rows

    def inspect(rows, *args, **kwargs):
        seen.extend((r["company"], r["seniority"], r["_requirements"]["job_level"]) for r in rows)
        original(rows, *args, **kwargs)

    monkeypatch.setattr(feed, "_score_rows", inspect)
    assert _ids() == {"bank"}
    assert seen == [("JPMorgan Chase", "senior", "senior")]
    assert col.find_one({"tenant": "bank"})["requirements"]["job_level"] == "executive"


def test_personal_overflow_is_bounded_before_an_async_job_can_be_saved(monkeypatch):
    from services import resume_service as rs
    import json

    cards = [{"job_id": str(i), "match_score": 83, "geo_us": True, "days_ago": 4,
              "fit": {"eligibility": "eligible"}, "pad": "x" * 900} for i in range(3)]
    cards.append(dict(cards[0], job_id="other", geo_us=False, days_ago=0))
    result = {"jobs": cards, "total": 4, "ok": True, "policy": {}, "served_from": "inventory"}
    monkeypatch.setattr(rs, "_feed_from_inventory", lambda *args: result)
    monkeypatch.setattr(rs, "_stamp_job_logos", lambda value: value)
    monkeypatch.setattr(rs, "POLL_RESULT_MAX_BYTES", 3700)
    got = rs.run_board_source("career_pages", {"user_email": EMAIL, "board": "for_you"})
    assert len(json.dumps(got)) <= 3700
    assert [r["job_id"] for r in got["jobs"]] == ["0", "1", "2"]
    assert got["total"] == 3 and got["window_counts"]["d7"] == 3


def test_declared_target_is_searched_even_if_missing_from_generated_titles(board, monkeypatch):
    board("optics", "Assistant Engineer - Optical Solutions", "marketing")
    monkeypatch.setattr(feed, "_build_profile", lambda *args: {"_profiles": [
        {"profile": {"families": {"software_engineering"},
                     "declared_target_roles": ["Assistant Engineer"]}}]})
    assert _ids() == {"optics"}


def test_declared_internships_extend_default_view(mock_db):
    email = "intern-request@example.test"
    prefs = mock_db.user_preferences
    prefs.insert_one({"user_email": email, "experience_level": "Junior",
                      "target_roles": ["International Sales"]})
    assert experience_view.for_user(email)["levels"] == ["entry"]
    prefs.update_one({"user_email": email}, {"$set": {"target_roles": ["Backend Engineer Intern"]}})
    assert experience_view.for_user(email)["levels"] == ["intern", "entry"]


def test_senior_title_needs_explicit_affordable_minimum(board, monkeypatch):
    monkeypatch.setattr(experience_view, "for_user", lambda e: {"levels": ["mid"], "years": 4})
    for i in range(4):
        board("recent" + str(i), "Software Engineer")
    for key, minimum in [("snap", 2), ("too_far", 5), ("preferred", None), ("fixed", 3)]:
        board(key, "Senior Software Engineer", level="senior", age=10)
        inv._db().job_postings.update_one({"tenant": key}, {"$set": {
            "requirements.required_years": minimum or 2,
            "requirements.jd.experience.min_years": minimum,
            "level_evidence": {"requisition": "locked"} if key == "fixed" else None}})
    data = dict(user_email=EMAIL, board="for_you", titles=["Software Engineer"])
    rows = {r["job_id"]: r for r in feed.build_feed("workday", data)["jobs"]}
    assert rows["snap"]["seniority"] == "mid"
    assert rows["snap"]["posted_seniority"] == "senior"
    assert rows["snap"]["title"] == "Senior Software Engineer"
    assert all(rows.get(k, {}).get("seniority", "senior") == "senior"
               for k in ("preferred", "too_far", "fixed"))
    assert inv._db().job_postings.find_one({"job_id": "snap"})["seniority"] == "senior"


def test_neighboring_technical_titles_require_positive_alignment(board):
    board("base", "Software Engineer")
    board("ml", "AI/Machine Learning Experience Engineer", "teaching")
    board("data", "Data Platform Engineer", "data_engineering")
    board("svc", "Developer II - ServiceNow Developer", "other")
    board("ai", "Associate Automation & AI Engineer", "data_science")
    board("unrelated", "Data Platform Engineer", "data_engineering")
    board("tax", "Teaching Assistant", "teaching")
    assert _ids() == {"base", "ml", "data", "svc", "ai"}


def test_integration_and_cloud_titles_recover_from_old_categories(board):
    board("base", "Software Engineer")
    board("architecture", "Data and Integration Architect", "hardware_engineering")
    board("network", "Cloud Network Engineer, Mid", "it_support")
    board("unrelated", "Data and Integration Architect", "hardware_engineering")
    board("physical", "Hardware Integration Architect", "hardware_engineering")
    assert _ids() == {"base", "architecture", "network"}


def test_education_substitute_cannot_lower_professional_minimum():
    jd = ("Minimum Qualifications\n- 5+ years professional experience working with complex code bases\n"
          "- Bachelor's degree in Computer Science, or at least three years of proven experience "
          "in lieu of a degree")
    assert fit.extract_requirements(jd, "Sr. Software Engineer")["required_years"] == 5
    assert fit.extract_requirements("Bachelor's degree or three years of experience in lieu of a degree",
                                    "Software Engineer")["required_years"] is None


def test_generic_admin_skills_cannot_outscore_occupation(monkeypatch):
    profile = fit._profile_from_skills(["Documentation", "Onboarding", "Monitoring"],
                                        ["Software Engineer"], 4)
    profile["tech"] = {"role_families": ["software_engineering"], "classification_confidence": 0.5}
    profile["experience_skills"] = profile["listed_skills"]
    profile["skills_only"] = False
    req = fit.extract_requirements("Required: documentation, onboarding, monitoring.",
                                   "Custody Documentation Administrator")
    req = dict(req, role_family="accounting", required_skills=["documentation", "onboarding", "monitoring"])
    got = fit.score_one(title="Custody Documentation Administrator", profile=profile,
                        job={"requirements": req})
    assert got["match_score"] < 50
    assert got["role_alignment"]["cross_domain"]


def test_full_retrieval_overlaps_independent_windows_without_changing_order(board, monkeypatch):
    from services import employer_business_model
    clock = datetime.now(timezone.utc)
    monkeypatch.setattr(employer_business_model, "_now", lambda: clock)
    # Three distinct queries with independent limits. Each observes both
    # other reads in flight, without timing assertions.
    import threading
    board("base", "Software Engineer")
    board("direct", "React Developer", family="other")
    board("adjacent", "Cloud Security Engineer", family="other")
    payload = dict(user_email=EMAIL, board="for_you", titles=["Software Engineer", "React Developer"])
    original = inv.find_active_fresh
    barrier = threading.Barrier(3, timeout=2)
    arrived = []
    errors = []

    def fetch(**kwargs):
        if kwargs.get("title_pattern") or kwargs.get("limit") == feed.CANDIDATE_LIMIT:
            try:
                barrier.wait()
                arrived.append(kwargs)
            except threading.BrokenBarrierError:
                errors.append("serial retrieval")
        return original(**kwargs)

    reference = feed.build_feed("workday", payload)
    monkeypatch.setattr(inv, "find_active_fresh", fetch)
    result = feed.build_feed("workday", payload)
    assert not errors and len(arrived) == 3
    assert all(k["source"] == "workday" and k["include_undated"] for k in arrived)
    assert result["jobs"] == reference["jobs"]
