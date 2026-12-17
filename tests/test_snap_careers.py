"""Snap publishes Workday jobs on its own site. No network or Workday calls."""
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from services.ats_providers import job_sitemap as js
from services.ats_providers import registry
from services.ats_providers.base import ChallengeError, Endpoint, FetchContext

from services import job_ingest_worker as worker

BASE = "https://careers.snap.com"
BOARD = "https://wd1.myworkdaysite.com/recruiting/snapchat/snap/job/LA/"
SITE = Endpoint(vendor="job_sitemap", host="careers.snap.com", tenant="snapchat",
                extra={"requisition_ids": True})
PROVIDER = registry.get("job_sitemap")


def page(key, body):
    data = {key: {"data": {"body": body}}}
    return "<script>window.ASYNC_DATA_CONTROLLER_CACHE=" + json.dumps(data) + ";window.next={}</script>"


def posting(ident="H127RI"):
    return {"External_Posting": "1", "id": ident, "title": "Research Intern",
            "absolute_url": BOARD + "Research-Intern_R0047689-1",
            "startDate": "2026-12-12", "lastUpdateDateTime": "2026-12-16",
            "timeType": "Full time", "jobDescription": "<p>Study ranking systems.</p>" * 30,
            "offices": [{"location": "Los Angeles, California"}, {"location": "New York, NY"}]}


def context(jobs, detail=None, robots="", **kwargs):
    responses = {BASE + "/robots.txt": (200, robots),
                 BASE + "/jobs": (200, page("jobs--{}", [{"_source": j} for j in jobs])),
                 BASE + "/job?id=H127RI": detail or (200, page("job-H127RI", posting()))}
    asked = []

    def get(url, **opts):
        asked.append(url)
        return responses[url]

    return FetchContext(get_text=get, get_json=None, options={"page_cache": js._DictCache(uuid4().hex)},
                        **kwargs), asked


def test_snap_is_an_own_host_career_seed():
    members = worker._load_seed_members(worker.SOURCE_CAREER)
    snap, = [m for m in members if m["host"] == SITE.host and m["vendor"] == SITE.vendor]
    assert snap["tenant"] == "snapchat" and snap["extra"]["requisition_ids"]
    assert worker._own_site_host(snap) == SITE.host


def test_employer_transport_never_follows_a_redirect_to_workday(monkeypatch):
    from types import SimpleNamespace

    from services import jd_fetcher, web_bot_auth

    calls = []

    def redirect(self, url, **kwargs):
        calls.append((url, kwargs.get("allow_redirects", True)))
        return SimpleNamespace(status_code=302, headers={"Location": BOARD}, text="")

    monkeypatch.setattr(jd_fetcher, "url_is_safe", lambda url: (True, ""))
    monkeypatch.setattr(web_bot_auth.BotSession, "get", redirect)
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER) if m["host"] == SITE.host]
    ctx = worker._provider_fetch_context(member, cutoff=datetime.now(UTC),
                                        deadline=float("inf"), stop=None)
    assert ctx.get_text(BASE + "/jobs", vendor="job_sitemap") == (302, None)
    assert calls == [(BASE + "/jobs", False)]


def test_snap_keeps_display_id_in_url_but_merges_on_workday_requisition():
    ctx, asked = context([posting(), posting()])
    row, = PROVIDER.list_jobs(SITE, ctx)
    assert row.apply_url == BASE + "/job?id=H127RI"
    assert row.source_job_id == "R0047689"
    assert row.title == "Research Intern" and "Study ranking" in row.description
    assert "Los Angeles" in row.location and "New York" in row.location
    assert row.posted_at.startswith("2026-12-12") and row.employment_type == "Full time"
    assert not ctx.listing_truncated
    assert asked == [BASE + "/robots.txt", BASE + "/jobs", row.apply_url]
    ctx.cutoff_iso = "2026-12-14"
    assert not list(PROVIDER.list_jobs(SITE, ctx))
    assert asked.count(row.apply_url) == 1


@pytest.mark.parametrize("job", [posting("../x"), {}, dict(posting(), External_Posting="0"),
                                 dict(posting(), absolute_url=BOARD.replace("snapchat", "other") + "a_R1")])
def test_untrusted_listing_does_not_fetch_details_or_close_jobs(job):
    ctx, asked = context([job])
    assert not list(PROVIDER.list_jobs(SITE, ctx))
    assert ctx.listing_truncated and len(asked) == 2


@pytest.mark.parametrize("detail", [(200, "missing data"), (503, ""), (200, page("job-H127RI", posting("X"))),
                                    (200, page("job-H127RI", dict(posting(), absolute_url=BOARD + "a_R333")))])
def test_unverified_details_cannot_complete_the_board(detail):
    ctx, _ = context([posting()], detail)
    if detail[0] == 503:
        with pytest.raises(ChallengeError):
            list(PROVIDER.list_jobs(SITE, ctx))
    else:
        assert not list(PROVIDER.list_jobs(SITE, ctx))
        assert ctx.listing_truncated


def test_snap_obeys_robots():
    ctx, asked = context([posting()], robots="User-agent: *\nDisallow: /jobs")
    assert not list(PROVIDER.list_jobs(SITE, ctx))
    assert asked == [BASE + "/robots.txt"] and ctx.listing_truncated


def test_campaign_code_can_itself_be_the_workday_requisition():
    job = dict(posting(), absolute_url=BOARD + "Research-Intern_H127RI-2")
    ctx, _ = context([job], (200, page("job-H127RI", job)))
    row, = PROVIDER.list_jobs(SITE, ctx)
    assert row.source_job_id == "H127RI" and not ctx.listing_truncated


@pytest.mark.parametrize("limit", ["member", "shard", "cancel"])
def test_sitemap_budget_expires_after_first_detail(monkeypatch, limit):
    from threading import Event

    from services import job_sitemap_cache

    stop = Event()
    ctx, asked = context([posting(), dict(posting("NEXT"), absolute_url=BOARD + "Other_R1234")],
                         stop=stop)
    cache = ctx.options["page_cache"]
    put = cache.put

    def finish_page(url, entry):
        put(url, entry)
        ctx.deadline = 0
        if limit == "cancel":
            stop.set()

    monkeypatch.setattr(cache, "put", finish_page)
    monkeypatch.setattr(worker, "_provider_fetch_context", lambda *a, **kw: ctx)
    monkeypatch.setattr(job_sitemap_cache, "cache_for", lambda key: cache)
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER) if m["host"] == SITE.host]
    rows = worker._list_via_provider(member, cutoff=datetime(2026, 12, 10, tzinfo=UTC),
                                     deadline=0 if limit == "shard" else float("inf"), stop=stop)
    assert asked == [BASE + "/robots.txt", BASE + "/jobs", BASE + "/job?id=H127RI"]
    assert member["_listing_truncated"]
    expected = ["job_sitemap-snapchat:R0047689"] if limit == "member" else []
    assert [r["source_job_id"] for r in rows] == expected


def test_snap_locations_and_identity_survive_ingestion(monkeypatch):
    from services import inventory_feed, job_inventory_service, job_sitemap_cache

    now = datetime.now(UTC)
    job = dict(posting(), startDate=now.date().isoformat())
    ctx, _ = context([job], (200, page("job-H127RI", job)))
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER) if m["host"] == SITE.host]
    monkeypatch.setattr(worker, "_provider_fetch_context", lambda *a, **kw: ctx)
    monkeypatch.setattr(job_sitemap_cache, "cache_for", lambda key: ctx.options["page_cache"])
    listing, = worker._list_via_provider(member, cutoff=now - timedelta(days=7), deadline=float("inf"))
    assert listing["locations"] == ["Los Angeles, California", "New York, NY"]
    doc = job_inventory_service.normalize_posting(listing)
    card = inventory_feed._row_from_posting(doc, tz_offset=0)
    assert card["apply_link"] == BASE + "/job?id=H127RI"
    assert card["_req_key"] == "req|snapchat|R0047689"
    old = dict(doc, source="workday", ats="workday", source_job_id="workday-snapchat-snap:R0047689",
               canonical_url=BOARD + "Research-Intern_R0047689")
    previous = inventory_feed._row_from_posting(old, tz_offset=0)
    assert len(inventory_feed._dedupe([card, previous])) == 1


def test_har_review_only_counts_indexed_pages_for_this_host():
    from scripts.review_employer_har import review

    def record(url, body):
        return {"request": {"method": "GET", "url": url},
                "response": {"status": 200, "content": {"text": body}}}

    detail = page("job-H127RI", posting())
    entries = [record(BASE + "/robots.txt", ""),
               record(BASE + "/jobs", page("jobs--{}", [{"_source": posting()}])),
               record("https://unrelated.example/job?id=H127RI", detail),
               record(BASE + "/job?id=other", detail)]
    assert review("snapchat", entries)["verified"] == []
    entries.extend([record(BASE + "/job?id=H127RI", detail)] * 2)
    report = review("snapchat", entries)
    assert report["listed_urls"] == 1
    assert report["verified"] == ["R0047689"]
