"""Descriptions the crawler stored short (2026-12-11): UKG kept the listing's
~800-character summary, and Phenom pages that carry the job only in Phenom's
own embedded data were recorded as misses and retried forever."""
import json

import mongomock

from services.ats_providers.base import Endpoint, RawJob
from services.ats_providers.enterprise import PhenomProvider, phenom_page_body
from services.ats_providers.payroll import UkgProvider, ukg_opportunity

_BODY = "Lead the regional team. You will own scheduling, budgets and hiring. " * 20


class _Ctx:
    def __init__(self, pages):
        self.pages = pages
        self.asked = []
        self.cutoff_iso = None

    def should_stop(self):
        return False

    def log(self, *a, **k):
        pass

    def get_text(self, url, params=None, timeout=None, vendor=""):
        self.asked.append(url)
        page = self.pages.get(url)
        return (200, page) if page is not None else (404, "")


# --- UKG ------------------------------------------------------------------

_BOARD = "https://recruiting.ultipro.com/ROP1001ROPER/JobBoard/cf088029-453b-46f8-bcab-46ffb10fdf54"
_PAGE = _BOARD + "/OpportunityDetail?opportunityId=786b191c"


def _ukg_page(description):
    obj = {"Id": "786b191c", "Title": "Manager", "Description": description,
           "PostedDate": "2026-11-20T15:16:16.3Z"}
    return ("<html><script>var x = 1; US.Opportunity.CandidateOpportunityDetail("
            + json.dumps(obj) + ");</script></html>")


def test_ukg_reads_the_whole_description_from_the_posting_page():
    job = UkgProvider()._to_raw(_BOARD, {"Id": "786b191c", "Title": "Manager",
                                         "BriefDescription": _BODY[:800]})
    assert job.detail_url == job.apply_url == _PAGE
    ctx = _Ctx({_PAGE: _ukg_page("<p>%s</p>" % _BODY)})
    got = UkgProvider().fetch_detail(Endpoint(vendor="ukg", tenant="ROP1001ROPER"), job, ctx)
    assert got.description.startswith("Lead the regional team") and len(got.description) > 1000
    assert got.posted_at.startswith("2026-11-20")


def test_ukg_detail_only_asks_a_ukg_posting_page():
    ctx = _Ctx({})
    for url in ("https://example.com/OpportunityDetail?opportunityId=1",
                "http://recruiting.ultipro.com/X/JobBoard/y/OpportunityDetail?opportunityId=1",
                "https://recruiting.ultipro.com/X/JobBoard/y"):
        job = RawJob(source_job_id="1", title="t", apply_url=url, detail_url=url)
        assert UkgProvider().fetch_detail(Endpoint(vendor="ukg", tenant="X"), job, ctx) is None
    assert ctx.asked == []


def test_ukg_page_without_the_object_is_a_miss_not_a_crash():
    assert ukg_opportunity("<html>CandidateOpportunityDetail(oops</html>") == {}
    job = RawJob(source_job_id="1", title="t", apply_url=_PAGE, detail_url=_PAGE)
    assert UkgProvider().fetch_detail(Endpoint(vendor="ukg", tenant="X"), job,
                                      _Ctx({_PAGE: "<html></html>"})) is None


# --- Phenom ---------------------------------------------------------------

def _ddo(description):
    ddo = {"jobDetail": {"data": {"job": {"title": "Shift Supervisor", "jobId": "R1",
                                          "description": "<p>%s</p>" % description,
                                          "postedDate": "2026-12-01T00:00:00.000+0000"}}}}
    return "<script>phApp.ddo = %s; phApp.other = 1;</script>" % json.dumps(ddo)


def _ld(description):
    return ('<script type="application/ld+json">%s</script>'
            % json.dumps({"@type": "JobPosting", "title": "Shift Supervisor",
                          "description": description, "datePosted": "2026-12-02"}))


def test_phenom_page_with_only_embedded_data_is_read():
    text, posted = phenom_page_body("<html>%s</html>" % _ddo(_BODY))
    assert text.startswith("Lead the regional team") and posted.startswith("2026-12-01")


def test_phenom_jobposting_wins_unless_it_is_hollow():
    assert phenom_page_body(_ld(_BODY) + _ddo("x " * 300))[0].startswith("Lead the regional")
    assert phenom_page_body(_ld("None") + _ddo(_BODY))[0].startswith("Lead the regional")


def test_phenom_jobposting_with_raw_line_breaks_parses():
    page = _ld(_BODY).replace("hiring. ", "hiring.\n", 1)
    assert phenom_page_body(page)[0].startswith("Lead the regional team")


def test_phenom_detail_falls_back_to_the_short_path_and_the_embedded_job():
    long_url = "https://jobs.trinity-health.org/us/en/job/R1/Shift-Supervisor"
    ctx = _Ctx({"https://jobs.trinity-health.org/job/R1": "<html>%s</html>" % _ddo(_BODY)})
    job = RawJob(source_job_id="R1", title="Shift Supervisor", apply_url=long_url,
                 detail_url=long_url)
    got = PhenomProvider().fetch_detail(
        Endpoint(vendor="phenom", tenant="trinityhealth", host="jobs.trinity-health.org"), job, ctx)
    assert got.description.startswith("Lead the regional team")
    assert ctx.asked == [long_url, "https://jobs.trinity-health.org/job/R1"]


def test_both_routes_bumped_their_revision_so_old_misses_are_asked_again():
    assert PhenomProvider.detail_revision >= 2 and UkgProvider.detail_revision >= 2
    assert UkgProvider.has_detail and UkgProvider.detail_is_apply_url


# --- the one-time repair ---------------------------------------------------

def _load_mark():
    import importlib.util
    from pathlib import Path
    spec = importlib.util.spec_from_file_location(
        "mark_short_bodies_owed",
        Path(__file__).resolve().parents[1] / "scripts" / "mark_short_bodies_owed.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_mark_short_bodies_owed_dry_runs_then_marks_only_short_open_rows():
    mark = _load_mark()
    db = mongomock.MongoClient()["aspirely_db"]
    db["job_postings"].insert_many([
        {"_id": 1, "status": "active", "ats": "ukg", "tenant": "a", "body_state": "full",
         "description_chars": 800, "detail_misses": 2},
        {"_id": 2, "status": "active", "ats": "ukg", "tenant": "a", "description_chars": 640},
        {"_id": 3, "status": "active", "ats": "ukg", "tenant": "a", "body_state": "full",
         "description_chars": 6000},
        {"_id": 4, "status": "closed", "ats": "ukg", "tenant": "a", "body_state": "full",
         "description_chars": 500},
        {"_id": 5, "status": "active", "ats": "paylocity", "tenant": "b", "body_state": "full",
         "description_chars": 300},
    ])
    dry = mark.run(db, "ukg", apply=False)
    assert (dry["selected"], dry["changed"]) == (2, 0)
    assert db["job_postings"].find_one({"_id": 1})["body_state"] == "full"
    done = mark.run(db, "ukg", apply=True)
    assert done["changed"] == 2
    assert {d["_id"] for d in db["job_postings"].find({"body_state": "teaser"})} == {1, 2}
    assert "detail_misses" not in db["job_postings"].find_one({"_id": 1})


def test_mark_short_bodies_owed_refuses_a_vendor_with_no_route():
    mark = _load_mark()
    assert mark.vendor_with_route("lever") == ""
    assert mark.vendor_with_route("UKG") == "ukg"
    assert mark.main(["--vendor", "lever"]) == 2


def test_phenom_410_is_final_so_a_closed_job_reads_as_gone():
    long_url = "https://jobs.cvshealth.com/us/en/job/R9/Pharmacy-Intern"

    class _Gone(_Ctx):
        def get_text(self, url, params=None, timeout=None, vendor=""):
            self.asked.append(url)
            # Long form: 410. Short form would redirect home with a 200.
            return (410, "<html>gone</html>") if "/us/en/" in url else (200, "<html>home</html>")

    ctx = _Gone({})
    job = RawJob(source_job_id="R9", title="Pharmacy Intern", apply_url=long_url, detail_url=long_url)
    got = PhenomProvider().fetch_detail(
        Endpoint(vendor="phenom", tenant="cvshealth", host="jobs.cvshealth.com"), job, ctx)
    assert got is None and ctx.asked == [long_url]


def test_phenom_404_on_the_long_form_still_asks_the_short_form():
    long_url = "https://careers.davita.com/us/en/job/R1/Social-Worker"
    short = "https://careers.davita.com/job/R1"
    ctx = _Ctx({short: "<html>%s</html>" % _ddo(_BODY)})
    job = RawJob(source_job_id="R1", title="Social Worker", apply_url=long_url, detail_url=long_url)
    got = PhenomProvider().fetch_detail(
        Endpoint(vendor="phenom", tenant="davita", host="careers.davita.com"), job, ctx)
    assert got.description.startswith("Lead the regional team") and ctx.asked == [long_url, short]
