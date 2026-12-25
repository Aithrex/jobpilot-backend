"""A posting titled like the user's own titles is retrieved, however busy the week.

Replaying every real user's board against everything crawled in the week
(2026-11-03): today's title-matched postings were 97-100% listed and the
week's 76-89%, and every miss was never RETRIEVED - the window is the newest
CANDIDATE_LIMIT rows, two or three days for a broad profile.
"""
from datetime import datetime, timedelta, timezone

import pytest

from services import experience_view
from services import inventory_feed
from services import job_inventory_service as inv

NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)
FAMS = ["software_engineering", "data_engineering"]


@pytest.fixture()
def db(monkeypatch):
    d = inv._db()
    d.job_postings.delete_many({})
    monkeypatch.setattr(inv, "_now", lambda: NOW)
    monkeypatch.setattr(inventory_feed, "CANDIDATE_LIMIT", 8)
    yield d
    d.job_postings.delete_many({})


def _post(sjid, title, age_days):
    inv.upsert_posting({
        "source": "workday", "source_job_id": sjid, "company": "Acme",
        "url": f"https://acme.wd1.myworkdayjobs.com/x/job/{sjid}", "title": title,
        "location": ["Austin, TX, USA"], "description": "", "employment_type": "Full time",
        "posted_at": NOW - timedelta(days=age_days), "cost_class": "free",
        "source_quality": "direct"}, now=NOW - timedelta(days=age_days))


def _seed(db):
    for i in range(8):                                  # today's software fills the window
        _post(f"SW{i}", "Software Engineer", 0)
    _post("DE1", "Senior Data Engineer", 4)             # titled like the user, older
    _post("DE2", "Data Engineer II", 6)
    _post("STAFF", "Staff Data Engineer", 5)
    _post("ETL", "ETL Developer", 5)                    # same family, not titled
    _post("CTR", "Data Center Engineer", 5)             # the words, not the title
    _post("OLD", "Data Engineer", 40)                   # outside the window days
    db.job_postings.update_many({}, {"$set": {"status": "active"}})


def _window():
    return inv.find_active_fresh(source="workday", max_age_days=30, limit=8, now=NOW,
                                 role_families=FAMS)


def _ids(rows):
    return {d["source_job_id"] for d in rows}


def test_recover_short_industrial_and_finance_titles_from_duties():
    from services import fit_score, inventory_feed
    signals = ["avionics", "failure reporting", "failure analysis"]
    physical = "Senior Reliability Engineer"
    assert fit_score.engineering_specialty(physical.lower(), " ".join(signals)) == "physical_engineering"
    assert fit_score.engineering_specialty("site reliability engineer", " ".join(signals)) is None
    assert fit_score.classify_role("Manager, Corporate Finance") == "finance"
    assert fit_score.classify_role("Software Engineer, Corporate Finance") == "software_engineering"
    for title, duties in [(physical, signals), ("Design and Prototyping Engineer", ["cad", "machining"])]:
        req = {"role_family": "hr", "jd": {"additional_skills": duties}}
        assert inventory_feed._physical_duties(title, req)
        assert not inventory_feed._physical_duties(title, {"jd": {"additional_skills": ["monitoring"]}})
        assert not inventory_feed._physical_duties("Cloud Reliability Engineer", req)


def test_titled_postings_beyond_a_full_window_are_retrieved(db):
    _seed(db)
    window = _window()
    assert _ids(window) == {f"SW{i}" for i in range(8)}
    extra = inventory_feed._title_slice(window, ["Data Engineer"], FAMS, "", source="workday")
    assert _ids(extra) == {"DE1", "DE2", "STAFF"}


def test_the_users_levels_bound_the_slice_and_an_unstated_level_rides_along(db, monkeypatch):
    _seed(db)
    monkeypatch.setattr(experience_view, "for_user", lambda email: {"levels": ["mid"]})
    extra = inventory_feed._title_slice(_window(), ["Data Engineer"], FAMS, "u@x.io",
                                        source="workday")
    assert "STAFF" not in _ids(extra)
    assert "DE2" in _ids(extra)


def test_an_unfilled_window_or_no_titles_adds_nothing(db, monkeypatch):
    _seed(db)
    window = _window()
    assert inventory_feed._title_slice(window, [], FAMS, "", source="workday") == []
    assert inventory_feed._title_slice(window, ["Engineer"], FAMS, "", source="workday") == []
    monkeypatch.setattr(inventory_feed, "CANDIDATE_LIMIT", 50)
    assert inventory_feed._title_slice(window, ["Data Engineer"], FAMS, "", source="workday") == []


def test_title_phrases_drop_seniority_and_lone_generic_nouns():
    assert inventory_feed.title_phrases(
        ["Senior Data Engineer II", "Engineer", "DevOps Engineer", "devops engineer"]
    ) == ["data engineer", "devops engineer"]


def test_full_personalized_list_keeps_first_and_last_target_with_filters(db, monkeypatch):
    # A saved board can have 40 titles plus 12 distinct declared roles.
    # Multiple words expand into a large regex even with ordinary, short titles.
    titles = [f"{tool} {role}" for tool in ("Cloud", "Mobile", "Application", "Network")
              for role in ("Security Engineer", "Support Engineer", "Support Analyst",
                           "Reliability Engineer", "Data Engineer", "Platform Developer",
                           "Systems Engineer", "Operations Engineer", "Solutions Architect",
                           "Security Analyst", "Infrastructure Specialist", "Test Engineer",
                           "Automation Engineer")]
    monkeypatch.setattr(experience_view, "for_user", lambda _: {"levels": ["mid"], "years": 4})
    for i, title in enumerate([titles[0], titles[-1], "Mobile Systems Engineer",
                               "Cloud Technical Security Engineer", titles[0], titles[-1]]):
        db.job_postings.insert_one({
            "job_id": str(i), "source_job_id": str(i), "status": "active", "cost_class": "free",
            "role_family": "other", "title_raw": title, "source": "workday",
            "tenant": "elsewhere" if i == 4 else "target", "seniority": "staff" if i == 5 else "mid",
            "posted_at": None if i == 1 else NOW, "first_seen_at": NOW,
            "posted_at_confidence": inv.CONFIDENCE_UNKNOWN if i == 1 else "exact",
        })
    _, extra = inventory_feed._personal_candidates(
        titles, ["operations"], "user@example.test", source="workday", tenants=["target"])
    assert _ids(extra) == {"0", "1", "2"}


def test_many_title_patterns_share_one_result_limit_and_keep_literal_metacharacters(db):
    import re

    titles = [f"Platform{n} Quality Assurance Engineer" for n in range(40)] + ["C++ Tools Engineer"]
    patterns = inventory_feed.title_patterns(titles, cap=52)
    assert len(patterns) > 1
    assert all(len(p) <= inv.MAX_TITLE_PATTERN for p in patterns)
    pattern = re.compile(inventory_feed.title_pattern(titles, cap=52), re.I)
    assert all(pattern.search(t) for t in titles)
    assert not pattern.search("C Tools Engineer")
    for i, title in enumerate((titles[0], titles[-1], "C Tools Engineer")):
        _post(str(i), title, 3 - i)
    db.job_postings.update_many({}, {"$set": {"status": "active"}})
    rows = inv.find_active_fresh(title_pattern=patterns, source="workday", limit=1)
    assert _ids(rows) == {"1"}


def test_personalized_reads_skip_complete_windows_but_always_find_other_families(monkeypatch):
    monkeypatch.setattr(inventory_feed, "CANDIDATE_LIMIT", 10)
    monkeypatch.setattr(experience_view, "for_user", lambda _: {"levels": ["mid"]})
    reads = []

    def fetch(**kwargs):
        reads.append(kwargs)
        return []

    monkeypatch.setattr(inv, "find_active_fresh", fetch)
    dated = [{"job_id": str(i), "posted_at_confidence": "exact"} for i in range(10)]
    undated = [{"job_id": str(i + 10), "posted_at_confidence": inv.CONFIDENCE_UNKNOWN} for i in range(2)]
    for window, complete in [(dated[:9] + undated[:1], True), (dated, False), (undated, False),
                             ([], True), (None, False)]:
        reads.clear()
        inventory_feed._personal_candidates(["Operations Analyst"], ["operations"], "user@example.test",
                                            window=window, tenants=["target"], source="workday")
        assert any(r.get("exclude_families") == ["operations"] and r.get("title_pattern") for r in reads)
        assert all(r["tenants"] == ["target"] and r["source"] == "workday" for r in reads)
        assert sum(bool(r.get("role_families")) for r in reads) == (0 if complete else 2)
