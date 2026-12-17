"""A homepage is a partial listing and cannot prove closure."""
import json
from uuid import uuid4

import pytest
from services.ats_providers import job_sitemap as js
from services.ats_providers import registry
from services.ats_providers.base import FetchContext

from services import job_ingest_worker as worker

BOARDS = [
    ("vanguard", "vanguard.wd5.myworkdayjobs.com/vanguard_external", "183649"),
    ("remitly", "remitly.wd5.myworkdayjobs.com/Remitly_Careers", "R_107255"),
    ("ccf", "ccf.wd1.myworkdayjobs.com/ClevelandClinicCareers", "361269"),
    ("aksteel", "aksteel.wd1.myworkdayjobs.com/careers", "R14249"),
    ("dxctechnology", "dxctechnology.wd1.myworkdayjobs.com/DXCJobs", "51596650"),
]


def featured(tenant, board, req, link_req):
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER)
               if m["vendor"] == "job_sitemap" and m["tenant"] == tenant]
    ep = worker._endpoint_from_member(member)
    base = "https://" + ep.host
    path = "/job/24012345/software-engineer/"
    page = (f'<a href="{path}">Role</a><a href="{base}{path}?source=site">Role</a>'
            f'<a href="https://other.example{path}">Off site</a><a href="/job-search-results/">Search</a>')
    data = {"@type": "JobPosting", "title": "Software Engineer", "identifier": {"value": req},
            "description": "Build distributed applications. " * 35, "datePosted": "2026-12-16",
            "jobLocation": {"address": {"addressLocality": "Dallas", "addressRegion": "TX"}}}
    link = f"https://{board}/job/Dallas-TX/Software-Engineer_{link_req}-1/apply"
    detail = ('<script type="application/ld+json">' + json.dumps(data) + '</script>'
              '<script>var apply = ' + json.dumps(link).replace("/", r"\/") + ';</script>')
    responses = {base + "/robots.txt": "", base + "/": page, base + path: detail}
    ctx = FetchContext(get_json=None, get_text=lambda url, **kw: (200, responses[url]),
                       options={"page_cache": js._DictCache(uuid4().hex)})
    rows = list(registry.get(ep.vendor).list_jobs(ep, ctx))
    assert ctx.listing_truncated
    assert ctx.options["job_sitemap_urls"] == 1
    return rows


@pytest.mark.parametrize("tenant,board,req", BOARDS)
def test_featured_only_never_closes_absent_jobs(tenant, board, req):
    row, = featured(tenant, board, req, req)
    assert row.source_job_id == req
    assert row.apply_url.endswith("/job/24012345/software-engineer/")


def test_local_requisition_must_match_the_employers_board():
    tenant, board, req = BOARDS[0]
    assert not featured(tenant, board, req, "123456")
    assert not featured(tenant, "other.wd5.myworkdayjobs.com/vanguard_external", req, req)


@pytest.mark.parametrize("linked", ["R53804", "R53805"])
def test_regeneron_first_page_uses_visible_fields_and_matching_apply_link(linked):
    member, = [m for m in worker._load_seed_members(worker.SOURCE_CAREER)
               if m["vendor"] == "job_sitemap" and m["tenant"] == "regeneron"]
    ep = worker._endpoint_from_member(member)
    base = "https://careers.regeneron.com"
    path = "/en/jobs/r53804/engineer/"
    body = ("<meta property='article:published_time' content='2026-12-16T00:00:00Z'>"
            "<h1>Engineer</h1><ul><li><span>Location<!-- -->:</span>Tarrytown</li>"
            "<li>Req ID: R53804</li><li>Contract: Full time</li></ul>"
            f"<a href='https://regeneron.wd1.myworkdayjobs.com/en-US/Careers/job/NY/Engineer_{linked}/apply'>Apply</a>"
            "<h2>The role</h2><div>" + "Design testing systems. " * 30 + "</div><h2>Similar roles</h2>")
    data = {base + "/robots.txt": "", base + "/en/jobs/": f'<a href="{path}">Engineer</a>',
            base + path: body}
    ctx = FetchContext(get_json=None, get_text=lambda url, **kw: (200, data[url]),
                       options={"page_cache": js._DictCache(uuid4().hex)})
    rows = list(registry.get(ep.vendor).list_jobs(ep, ctx))
    assert ctx.listing_truncated
    if linked == "R53805":
        assert not rows
    else:
        row, = rows
        assert row.title == "Engineer" and row.source_job_id == linked
        assert row.location == "Tarrytown" and row.posted_at.startswith("2026-12-16")
        assert "Similar roles" not in row.description and "testing systems" in row.description
