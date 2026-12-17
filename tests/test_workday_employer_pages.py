"""Offline examples of employer-specific listing paths and requisition fields."""
import json
from uuid import uuid4

import pytest
from services.ats_providers import job_sitemap as js
from services.ats_providers import registry
from services.ats_providers.base import FetchContext

from services import job_ingest_worker as worker

DESCRIPTION = "Design and ship software for the operations group. " * 18
ASML = {"status": "Open", "id": "J-00361310", "source": "workday",
        "displayJobTitle": "Engineer", "location": "Wilton, CT", "country": "US",
        "descriptionExternal": DESCRIPTION, "timeType": "Full time",
        "applyUrl": "https://asml.wd3.myworkdayjobs.com/ASMLEXT1/job/CT/Engineer_J-00361310-1/apply",
        "datePosted": "2026-12-10T00:00:00", "dateOpened": "2024-01-01"}


def asml_page(job):
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps({
        "props": {"pageProps": {"jobData": job}}}) + '</script>'


def ld(ident, org, date="2026-12-10"):
    return '<script type="application/ld+json">' + json.dumps({
        "@type": "JobPosting", "title": "Engineer", "datePosted": date,
        "description": DESCRIPTION, "identifier": {"value": ident},
        "hiringOrganization": {"name": org},
        "jobLocation": {"address": {"addressLocality": "Wilton", "addressRegion": "CT"}}}) + "</script>"


PARSONS = ('<script>var jobTitle = "Engineer"; var jobDescriptionHtml = "&lt;p&gt;' + DESCRIPTION +
           '&lt;/p&gt;"; var postedDate = "Dec 10, 2026"; var requisitionId = "R188581"; '
           'var addressRegion = "CT"; var addressLocality = "Wilton"; var addressCountry = "US";'
           'var employmentType = "FULL_TIME";</script>'
           '<a href="https://parsons.wd5.myworkdayjobs.com/Search/job/Wilton/Engineer_R188581/apply">Apply</a>')
HUNT = ld("a-site-uuid", "Huntington", "12/10/2026") + (
    '<a href="https://huntington.wd12.myworkdayjobs.com/HNBcareers/job/CT/Engineer_R0074821-1">Apply</a>')
INEOS = ld(None, "INEOS Oxide") + (
    '<a href="https://ineos.wd503.myworkdayjobs.com/INEOScareers/job/CT/Engineer_REQ-3091">Apply</a>')
SITES = {
    "huntington": ("/jobs-site.xml", "/search/jobdetails/engineer/abcd", HUNT, "R0074821"),
    "asml": ("/en/job_posting-sitemap.xml", "/en/careers/find-your-job/engineer-j00361310",
             asml_page(ASML), "J-00361310"),
    "parsons": ("/sitemap.xml", "/jobs/engineer-r-188581-jobs", PARSONS, "R188581"),
    "erickson": ("/sitemap.xml", "/job/12345/engineer/", ld("R0103579", "Erickson Senior Living"), "R0103579"),
    "ineos": ("/sitemap.xml", "/jobs/18674/details", INEOS, "REQ-3091"),
}


def read(tenant, page=None, robots=""):
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER)
               if m["vendor"] == "job_sitemap" and m["tenant"] == tenant]
    ep = worker._endpoint_from_member(member)
    base = "https://" + ep.host
    index, path, body, _ = SITES[tenant]
    loc = base + path
    if tenant == "ineos":
        loc = loc.replace("https:", "http:")
    urls = [loc, "https://test.wd1.myworkdayjobs.com" + path, base + "/jobs/administrative-support/"]
    xml = "<urlset>" + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"
    data = {base + "/robots.txt": robots, base + index: xml, base + path: page or body}
    ctx = FetchContext(get_json=None, get_text=lambda u, **kw: (200, data[u]),
                       options={"page_cache": js._DictCache(uuid4().hex)})
    return list(registry.get("job_sitemap").list_jobs(ep, ctx)), ctx


@pytest.mark.parametrize("tenant", SITES)
def test_site_lists_current_jobs_by_requisition(tenant):
    rows, ctx = read(tenant)
    row, = rows
    assert not ctx.listing_truncated
    assert row.source_job_id == SITES[tenant][3]
    assert row.apply_url.startswith("https://") and row.apply_url.endswith(SITES[tenant][1])
    assert row.posted_at.startswith("2026-12-10")
    assert "Wilton" in row.location and "operations group" in row.description


@pytest.mark.parametrize("tenant,page", [
    ("asml", asml_page(dict(ASML, status="Closed"))),
    ("asml", asml_page(dict(ASML, id="J-9999"))),
    ("parsons", PARSONS.replace("Engineer_R188581", "Engineer_R123")),
    ("huntington", HUNT.replace("huntington.wd12", "wrong.wd12")),
    ("ineos", ld(None, "Other")),
    ("erickson", ld("missing", "Other")),
])
def test_unproven_pages_never_fall_back_to_local_ids(tenant, page):
    rows, _ = read(tenant, page)
    assert not rows


def test_erickson_honors_published_crawl_delay(monkeypatch):
    waits = []
    monkeypatch.setattr("time.sleep", waits.append)
    rows, _ = read("erickson", robots="User-agent: *\nCrawl-delay: 2")
    assert rows and len(waits) == 2 and all(1.5 < w <= 2 for w in waits)


def test_long_crawl_delay_defers_work_instead_of_blocking_the_worker(monkeypatch):
    monkeypatch.setattr("time.sleep", lambda _: pytest.fail("worker would stall"))
    rows, ctx = read("erickson", robots="User-agent: *\nCrawl-delay: 86400")
    assert not rows and ctx.listing_truncated


def test_unrecognized_sitemap_cannot_close_board():
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER) if m["host"] == "www.asml.com"]
    ep = worker._endpoint_from_member(member)
    ctx = FetchContext(get_json=None, get_text=lambda url, **kw: (
        200, "" if url.endswith("robots.txt") else "<urlset><url><loc>https://www.asml.com/new-format/1</loc></url></urlset>"))
    assert not list(registry.get("job_sitemap").list_jobs(ep, ctx))
    assert ctx.listing_truncated


def test_huntington_html_entity_in_script_type():
    rows, _ = read("huntington", HUNT.replace("ld+json", "ld&#x2B;json"))
    assert rows[0].source_job_id == "R0074821"


def test_ineos_full_description_and_city_come_from_visible_page():
    body = INEOS.replace(DESCRIPTION, "teaser").replace("ld+json", "ld&#x2B;json")
    body += ('<div class="s-wysiwyg u-margin-bottom-large"><p>' + DESCRIPTION + '</p></div>'
             '<aside><span>Location</span> Pasadena, TX, United States</aside>')
    rows, _ = read("ineos", body)
    assert rows[0].location == "Pasadena, TX, United States"
    assert "operations group" in rows[0].description and "teaser" not in rows[0].description
