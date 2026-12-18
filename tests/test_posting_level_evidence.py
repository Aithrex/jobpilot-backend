"""Employer evidence can improve a listing without turning it into a full JD."""
from datetime import datetime, timezone

import mongomock
import pytest

from services import inventory_feed as feed, job_inventory_service as inv
from services import posting_level_evidence as evidence


NOW = datetime(2026, 12, 17, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def isolated_postings(monkeypatch):
    coll = mongomock.MongoClient().test.job_postings
    monkeypatch.setattr(inv, "_postings", lambda: coll)


def listing(board, rid, title, url):
    return dict(source="career-pages", source_job_id=f"{board}:{rid}", title=title,
                url="https://" + url, company="Employer", tenant=board, body_state="teaser")


MS = listing("eightfold-microsoft", "231", "Software Engineer - Red Team",
             "apply.careers.microsoft.com/careers/job/231?domain=microsoft.com")
IC2 = "Software Engineering IC2 - The typical base pay range for this role is USD $85,400."
LUX = listing("careers_page-luxoft-com", "java-2", "Java Software Developer",
              "career.luxoft.com/jobs/java-2")
ONE = "Req. VR-123456 Project description Requires a bachelor's degree and 1 year of experience."
ICIMS = listing("icims-careers-steampunk", "123", "Salesforce Application Developer",
                "careers-steampunk.icims.com/jobs/123/salesforce-application-developer/job")
SF = "Qualifications Bachelor's degree. 2+ years of experience with Salesforce development. 4+ years of experience. Preferred: 10 years."
ASML = listing("job_sitemap-asml", "J-123", "Principle Software Engineer",
               "www.asml.com/en/careers/find-your-job/principle-software-engineer-j123")
AXQ = listing("careers_page-axqcap-com", "123-html", "Quantitative Developer Beijing",
              "axqcap.com/careers/123.html")
ORACLE = listing("oracle_orc-eeho-cx_1", "321", "Data Systems Software Engineer - Fresh Graduated",
                 "eeho.fa.us2.oraclecloud.com/hcmUI/CandidateExperience/en/sites/CX_1/job/321")
DEEL = listing("careers_page-deel-com", "aaaa", "Backend Engineer",
               "jobs.deel.com/deel/job-details/aaaa/application")


@pytest.mark.parametrize("raw,text,band,years", [
    (MS, IC2, "entry", None),
    (ORACLE, "Write code and fix bugs.", "entry", None),
    (ASML, "Work experience 10-15 years Technical field Software", "staff", 10),
    (AXQ, "欢迎应届毕业生及处于职业早期的候选人申请，相关行业经验为加分项", "entry", None),
    (ICIMS, SF, "mid", 4),
    (dict(ICIMS, title="Drupal Developer"), "Qualifications 3+ years of experience with software development. 2+ years of experience developing in Drupal.", "mid", 3),
    (dict(ICIMS, title="Mulesoft Developer"), "Qualifications BS in IT OR BS and 2 years related IT experience. 3 Years of Experience with the Mulesoft platform", "mid", 3),
    (dict(ICIMS, title="Full Stack Developer"), "Qualifications Bachelor's Degree and 5 years of relevant experience", "senior", 5),
    (DEEL, "At least 4 years of experience as a Software Engineer.", "mid", 4),
    (DEEL, "At least 5+ years of experience shipping production systems in TypeScript. "
     "Ship often instead of one large release.", "senior", 5),
    (LUX, ONE, "entry", 1),
])
def test_source_qualified_evidence(raw, text, band, years):
    doc = inv.normalize_posting(dict(raw, description=text))
    reading = doc["level_evidence"]
    assert (reading["level"], reading["years"]) == (band, years)
    assert reading["quote"] and reading["content_hash"] == doc["content_hash"]
    assert doc["seniority"] == doc["tech"]["seniority"] == band
    if years:
        assert doc["tech"]["required_years_min"] == years


@pytest.mark.parametrize("raw,text", [
    (MS, IC2 + " Software Engineering IC3 - The typical base pay range for this role"),
    (MS, "You will mentor Software Engineering IC2 employees."),
    (dict(MS, url="https://example.org/careers/job/231"), IC2),
    (dict(MS, source_job_id="eightfold-other:231"), IC2),
    (dict(MS, title="Senior Software Engineer"), IC2),
    (ASML, "Work experience 4-9 years Technical field Software"),
    (ASML, "Work experience 0-1 year Technical field Physics"),
    (ICIMS, SF + " Or an equivalent combination of education and experience"),
    (ICIMS, "Qualifications 2+ years of experience with Salesforce development. Preferred: 4+ years of experience."),
    (ICIMS, "Qualifications 8+ years of experience, or an equivalent combination of education and experience."),
    (DEEL, "Preferred: at least 4 years of experience as a Software Engineer"),
    (LUX, ONE + " Req. VR-444444"),
    (dict(ORACLE, title="Software Engineer"), "Work with fresh graduates."),
])
def test_abstains(raw, text):
    assert not inv.normalize_posting(dict(raw, description=text)).get("level_evidence")


def test_backfill_is_bound_to_the_reviewed_posting():
    coll = inv._postings()
    doc = inv.upsert_posting(LUX, now=NOW)
    where = {"job_id": doc["job_id"]}
    before = coll.find_one(where)
    query, fields = evidence.plan(before, ONE, NOW)
    assert coll.find_one(where) == before
    assert "requirements" not in fields and "expire_at" in fields
    coll.update_one(where, {"$set": {"pinned": True}})
    assert not coll.update_one(query, {"$set": fields}).matched_count
    query, fields = evidence.plan(coll.find_one(where), ONE, NOW)
    assert "expire_at" not in fields
    assert coll.update_one(query, {"$set": fields}).modified_count == 1
    assert not coll.update_one(query, {"$set": fields}).matched_count
    inv.upsert_posting(LUX, now=NOW)
    d = coll.find_one(where)
    assert d["seniority"] == "entry" and d["body_state"] == "teaser"
    assert not d.get("requirements") and not feed.has_read_description(d)
    assert not evidence.plan(d, ONE, NOW)
    assert feed._row_from_posting(d, tz_offset=0)["_req_key"].endswith("VR-123456")
    inv.upsert_posting(dict(LUX, description="Changed requirements", body_state="full"), now=NOW)
    changed = coll.find_one(where)
    assert changed["seniority"] == "unknown" and not changed.get("level_evidence")


def test_teaser_parse_cannot_spread_a_level_to_a_different_req():
    raw = dict(ICIMS, description="We need Salesforce developers.")
    first = inv.upsert_posting(raw, now=NOW)
    coll = inv._postings()
    key = {"job_id": first["job_id"]}
    assert inv.mark_requirements_parsed(raw["source"], raw["source_job_id"], first["content_hash"], {"job_level": None}, now=NOW)
    d = coll.find_one(key)
    assert not evidence.plan(dict(d, status="closed"), SF, NOW)
    assert not evidence.plan(dict(d, title_raw="Other"), SF, NOW)
    query, fields = evidence.plan(d, SF, NOW)
    assert coll.update_one(query, {"$set": fields}).modified_count
    assert inv.find_parsed_requirements(first["content_hash"]) is None
    assert inv.mark_requirements_parsed(raw["source"], raw["source_job_id"], first["content_hash"], {"job_level": None}, now=NOW)
    updated = coll.find_one(key)
    assert updated["requirements"]["job_level"] == "mid"
    assert updated["requirements"]["jd"]["experience"]["min_years"] == 4


def test_asml_job_metadata_comes_from_the_same_verified_workday_record():
    import json
    from services.ats_providers.employer_job_pages import _asml
    job = {"id": "J-210", "status": "Open", "source": "workday",
           "applyUrl": "https://asml.wd3.myworkdayjobs.com/ASMLEXT1/job/Korea/Dev_J-210",
           "experienceLevel": ["10-15 years"], "technicalField": ["Software"],
           "descriptionExternal": "Our full description."}
    html = '<script id="__NEXT_DATA__">' + json.dumps({"props": {"pageProps": {"jobData": job}}})
    body = _asml(html)["description"]
    assert "Work experience 10-15 years" in body and "Technical field Software" in body


def test_icims_reads_required_section_even_if_json_ld_is_only_an_overview():
    from services.ats_providers.icims import IcimsProvider
    body = "<div class='iCIMS_JobContent'>" + "Write software. " * 30 + "</div>"
    body += "<div class='iCIMS_JobContent'><h2>Qualifications</h2>" + SF + "</div>"
    assert "4+ years" in IcimsProvider._body_text(body)


def test_own_site_public_detail_links():
    from services.ats_providers.own_site import _detail_page_url
    landing = "https://www.deel.com/careers/position/?ashby_jid=aaaa"
    assert _detail_page_url(landing, DEEL["url"]) == DEEL["url"]
    assert _detail_page_url(landing, "https://unrelated.test/job") == landing
    assert _detail_page_url(landing, DEEL["url"].replace("aaaa", "bbbb")) == landing
    assert _detail_page_url("https://axqcap.com/careers/123.html", "") == "https://www.axqcap.com/careers/123.html"


def test_changed_url_does_not_reuse_an_old_postings_level():
    raw = dict(ICIMS, description="We need Salesforce developers.")
    first = inv.upsert_posting(raw, now=NOW)
    coll = inv._postings()
    key = {"job_id": first["job_id"]}
    assert inv.mark_requirements_parsed(raw["source"], raw["source_job_id"], first["content_hash"],
                                        {"job_level": None}, now=NOW)
    query, fields = evidence.plan(coll.find_one(key), SF, NOW)
    assert coll.update_one(query, {"$set": fields}).modified_count
    changed = inv.upsert_posting(dict(raw, url=raw["url"].replace("/123/", "/456/")), now=NOW)
    assert changed["needs_parse"]
    doc = coll.find_one(key)
    assert not doc.get("level_evidence") and not doc.get("requirements")
    assert doc["seniority"] == "unknown"


def test_steampunk_qualifications_override_only_the_degree_alternative():
    body = ("Qualifications BS in IT OR BS and 2 years related IT experience. "
            "3 Years of Experience with the Mulesoft platform.")
    raw = dict(ICIMS, title="Mulesoft Developer", description=body, body_state="full")
    first = inv.upsert_posting(raw, now=NOW)
    assert inv.mark_requirements_parsed(raw["source"], raw["source_job_id"], first["content_hash"],
                                        {"job_level": "entry", "required_years": 2}, now=NOW)
    doc = inv._postings().find_one({"job_id": first["job_id"]})
    assert doc["seniority"] == doc["requirements"]["job_level"] == "mid"
    assert doc["requirements"]["required_years"] == 3


def test_concurrent_level_update_wins():
    first = inv.upsert_posting(LUX, now=NOW)
    coll = inv._postings()
    key = {"job_id": first["job_id"]}
    where, fields = evidence.plan(coll.find_one(key), ONE, NOW)
    coll.update_one(key, {"$set": {"seniority": "mid"}})
    assert not coll.update_one(where, {"$set": fields}).matched_count


def test_board_id_must_match_the_detail_url():
    doc = inv.normalize_posting(dict(MS, url=MS["url"].replace("231", "232"), description=IC2))
    assert not doc.get("level_evidence")
