"""`job_sitemap`: an employer's own careers site read from its sitemap.

No live transport: every request goes to a fake `get_text` that fails the test
on any URL it was not told about, which is how "never fetches Workday" and
"never leaves the member's host" are proven.
"""
import json
from uuid import uuid4

import pytest

from services.ats_providers import job_sitemap as js
from services.ats_providers import registry
from services.ats_providers.base import ChallengeError, Endpoint, FetchContext

HOST = "careers.example-employer.com"
ROBOTS = (200, "User-agent: *\nDisallow: /search-jobs/\nSitemap: https://%s/sitemap.xml\n" % HOST)


def _sitemap(urls, bom=True, close=True):
    body = "".join("<url><loc>%s</loc><lastmod>2026-12-10</lastmod></url>" % u for u in urls)
    xml = ('<?xml version="1.0" encoding="utf-8"?><urlset xmlns="http://www.sitemaps.org/'
           'schemas/sitemap/0.9">' + body + ("</urlset>" if close else ""))
    return ("﻿" if bom else "") + xml


def _page(title, ident=None, req_link=None, date="2026-12-09", body="Do the job well. " * 20):
    ld = {"@context": "https://schema.org", "@type": "JobPosting", "title": title,
          "datePosted": date, "description": "<p>%s</p>" % body,
          "hiringOrganization": {"@type": "Organization", "name": "Example"},
          "jobLocation": {"@type": "Place", "address": {"addressLocality": "Austin",
                                                       "addressRegion": "TX",
                                                       "addressCountry": "United States"}}}
    if ident:
        ld["identifier"] = {"@type": "PropertyValue", "value": ident}
    link = ('<a href="%s">Apply</a>' % req_link) if req_link else ""
    return ('<html><head><script type="application/ld+json">%s</script></head>'
            '<body>%s</body></html>' % (json.dumps(ld), link))


def job_url(n):
    return "https://%s/job/austin/role-%d/1105/%d" % (HOST, n, 1000 + n)


def setup(n_jobs=3, pages=None, sitemap=None, robots=ROBOTS, extra=None, cache=None):
    urls = [job_url(i) for i in range(n_jobs)]
    pages = pages if pages is not None else {
        u: (200, _page("Role %d" % i, ident="R%d" % (500 + i))) for i, u in enumerate(urls)}
    asked = []
    other = [
        "https://%s/" % HOST,
        "https://%s/category/engineering/1105/1" % HOST,        # not a job page
        "https://cvshealth.wd1.myworkdayjobs.com/x/job/y_R1",   # off host, Workday
        "https://elsewhere.example.org/job/a/b/1/2",            # off host
    ]

    def get_text(url, **kwargs):
        asked.append(url)
        if url == "https://%s/robots.txt" % HOST:
            return robots
        if url == "https://%s/sitemap.xml" % HOST:
            return sitemap if sitemap is not None else (200, _sitemap(urls + other))
        if url in pages:
            return pages[url]
        raise AssertionError("Unapproved request: " + url)

    ep = Endpoint(vendor="job_sitemap", tenant="exampletenant", host=HOST,
                  display_name="Example", extra=extra if extra is not None else {"requisition_ids": True})
    ctx = FetchContext(get_json=None, get_text=get_text,
                       options={"page_cache": cache if cache is not None else js._DictCache(uuid4().hex)})
    return ep, ctx, asked, urls


def test_registered_and_termless():
    p = registry.get("job_sitemap")
    assert p is not None and p.termless and not p.has_detail
    assert "job_sitemap" in registry.termless_vendors()


def test_bom_and_truncated_sitemaps_still_parse():
    kind, locs = js.parse_sitemap(_sitemap([job_url(1), job_url(2)]))
    assert kind == "urlset" and [l for l, _ in locs] == [job_url(1), job_url(2)]
    mojibake = "ï»¿" + _sitemap([job_url(3)], bom=False)
    assert [l for l, _ in js.parse_sitemap(mojibake)[1]] == [job_url(3)]
    cut = _sitemap([job_url(4), job_url(5)], close=False)[:-40]
    assert [l for l, _ in js.parse_sitemap(cut)[1]] == [job_url(4)]


def test_lists_jobs_with_workday_requisition_ids_and_never_leaves_the_host():
    ep, ctx, asked, urls = setup()
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert sorted(r.source_job_id for r in rows) == ["R500", "R501", "R502"]
    row = next(r for r in rows if r.source_job_id == "R501")
    assert row.title == "Role 1" and row.apply_url == urls[1]
    assert "Austin" in row.location and row.country == "United States"
    assert row.posted_at.startswith("2026-12-09") and "Do the job well" in row.description
    assert all(HOST in u for u in asked)                     # never Workday, never off host
    assert not ctx.listing_truncated                          # every URL was read


def test_requisition_falls_back_to_the_workday_link_on_the_page():
    url = job_url(0)
    link = "https://acme.wd5.myworkdayjobs.com/en-US/Careers/job/Austin/Engineer_JR-0042/apply"
    ep, ctx, asked, _ = setup(n_jobs=1, pages={url: (200, _page("Engineer", req_link=link))})
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert [r.source_job_id for r in rows] == ["JR-0042"]
    assert not any("myworkday" in u for u in asked)


def test_without_requisition_ids_the_id_is_the_url_number():
    ep, ctx, _, _ = setup(n_jobs=1, extra={})
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert [r.source_job_id for r in rows] == ["1000"]


def test_pages_are_fetched_once_newest_first_and_the_listing_stays_truncated_until_all_are_read(monkeypatch):
    monkeypatch.setattr(js, "PAGES_PER_RUN", 2)
    cache = js._DictCache("budget-test")
    p = registry.get("job_sitemap")
    ep, ctx, asked, urls = setup(n_jobs=5, cache=cache)
    first = list(p.list_jobs(ep, ctx))
    assert ctx.listing_truncated
    # Highest trailing number first: role-4 then role-3.
    assert [r.source_job_id for r in first] == ["R504", "R503"]
    ep, ctx, asked, _ = setup(n_jobs=5, cache=cache)
    second = list(p.list_jobs(ep, ctx))
    assert ctx.listing_truncated and len(second) == 4
    assert urls[4] not in asked and urls[3] not in asked     # cached pages are not refetched
    ep, ctx, asked, _ = setup(n_jobs=5, cache=cache)
    third = list(p.list_jobs(ep, ctx))
    assert not ctx.listing_truncated and len(third) == 5


def test_a_cut_short_sitemap_is_never_a_complete_census():
    urls = [job_url(i) for i in range(2)]
    ep, ctx, _, _ = setup(n_jobs=2, sitemap=(200, _sitemap(urls, close=False)))
    list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert ctx.listing_truncated


def test_old_postings_are_dropped_at_the_cutoff_and_non_jobs_are_skipped():
    urls = [job_url(i) for i in range(3)]
    pages = {urls[0]: (200, _page("Old", ident="R1", date="2026-01-01")),
             urls[1]: (200, "<html>No structured data here</html>"),
             urls[2]: (404, "")}
    ep, ctx, _, _ = setup(n_jobs=3, pages=pages)
    ctx.cutoff_iso = "2026-12-01T00:00:00+00:00"
    assert list(registry.get("job_sitemap").list_jobs(ep, ctx)) == []


def test_a_challenge_raises_and_is_never_retried():
    url = job_url(0)
    ep, ctx, asked, _ = setup(n_jobs=1, pages={url: (403, "<title>Just a moment...</title>")})
    with pytest.raises(ChallengeError):
        list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert asked.count(url) == 1


def test_robots_disallow_is_obeyed():
    robots = (200, "User-agent: *\nDisallow: /job/\n")
    ep, ctx, asked, _ = setup(n_jobs=2, robots=robots)
    assert list(registry.get("job_sitemap").list_jobs(ep, ctx)) == []
    assert not any("/job/" in u for u in asked)


def test_worker_pins_the_member_to_its_own_host():
    from services import job_ingest_worker as w
    member = {"vendor": "job_sitemap", "ats": "job_sitemap", "host": "www.careers.example.com",
              "tenant": "exampletenant"}
    assert w._own_site_host(member) == "careers.example.com"
    with pytest.raises(ValueError):
        w.assert_own_site_url("careers.example.com", "https://acme.wd5.myworkdayjobs.com/x")


def test_mongo_page_cache_round_trip():
    from tests._vg_support import current_db
    from services.job_sitemap_cache import COLLECTION, MongoPageCache
    db = current_db()
    db[COLLECTION].delete_many({})
    cache = MongoPageCache("job_sitemap-acme", db=db)
    cache.put("https://x/job/1", {"kind": "job", "title": "A", "checked_at": "2026-12-10T00:00:00+00:00"})
    cache.put("https://x/job/1", {"kind": "job", "title": "B", "checked_at": "2026-12-10T00:00:00+00:00"})
    MongoPageCache("job_sitemap-other", db=db).put("https://y/job/2", {"kind": "gone"})
    assert cache.load() == {"https://x/job/1": {"kind": "job", "title": "B",
                                                "checked_at": "2026-12-10T00:00:00+00:00"}}
    assert db[COLLECTION].find_one({"_id": "job_sitemap-acme|https://x/job/1"})["expire_at"]


def test_generated_own_sites_are_career_pages_seeds():
    from services import job_ingest_worker as w
    from services.workday_own_site_catalog import WORKDAY_OWN_SITES
    members = w._load_seed_members(w.SOURCE_CAREER)
    sitemap = [m for m in members if m.get("vendor") == "job_sitemap"]
    assert WORKDAY_OWN_SITES
    assert {m["host"] for m in sitemap} == {r["host"] for r in WORKDAY_OWN_SITES} | {
        "careers.snap.com", "huntington-careers.com", "www.asml.com",
        "jobs.parsons.com", "www.ericksonseniorlivingcareers.com", "careers.ineos.com",
        "www.vanguardjobs.com", "careers.remitly.com", "jobs.clevelandclinic.org",
        "careers.clevelandcliffs.com", "careers.dxc.com",
        "careers.regeneron.com", "jobs.sap.com",
    }
    for row in WORKDAY_OWN_SITES:
        assert row["extra"].get("requisition_ids") is True
        assert "myworkday" not in row["host"]
    assert len({m["member_key"] for m in sitemap}) == len(sitemap)


# -- pages with no schema.org JobPosting (2026-12-11) -------------------------

def _phenom_page(title="Product Advisor III", req="R241089"):
    ddo = {"jobDetail": {"data": {"job": {
        "title": title, "jobRequisitionId": req, "postedDate": "2026-12-10T00:00:00.000+0000",
        "cityStateCountry": "Pittsburgh, Pennsylvania, United States of America",
        "country": "United States of America", "companyName": "PNC", "isRemote": False,
        "description": "<h1>Overview</h1><p>%s</p>" % ("Advise clients on products. " * 30)}}}}
    return ("<html><head><title>PNC</title></head><body><script>var phApp = phApp || {};"
            "phApp.ddo = %s; phApp.sessionParams = {};</script></body></html>" % json.dumps(ddo))


def _labelled_page(link=True, h1=True):
    wd = ('<a href="https://cat.wd5.myworkdayjobs.com/en-US/CaterpillarCareers/job/Peoria-IL/'
          'Accounting-Associate_R0000408286-1/apply">Apply</a>') if link else ""
    head = "<h1>Accounting Associate</h1>" if h1 else "<div class=\"t\">Accounting Associate</div>"
    return ('<html><head><meta property="og:title" content="Accounting Associate - Example Careers">'
            '</head><body><nav><h1>Menu</h1></nav>%s<div>\nLocation\nPeoria, Illinois, United States\n'
            'Date Posted\nFriday, December 11, 2026\nJob Type\nRegular\n</div><div>%s</div>%s'
            '<footer>Privacy</footer></body></html>' % (head, "Reconcile the ledger every month. " * 30, wd))


def test_phenom_embedded_job_is_read_with_its_requisition():
    url = job_url(0)
    ep, ctx, asked, _ = setup(n_jobs=1, pages={url: (200, _phenom_page())})
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert [r.source_job_id for r in rows] == ["R241089"]
    row = rows[0]
    assert row.title == "Product Advisor III" and row.posted_at.startswith("2026-12-10")
    assert "Pittsburgh" in row.location and "Advise clients" in row.description


def test_labelled_page_reads_heading_fields_and_bare_requisition():
    found = js.labelled_job(_labelled_page())
    assert found["title"] == "Accounting Associate"
    assert found["requisition"] == "R0000408286"          # repost suffix "-1" dropped
    assert found["location"] == "Peoria, Illinois, United States"
    assert found["posted_at"].startswith("2026-12-11")
    assert "Reconcile the ledger" in found["description"] and "Menu" not in found["description"]


def test_labelled_page_needs_a_workday_requisition_and_real_text():
    assert js.labelled_job(_labelled_page(link=False)) == {}
    assert js.labelled_job("<html><body><h1>Jobs</h1>"
                           '<a href="https://x.wd1.myworkdayjobs.com/s/job/a/b_R1/apply">x</a></body></html>') == {}
    # The requisition can come from a Clinch-style path instead of a link.
    found = js.labelled_job(_labelled_page(link=False), "https://c.example.com/en/jobs/r342366/talent-lead/")
    assert found["requisition"] == "R342366"


def test_labelled_page_without_a_heading_uses_its_own_title():
    found = js.labelled_job(_labelled_page(h1=False))
    assert found["title"] == "Accounting Associate"


def test_bare_requisition_keeps_hyphenated_ids():
    assert js._bare_requisition("R39892-1") == "R39892"
    assert js._bare_requisition("2133955-12") == "2133955"
    assert js._bare_requisition("R-118759") == "R-118759"
    assert js._bare_requisition("2026-60369") == "2026-60369"


def test_hollow_jsonld_gives_way_to_the_pages_other_readers():
    hollow = {"@context": "https://schema.org", "@type": "JobPosting", "title": "Product Advisor III",
              "description": "None", "datePosted": "2026-12-09"}
    page = _phenom_page().replace(
        "<head>", '<head><script type="application/ld+json">%s</script>' % json.dumps(hollow))
    url = job_url(0)
    ep, ctx, _, _ = setup(n_jobs=1, pages={url: (200, page)})
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert rows and "Advise clients" in rows[0].description


def test_a_not_a_job_verdict_from_an_older_reader_is_read_again():
    cache = js._DictCache("reader-version")
    url = job_url(0)
    cache.put(url, {"kind": "no_jobposting", "checked_at": js._now().isoformat(), "reader": 1})
    ep, ctx, asked, _ = setup(n_jobs=1, pages={url: (200, _phenom_page())}, cache=cache)
    rows = list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert url in asked and [r.source_job_id for r in rows] == ["R241089"]
    assert cache.load()[url]["reader"] == js.READER_VERSION


def test_the_jobs_microsites_are_nlx_boards_seeded_with_their_workday_tenant():
    from services import job_ingest_worker as w
    from services.ats_providers import directemployers_nlx as nlx
    seeds = {r["host"]: r for r in w._SEED_ENDPOINTS if r["vendor"] == "directemployers_nlx"}
    for host in ("jobs.ryder.com", "burlingtonstores.jobs", "careers.flowserve.com",
                 "careers.brown-forman.com", "veterans.oneok.com"):
        assert host in nlx.BOARDS and host in seeds
        assert seeds[host]["tenant"] == nlx.BOARDS[host]["tenant"]
    assert "careers.cswg.com" not in nlx.BOARDS       # C&S Wholesale, not SpartanNash
