"""What each researched lead becomes, and why. Hand-maintained; reviewed.

`direct_employer_leads.LEADS` holds what the 2026-10-21 research FOUND. This
file holds what we DO about it, one entry per eligible direct employer plus the
owner's top-employer list. `scripts/onboard_researched_companies.py` turns the
two into exactly one outcome per company:

    existing_covered            a crawlable row was already in the repo
    existing_unhealthy_or_moved a row exists but its board no longer answers
    new_validated               row added on an existing provider, validated live
    excluded                    staffing / consultancy / intermediary (no crawl)
    review                      mixed business or unresolved identity (no crawl)
    blocked                     endpoint known, live validation did not succeed
    unsupported                 no provider can read the surface (named)
    pending                     identity / provider evidence missing; never guessed

`plan` values in this file:

    "existing"     the row was in the repo before 2026-10-21 (do not add again)
    "added"        this change added the row (requires a recorded validation)
    "candidate"    exact endpoint known; not added (validation failed/blocked)
    "unsupported"  `provider_needed` names the missing provider (or `reason`)
    "pending"      `reason` says what evidence is missing

An endpoint is the EXACT identity the provider is called with: vendor, tenant
(case preserved), site (Workday site / ORC siteNumber / UKG board / Greenhouse
region), host and extra. Nothing here is a guessed slug: each one came from an
official link/embed chain or employer-hosted configuration recorded in the
research evidence, or from a live fetch named in `ownership`.

Rows that are "added" live in the catalog/seed table named by `where`, which is
exactly what `services/ingest_runner` on the Oracle box reads (see the script's
docstring for the path). This file is not a registry; it does not feed the
crawler.
"""
from __future__ import annotations

from typing import Any, Dict

RESEARCH_DATE = "2026-10-21"


def _ep(vendor: str, tenant: str, *, site: str = "", host: str = "",
        **extra: Any) -> Dict[str, Any]:
    return {"vendor": vendor, "tenant": tenant, "site": site, "host": host,
            "extra": dict(extra)}


# ---------------------------------------------------------------------------
# The 82 eligible direct employers from the 174 leads
# ---------------------------------------------------------------------------
LEAD_PLAN: Dict[str, Dict[str, Any]] = {
    # --- Greenhouse --------------------------------------------------------
    "Ascent Developer Solutions": dict(
        domain="ascentds.com", state="CHAIN", plan="added",
        endpoint=_ep("greenhouse", "ascentds"), where="career_pages_catalog",
        industry="fintech"),
    "Clear Street": dict(
        domain="clearstreet.io", state="CONFIG", plan="added",
        endpoint=_ep("greenhouse", "clearstreet"), where="career_pages_catalog",
        industry="fintech",
        note="Official /_nuxt/ module fetches boards-api.greenhouse.io/v1/boards/clearstreet."),
    "Hover": dict(
        domain="hover.to", state="CONFIG", plan="added",
        endpoint=_ep("greenhouse", "hover"), where="career_pages_catalog",
        industry="tech",
        note="Official job-post module inserts embed/job_board/js?for=hover. Its careers "
             "page also renders a static 'No jobs found' template next to real jobs; "
             "that template is not a zero."),
    "Re:Build": dict(
        domain="rebuildmanufacturing.com", state="CHAIN", plan="added",
        endpoint=_ep("greenhouse", "rebuildmanufacturing"),
        where="career_pages_catalog", industry="manufacturing_automotive"),
    "Cognite": dict(
        domain="cognite.com", state="CHAIN", plan="added",
        endpoint=_ep("greenhouse", "cognite", site="eu"), where="seed",
        industry="tech",
        note="EU Greenhouse region (job-boards.eu.greenhouse.io/cognite). Read "
             "through the region-aware Greenhouse provider; never the US API."),
    # --- Ashby (tenant case preserved as the employer links it) -----------
    "Chalk": dict(domain="chalk.ai", state="CHAIN", plan="added",
                  endpoint=_ep("ashby", "chalk"), where="career_pages_catalog",
                  industry="tech"),
    "ClarityPay": dict(domain="claritypay.com", state="CHAIN", plan="added",
                       endpoint=_ep("ashby", "claritypay"),
                       where="career_pages_catalog", industry="fintech"),
    "Fluidstack": dict(domain="fluidstack.io", state="CHAIN", plan="added",
                       endpoint=_ep("ashby", "fluidstack"),
                       where="career_pages_catalog", industry="tech"),
    "HavocAI": dict(domain="havocai.com", state="CHAIN", plan="added",
                    endpoint=_ep("ashby", "havocai"), where="career_pages_catalog",
                    industry="aerospace_defense"),
    "Northwood": dict(domain="northwoodspace.io", state="CHAIN", plan="added",
                      endpoint=_ep("ashby", "NorthwoodSpace"),
                      where="career_pages_catalog", industry="aerospace_defense",
                      note="Board carries a 'General Application' posting; it is "
                           "counted as non-requisition, not as a role."),
    "Quantcast": dict(domain="quantcast.com", state="CHAIN", plan="added",
                      endpoint=_ep("ashby", "quantcast"),
                      where="career_pages_catalog", industry="tech",
                      note="Official /careers/proxy JSON names Ashby/quantcast; the "
                           "careers page's static 'No jobs found' template is not a zero."),
    "Quindar": dict(domain="quindar.space", state="CONFIG", plan="added",
                    endpoint=_ep("ashby", "quindar"), where="career_pages_catalog",
                    industry="aerospace_defense",
                    note="`${job.id}` in the official config is a template "
                         "placeholder, not a job id."),
    "Rhoda AI": dict(domain="rhoda.ai", state="CHAIN", plan="added",
                     endpoint=_ep("ashby", "rhoda-ai"), where="career_pages_catalog",
                     industry="tech"),
    "Unison": dict(domain="unisonglobal.com", state="CHAIN", plan="added",
                   endpoint=_ep("ashby", "unison-software"),
                   where="career_pages_catalog", industry="tech"),
    "WisdomAI": dict(domain="wisdom.ai", state="CHAIN", plan="added",
                     endpoint=_ep("ashby", "Wisdom-AI"), where="career_pages_catalog",
                     industry="tech"),
    # --- Lever / Workable / SmartRecruiters --------------------------------
    "FieldAI": dict(domain="fieldai.com", state="CONFIG", plan="existing",
                    endpoint=_ep("lever", "field-ai"), where="career_pages_catalog",
                    note="Already in CAREER_PAGES_CATALOG as 'Field AI' (the "
                         "exact-name miss was a spelling difference)."),
    "Flexcompute": dict(domain="flexcompute.com", state="CHAIN", plan="added",
                        endpoint=_ep("workable", "flexcompute"),
                        where="career_pages_catalog", industry="tech"),
    "Trexquant Investment LP": dict(
        domain="trexquant.com", state="CONFIG", plan="added",
        endpoint=_ep("workable", "trexquant"), where="career_pages_catalog",
        industry="fintech",
        note="Workable widget repeats one shortcode per location (50 rows, 34 "
             "distinct ids on 2026-10-21); requisitions are counted by id."),
    "Intuitive": dict(domain="intuitive.com", state="CHAIN", plan="added",
                      endpoint=_ep("smartrecruiters", "Intuitive"),
                      where="career_pages_catalog", industry="healthtech",
                      note="The separate SmartRecruiters talent-community link is "
                           "not a source."),
    "Spring Venture Group": dict(
        domain="springventuregroup.com", state="CHAIN", plan="added",
        endpoint=_ep("smartrecruiters", "SpringVentureGroup1"),
        where="career_pages_catalog", industry="insurance",
        note="Talent-community link excluded; only requisitions are counted."),
    # --- Workday (tenant, wdN pod, site case as linked) --------------------
    "NCR Voyix": dict(domain="ncrvoyix.com", state="CHAIN", plan="added",
                      endpoint=_ep("workday", "ncr", site="ext_us", wd_host="wd1"),
                      where="workday_tenant_catalog", industry="tech",
                      note="Official page links ext_us, ext_non_us and ext_apac; "
                           "ext_us is the US board."),
    "Vantor": dict(domain="vantor.com", state="CHAIN", plan="added",
                   endpoint=_ep("workday", "maxar", site="Vantor", wd_host="wd1"),
                   where="workday_tenant_catalog", industry="aerospace_defense",
                   note="Maxar's tenant, Vantor's site: attributed to Vantor only."),
    "Vertex Pharmaceuticals": dict(
        domain="vrtx.com", state="CHAIN", plan="added",
        endpoint=_ep("workday", "vrtx", site="vertex_careers", wd_host="wd501"),
        where="workday_tenant_catalog", industry="pharma"),
    "OPENLANE": dict(domain="openlane.com", state="CHAIN", plan="added",
                     endpoint=_ep("workday", "openlane", site="OPENLANE_Careers",
                                  wd_host="wd115"),
                     where="workday_tenant_catalog", industry="manufacturing_automotive",
                     note="The linked URL carries q=Onsite/Field Operations; that "
                          "sample filter is NOT part of the source."),
    "SEI": dict(domain="seic.com", state="CHAIN", plan="added",
                endpoint=_ep("workday", "seic", site="SEI_Global_Services",
                             wd_host="wd1"),
                where="workday_tenant_catalog", industry="fintech"),
    "Swift": dict(domain="swift.com", state="CHAIN", plan="added",
                  endpoint=_ep("workday", "swift", site="Join-Swift", wd_host="wd3"),
                  where="workday_tenant_catalog", industry="fintech"),
    "The Home Depot": dict(
        domain="homedepot.com", state="CHAIN", plan="added",
        endpoint=_ep("workday", "homedepot", site="CareerDepot", wd_host="wd5"),
        where="workday_tenant_catalog", industry="ecommerce_retail",
        note="CareerDepot is the corporate/salaried board proven by Req185723's "
             "Apply link. Hourly in-store roles use BrassRing and the associate "
             "site is internal; neither is this source."),
    # --- Oracle Recruiting Cloud -------------------------------------------
    "Honeywell Technologies": dict(
        domain="honeywell.com", state="CHAIN", plan="existing",
        endpoint=_ep("oracle_orc", "ibqbjb", site="CX_1",
                     host="ibqbjb.fa.ocs.oraclecloud.com"),
        where="seed", industry="manufacturing_automotive",
        note="The official link names site 'Honeywell' on pod ibqbjb; the "
             "existing CX_1 seed on the same pod serves the SAME requisitions "
             "(first 50 ids identical on 2026-10-21, 1,288 reported). Not added "
             "twice: a second site would duplicate every Honeywell posting."),
    "Howmet Aerospace": dict(
        domain="howmet.com", state="CHAIN", plan="added",
        endpoint=_ep("oracle_orc", "fa-exty-saasfaprod1", site="CX_1",
                     host="fa-exty-saasfaprod1.fa.ocs.oraclecloud.com"),
        where="seed", industry="aerospace_defense"),
    "The Depository Trust & Clearing Corporation (DTCC)": dict(
        domain="dtcc.com", state="CHAIN", plan="added",
        endpoint=_ep("oracle_orc", "ebxr", site="CX_1",
                     host="ebxr.fa.us2.oraclecloud.com"),
        where="seed", industry="fintech",
        note="The official link carries a category facet; the source is the "
             "whole CX_1 site (all categories)."),
    "Verint": dict(domain="verint.com", state="CHAIN", plan="added",
                   endpoint=_ep("oracle_orc", "fa-epcb-saasfaprod1", site="CX",
                                host="fa-epcb-saasfaprod1.fa.ocs.oraclecloud.com"),
                   where="seed", industry="tech"),
    # --- iCIMS / Jibe ------------------------------------------------------
    "Applied Systems": dict(
        domain="appliedsystems.com", state="CHAIN", plan="added",
        endpoint=_ep("icims", "globalcareers-appliedsystems",
                     host="globalcareers-appliedsystems.icims.com"),
        where="seed", industry="tech"),
    "Delta Electronics Americas": dict(
        domain="delta-americas.com", state="CHAIN", plan="added",
        endpoint=_ep("icims", "careers-delta-americas",
                     host="careers-delta-americas.icims.com"),
        where="seed", industry="manufacturing_automotive"),
    "EchoStar Corporation": dict(
        domain="echostar.com", state="CHAIN", plan="added",
        endpoint=_ep("radancy", "echostar", host="jobs.echostar.com"),
        where="seed", industry="tech",
        note="jobs.echostar.com is an iCIMS Jibe front end (canonical "
             "dish.jibeapply.com). Its public /api/jobs is the contract the "
             "`radancy` provider already reads for AMD and Rivian."),
    "First Citizens Bank": dict(
        domain="firstcitizens.com", state="FRONTEND", plan="added",
        endpoint=_ep("radancy", "firstcitizens", host="jobs.firstcitizens.com"),
        where="seed", industry="banking",
        note="iCIMS-branded Jibe front end; listing verified through /api/jobs."),
    "ICE": dict(
        domain="ice.com", state="FRONTEND", plan="added",
        endpoint=_ep("radancy", "ice", host="careers.ice.com"),
        where="seed", industry="fintech",
        note="iCIMS-branded Jibe front end; listing verified through /api/jobs."),
    # --- Taleo / Jobvite / UKG / JazzHR / ADP WFN ---------------------------
    "AAR": dict(domain="aarcorp.com", state="CHAIN", plan="existing",
                endpoint=_ep("taleo", "aarcorp", host="aarcorp.taleo.net"),
                where="seed",
                note="Taleo seed already present (career section 2 is the "
                     "portal the provider discovers)."),
    "Uplight": dict(domain="uplight.com", state="CHAIN", plan="added",
                    endpoint=_ep("jobvite", "uplight"), where="seed",
                    industry="energy",
                    note="General Application posting is not a requisition."),
    "Schurz Communications": dict(
        domain="schurz.com", state="CHAIN", plan="added",
        endpoint=_ep("ukg", "SCH1012SHRZ",
                     site="813f24f9-0154-46d6-bbb4-966dd708b1ff",
                     host="recruiting.ultipro.com"),
        where="seed", industry="media",
        note="The official link recruiting.ultipro.com/SCH1012SHRZ/ redirects "
             "to JobBoard/813f24f9-... (observed 2026-10-21); the GUID is from "
             "that redirect, not guessed."),
    "Troon": dict(domain="troon.com", state="CHAIN", plan="added",
                  endpoint=_ep("ukg", "TRO1001TROO",
                               site="2b13054b-60bb-410d-9136-e52c1c7d9720",
                               host="recruiting2.ultipro.com"),
                  where="seed", industry="hospitality"),
    "SoftWriters": {'domain': 'softwriters.com',
     'state': 'CHAIN',
     'plan': 'unsupported',
     'endpoint': {'vendor': 'ukg',
                  'tenant': 'ROP1001ROPER',
                  'site': 'cf088029-453b-46f8-bcab-46ffb10fdf54',
                  'host': 'recruiting.ultipro.com',
                  'extra': {}},
     'shared_board': {'parent': 'Roper Technologies',
                      'entity': 'SoftWriters',
                      'provider_entity_filter': False},
     'reason': 'shared Roper UKG board; the UKG provider cannot filter to the hiring entity, and '
               'importing every Roper job as SoftWriters is wrong',
     'note': '2026-11-05: official page still links Roper shared UKG board. '
             'recruiting.ultipro.com robots disallows the linked OpportunityDetail; no probe '
             'beyond robots, no unfiltered source added.',
     'checked_at': '2026-11-05T22:42:52.184011Z',
     'evidence_url': 'https://softwriters.com/career-opportunities',
     'observation_outcome': 'robots_refusal'},
    "Productive Playhouse": dict(
        domain="productiveplayhouse.com", state="CHAIN", plan="added",
        endpoint=_ep("jazzhr", "productiveplayhouse",
                     host="productiveplayhouse.applytojob.com"),
        where="seed", industry="tech"),
    "Texas Windstorm Insurance Association": dict(
        domain="twia.org", state="CHAIN", plan="added",
        endpoint=_ep("adp_wfn", "5a22940c-3629-44d9-813a-0ccee8ac9aac",
                     site="19000101_000001", host="workforcenow.adp.com"),
        where="seed", industry="insurance"),
    # --- SAP SuccessFactors RMK (employer-hosted) ---------------------------
    "Celestica": dict(domain="celestica.com", state="FRONTEND", plan="added",
                      endpoint=_ep("successfactors", "celestica",
                                   host="careers.celestica.com"),
                      where="seed", industry="manufacturing_automotive"),
    "Nomura": dict(domain="nomura.com", state="FRONTEND", plan="added",
                   endpoint=_ep("successfactors", "nomura",
                                host="careers.nomura.com"),
                   where="seed", industry="banking",
                   note="Americas channel only; early careers on Tal.net is a "
                        "separate channel and is not this source."),
    "PSEG Long Island LLC": dict(
        domain="psegliny.com", state="FRONTEND", plan="added",
        endpoint=_ep("successfactors", "psegliny", host="jobs.psegliny.com"),
        where="seed", industry="energy"),
    "Schaeffler": dict(domain="schaeffler.com", state="FRONTEND", plan="added",
                       endpoint=_ep("successfactors", "schaeffler",
                                    host="jobs.schaeffler.com"),
                       where="seed", industry="manufacturing_automotive"),
    "The Lubrizol Corporation": dict(
        domain="lubrizol.com", state="FRONTEND", plan="added",
        endpoint=_ep("successfactors", "lubrizol", host="jobs.lubrizol.com"),
        where="seed", industry="manufacturing_automotive"),
    "Ventura Foods": dict(domain="venturafoods.com", state="FRONTEND",
                          plan="added",
                          endpoint=_ep("successfactors", "venturafoods",
                                       host="jobs.venturafoods.com"),
                          where="seed", industry="other"),
    # --- Phenom / Radancy TalentBrew / Amazon -------------------------------
    "Acrisure": dict(domain="acrisure.com", state="FRONTEND", plan="added",
                     endpoint=_ep("phenom", "acrisure", host="careers.acrisure.com"),
                     where="seed", industry="insurance"),
    "BAE Systems, Inc.": dict(
        domain="baesystems.com", state="FRONTEND", plan="added",
        endpoint=_ep("phenom", "baesystems", host="jobs.baesystems.com"),
        where="seed", industry="aerospace_defense",
        note="A Taleo seed `baesystems` already exists; health is checked "
             "separately and it is not this US Phenom front end."),
    "SolutionHealth": dict(
        domain="solutionhealth.org", state="FRONTEND", plan="added",
        endpoint=_ep("radancy_talentbrew", "47438", host="careers.solutionhealth.org"),
        where="seed", industry="healthcare", career_url="https://careers.solutionhealth.org/",
        checked_at="2026-11-05T23:24:09Z", evidence_url="https://careers.solutionhealth.org/",
        note="2026-11-05: provider validated 15/510 advertised rows; public HTML only, explicitly truncated."),
    "Amazon Web Services (AWS)": dict(
        domain="amazon.com", state="FRONTEND", plan="existing",
        endpoint=_ep("amazon", "amazon", host="www.amazon.jobs"),
        where="enterprise_catalog", business_unit_of="Amazon",
        note="AWS is an Amazon business unit on amazon.jobs; no second employer."),
    "Annapurna Labs": dict(
        domain="amazon.com", state="FRONTEND", plan="existing",
        endpoint=_ep("amazon", "amazon", host="www.amazon.jobs"),
        where="enterprise_catalog", business_unit_of="Amazon",
        note="Annapurna Labs is an Amazon team page on amazon.jobs."),
    # --- Providers another agent is building --------------------------------
    "Destro": {'domain': 'destroai.com',
     'state': 'CHAIN',
     'plan': 'added',
     'endpoint': {'vendor': 'breezy',
                  'tenant': 'destro-ai',
                  'site': '',
                  'host': 'destro-ai.breezy.hr'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:44:59.834641Z',
     'evidence_url': 'https://www.destroai.com/careers',
     'career_url': 'https://www.destroai.com/careers',
     'note': '2026-11-05: reconciled already-seeded source; live provider returned 13 rows.'},
    "GM Performance Power Units": dict(domain="gmppu.com", state="CHAIN",
                                       plan="unsupported", provider_needed="dayforce"),
    "Inspira Financial": dict(domain="inspirafinancial.com", state="CHAIN",
                              plan="unsupported", provider_needed="adp_myjobs"),
    "Lincoln Institute of Land Policy": {'domain': 'lincolninst.edu',
     'state': 'CHAIN',
     'plan': 'existing',
     'endpoint': {'vendor': 'paycom',
                  'tenant': 'AC25DFC6E5002C200B92C92109B3F768',
                  'site': '',
                  'host': 'www.paycomonline.net'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:02.171749Z',
     'evidence_url': 'https://www.lincolninst.edu/about-lincoln-institute/careers/',
     'career_url': 'https://www.lincolninst.edu/about-lincoln-institute/careers/',
     'reason': 'Refusal: robots_refusal: '
               'https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey=AC25DFC6E5002C200B92C92109B3F768',
     'note': '2026-11-05: existing seed, ownership chain reconfirmed; Refusal: robots_refusal: '
             'https://www.paycomonline.net/v4/ats/web.php/jobs?clientkey=AC25DFC6E5002C200B92C92109B3F768. '
             'No blocked request was sent or retried.'},
    "Universal Background Screening": {'domain': 'universalbackground.com',
     'state': 'CHAIN',
     'plan': 'existing',
     'endpoint': {'vendor': 'appone',
                  'tenant': 'universalbackgroundscreening.appone.com',
                  'site': '',
                  'host': 'www2.appone.com'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:02.706048Z',
     'evidence_url': 'https://universalbackground.com/career-opportunities-with-universal-background-screening/',
     'career_url': 'https://universalbackground.com/career-opportunities-with-universal-background-screening/',
     'reason': 'Refusal: robots_refusal: '
               'https://recruiting.myapps.paychex.com/appone/Branding/ReqTemplate/BrowseAllJobsbyCategory.asp?Type=REQ&FromID=1&ClientID=18117&B_ID=91&JobCode=0&CountryID=3&LanguageID=2&servervar=universalbackgroundscreening.appone.com',
     'note': '2026-11-05: existing seed, ownership chain reconfirmed; Refusal: robots_refusal: '
             'https://recruiting.myapps.paychex.com/appone/Branding/ReqTemplate/BrowseAllJobsbyCategory.asp?Type=REQ&FromID=1&ClientID=18117&B_ID=91&JobCode=0&CountryID=3&LanguageID=2&servervar=universalbackgroundscreening.appone.com. '
             'No blocked request was sent or retried.'},
    "RevSpring": {'domain': 'revspringinc.com',
     'state': 'CHAIN',
     'plan': 'existing',
     'endpoint': {'vendor': 'paycor',
                  'tenant': '8a7883d0798f66af0179905b7890010b',
                  'site': 'aggregate',
                  'host': 'recruitingbypaycor.com'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:44:59.474378Z',
     'evidence_url': 'https://revspringinc.com/careers/',
     'career_url': 'https://revspringinc.com/careers/',
     'reason': 'Refusal: robots_refusal: '
               'https://recruitingbypaycor.com/career/AggregateCareerHome.action?clientId=8a7883d0798f66af0179905b7890010b',
     'note': '2026-11-05: existing seed, ownership chain reconfirmed; Refusal: robots_refusal: '
             'https://recruitingbypaycor.com/career/AggregateCareerHome.action?clientId=8a7883d0798f66af0179905b7890010b. '
             'No blocked request was sent or retried.'},
    "Spring Arbor University": {'domain': 'springarbor.edu',
     'state': 'CHAIN',
     'plan': 'existing',
     'endpoint': {'vendor': 'paycor',
                  'tenant': '8a7883c66ee9a5cc016ef0ea2d5b06cb',
                  'site': '',
                  'host': 'recruitingbypaycor.com'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:44:59.823428Z',
     'evidence_url': 'https://springarbor.edu/about/offices-and-schools/human-resources/careers.php',
     'career_url': 'https://springarbor.edu/about/offices-and-schools/human-resources/careers.php',
     'reason': 'Refusal: robots_refusal: '
               'https://recruitingbypaycor.com/career/CareerHome.action?clientId=8a7883c66ee9a5cc016ef0ea2d5b06cb',
     'note': '2026-11-05: existing seed, ownership chain reconfirmed; Refusal: robots_refusal: '
             'https://recruitingbypaycor.com/career/CareerHome.action?clientId=8a7883c66ee9a5cc016ef0ea2d5b06cb. '
             'No blocked request was sent or retried.'},
    "Epic": {'domain': 'epic.com',
     'state': 'FRONTEND',
     'plan': 'unsupported',
     'provider_needed': 'avature',
     'note': '2026-11-05: official /jobs publishes a Next.js avaturePositions payload with '
             'open/published flags. Generic own-site parser returned 10 navigation/category '
             'links while the rendered board names 46 positions; those are not validated '
             'requisitions. Do not seed until a reader proves the published job/link mapping.',
     'checked_at': '2026-11-05T22:42:40.740117Z',
     'evidence_url': 'https://careers.epic.com/',
     'observation_outcome': 'needs_new_template:avature_nextjs'},
    "Frequentis": {'domain': 'frequentis.com',
     'state': 'FRONTEND',
     'plan': 'added',
     'endpoint': {'vendor': 'avature',
                  'tenant': 'jobs.frequentis.com',
                  'site': 'careers',
                  'host': 'jobs.frequentis.com'},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:10.369103Z',
     'evidence_url': 'https://www.frequentis.com/en/careers',
     'career_url': 'https://www.frequentis.com/en/careers',
     'note': '2026-11-05: reconciled already-seeded source; live provider returned 62 rows.'},
    "Flint Hills Resources": {'domain': 'fhr.com',
     'state': 'FRONTEND',
     'plan': 'added',
     'shared_board': {'parent': 'Koch',
                      'entity': 'Flint Hills Resources',
                      'provider_entity_filter': True},
     'note': '2026-11-05: official FHR -> Koch careers page still links exact FHR-filtered '
             'Avature URL. Existing provider reads 42/42 and enforces entity_name on every row.',
     'endpoint': {'vendor': 'avature',
                  'tenant': 'koch.avature.net',
                  'site': 'en_US/careers?732=6297&tags=rm.kcm.web.kcm-004',
                  'host': 'koch.avature.net',
                  'extra': {'entity_name': 'Flint Hills Resources'}},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:16.297954Z',
     'evidence_url': 'https://www.fhr.com/careers',
     'career_url': 'https://www.fhr.com/careers'},
    "TikTok USDS Joint Venture": dict(domain="tiktokusds.com", state="OWN",
                                      plan="unsupported",
                                      provider_needed="tiktok_usds"),
    "Fervo Energy": {'domain': 'fervoenergy.com',
     'state': 'CHAIN',
     'plan': 'added',
     'endpoint': {'vendor': 'greenhouse', 'tenant': 'fervoenergy'},
     'where': 'career_pages_catalog',
     'checked_at': '2026-11-05T22:45:27.569747Z',
     'evidence_url': 'https://fervoenergy.com/jobs/fervoenergy/asset-manager-market-asset-operations/?gh_jid=4474295009',
     'career_url': 'https://fervoenergy.com/careers/',
     'note': '2026-11-05: official job detail embeds '
             'boards.greenhouse.io/embed/job_board/js?for=fervoenergy; Greenhouse returned 68 '
             'requisitions. Added exact proven board.'},
    "Longbridge": {'domain': 'longbridge.com',
     'state': 'OWN',
     'plan': 'unsupported',
     'provider_needed': 'own_site',
     'note': '2026-11-05: longbridge.com/robots.txt answered 403; stopped host, no listing probe '
             'or new row.',
     'checked_at': '2026-11-05T22:42:46.723027Z',
     'evidence_url': 'https://longbridge.com/hk/en/jobs/974e6b1b-0661-4d31-8c08-b28758e6d139',
     'observation_outcome': 'blocked',
     'reason': '2026-11-05: longbridge.com/robots.txt answered 403; stopped host, no listing '
               'probe or new row.'},
    "MATS Research": {'domain': 'matsprogram.org',
     'state': 'CONFIG',
     'plan': 'added',
     'note': '2026-11-05: official page now embeds Rippling data-job-board-id=mats-research; '
             'replace the retired own-site listing (0/unverified). 19 location rows, 10 IDs, 9 '
             'staff requisitions and 1 Expression of Interest; no fellowships. Location merging '
             'follows in under-reads.',
     'endpoint': {'vendor': 'rippling', 'tenant': 'mats-research', 'host': ''},
     'where': 'seed',
     'checked_at': '2026-11-05T22:46:08.431257Z',
     'evidence_url': 'https://www.matsprogram.org/careers',
     'career_url': 'https://www.matsprogram.org/careers'},
    "Orange Logic": {'domain': 'orangelogic.com',
     'state': 'OWN',
     'plan': 'added',
     'endpoint': {'vendor': 'careers_page',
                  'tenant': 'orangelogic.com',
                  'site': '',
                  'host': 'orangelogic.com',
                  'extra': {'listing_url': 'https://www.orangelogic.com/about/careers'}},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:06.415954Z',
     'evidence_url': 'https://www.orangelogic.com/about/careers',
     'career_url': 'https://www.orangelogic.com/about/careers',
     'note': '2026-11-05: reconciled already-seeded source; live provider returned 7 rows.'},
    "Rugged Science": {'domain': 'ruggedscience.com',
     'state': 'OWN',
     'plan': 'added',
     'endpoint': {'vendor': 'careers_page',
                  'tenant': 'ruggedscience.com',
                  'site': '',
                  'host': 'ruggedscience.com',
                  'extra': {'listing_url': 'https://ruggedscience.com/careers/'}},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:07.600909Z',
     'evidence_url': 'https://ruggedscience.com/careers/',
     'career_url': 'https://ruggedscience.com/careers/',
     'note': '2026-11-05: reconciled already-seeded source; live provider returned 9 rows.'},
    "Temple Health – Temple University Health System": {'domain': 'templehealth.org',
     'state': 'OWN',
     'plan': 'unsupported',
     'provider_needed': 'silkroad',
     'note': '2026-11-05: careers.templehealth.org redirects to templehealth.org/careers; '
             'official page links https://jobs.silkroad.com/templehealth/Careers. No SilkRoad '
             'provider; do not treat navigation as jobs.',
     'checked_at': '2026-11-05T22:42:49.155202Z',
     'evidence_url': 'https://www.templehealth.com/careers',
     'observation_outcome': 'needs_new_provider:silkroad',
     'reason': '2026-11-05: careers.templehealth.org redirects to templehealth.org/careers; '
               'official page links https://jobs.silkroad.com/templehealth/Careers. No SilkRoad '
               'provider; do not treat navigation as jobs.'},
    "Attune": {'domain': 'attune.ai',
     'state': 'MANUAL',
     'plan': 'unsupported',
     'provider_needed': 'own_site',
     'note': '2026-11-05: official company page lists 3 LinkedIn apply links. Existing own-page '
             'discovery remains manual handoff; no LinkedIn fetching or application automation.',
     'checked_at': '2026-11-05T22:42:53.361039Z',
     'evidence_url': 'https://www.attune.ai/company',
     'observation_outcome': 'manual'},
    "GMI Cloud": {'domain': 'gmicloud.ai',
     'state': 'MANUAL',
     'plan': 'unsupported',
     'provider_needed': 'own_site',
     'note': '2026-11-05: official careers page lists 10 LinkedIn apply links. Existing own-page '
             'discovery remains manual handoff; no LinkedIn fetching or application automation.',
     'checked_at': '2026-11-05T22:42:54.498965Z',
     'evidence_url': 'https://www.gmicloud.ai/en/company/career',
     'observation_outcome': 'manual'},
    "Nous Research": {'domain': 'nousresearch.com',
     'state': 'MANUAL',
     'plan': 'added',
     'note': '2026-11-05: reconciled already-seeded source; live provider returned 13 rows.',
     'endpoint': {'vendor': 'careers_page',
                  'tenant': 'nousresearch.com',
                  'site': '',
                  'host': 'nousresearch.com',
                  'extra': {'listing_url': 'https://nousresearch.com/careers'}},
     'where': 'seed',
     'checked_at': '2026-11-05T22:45:08.982887Z',
     'evidence_url': 'https://nousresearch.com/careers',
     'career_url': 'https://nousresearch.com/careers'},
    # --- Pending: identity / provider evidence missing ----------------------
    "American Airlines": dict(domain="aa.com", state="PENDING", plan="pending",
                              reason="jobs.aa.com answered 403; SAP RMK is a "
                                     "candidate only, never inferred from an HR "
                                     "job description"),
    "Atlys": dict(domain="atlys.com", state="PENDING", plan="pending",
                  reason="official site links only a LinkedIn company-jobs page"),
    "Carvana": dict(domain="carvana.com", state="PENDING", plan="pending",
                    reason="Greenhouse and Tenstreet disclosed; board token "
                           "unresolved (pages 403); `carvana` is not inferred"),
    "DataVisor": {'endpoint': {'vendor': 'workable', 'tenant': 'datavisor-jobs', 'host': ''},
     'domain': 'datavisor.com',
     'industry': 'tech',
     'where': 'career_pages_catalog',
     'checked_at': '2026-11-05T23:50:54.934428Z',
     'career_url': 'https://www.datavisor.com/about/careers',
     'evidence_url': 'https://www.datavisor.com/about/careers',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 27 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "LendingTree": {'endpoint': {'vendor': 'greenhouse',
                  'tenant': 'lendingtree',
                  'site': '',
                  'host': '',
                  'extra': {}},
     'domain': 'lendingtree.com',
     'industry': 'tech',
     'where': 'career_pages_catalog',
     'checked_at': '2026-11-05T23:18:23.240473Z',
     'career_url': 'https://www.lendingtree.com/careers/jobs/',
     'evidence_url': 'https://www.lendingtree.com/careers/jobs/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 23 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Reflex": dict(domain="reflex.dev", state="PENDING", plan="pending",
                   reason="YC jobs publisher only; not workreflex.com or "
                          "greenhouse/reflex"),
    "Verisk": {'endpoint': {'vendor': 'oracle_orc',
                  'tenant': 'fa-ewmy-saasfaprod1',
                  'site': 'CX_1',
                  'host': 'fa-ewmy-saasfaprod1.fa.ocs.oraclecloud.com',
                  'extra': {}},
     'domain': 'verisk.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:18:24.370878Z',
     'career_url': 'https://www.verisk.com/company/careers/',
     'evidence_url': 'https://www.verisk.com/company/careers/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 162 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Upwind Security": dict(domain="upwind.io", state="PENDING", plan="pending",
                            reason="Comeet plugin observed; company token/API "
                                   "unresolved (official page 403)"),
}


# ---------------------------------------------------------------------------
# Existing static rows the brief asks us to health-check, not duplicate
# ---------------------------------------------------------------------------
HEALTH_CHECKS: Dict[str, Dict[str, Any]] = {
    "Duolingo": dict(domain="duolingo.com", plan="existing",
                     endpoint=_ep("greenhouse", "duolingo"),
                     where="career_pages_catalog"),
    "Nordstrom": dict(domain="nordstrom.com", plan="existing",
                      endpoint=_ep("workday", "nordstrom", site="nordstrom_careers",
                                   wd_host="wd501"),
                      where="workday_tenant_catalog"),
    "Garmin": dict(domain="garmin.com", plan="existing", endpoint=None,
                   where="official_registry",
                   note="Only an official_career_registry row (careers.garmin.com); "
                        "no crawlable catalog row in the repo. careers.garmin.com "
                        "is an iCIMS Jibe front end whose public /api/jobs reported "
                        "434 jobs on 2026-10-21 (readable by `radancy`). Not added: "
                        "production may already crawl Garmin through a discovered "
                        "iCIMS row in company_ats_endpoints, which this repo cannot "
                        "see, and a second vendor row would duplicate every Garmin "
                        "posting. Owner check before adding: "
                        "db.company_ats_endpoints.find({display_name: /garmin/i})."),
    "BAE Systems (Taleo seed)": dict(
        domain="baesystems.com", plan="existing",
        endpoint=_ep("taleo", "baesystems", host="baesystems.taleo.net"),
        where="seed",
        note="Pre-existing Taleo seed; the US Phenom front end is onboarded "
             "separately as BAE Systems, Inc."),
}


# ---------------------------------------------------------------------------
# Owner priority: top hiring employers per domain (2026-10-21)
# ---------------------------------------------------------------------------
def _software_board(domain: str, vendor: str, tenant: str, career_url: str, *,
                    industry: str = "tech", state: str = "CHAIN",
                    evidence_url: str = "") -> Dict[str, Any]:
    return dict(domain=domain, state=state, plan="added", endpoint=_ep(vendor, tenant),
                where="career_pages_catalog", industry=industry, checked_at="2026-12-17T00:00:00Z",
                career_url=career_url, evidence_url=evidence_url or career_url)


# See docs/coverage/software-hiring-2026-12.md for posting and ownership evidence.
SOFTWARE_HIRING = {
    "Agent Dynamics": _software_board("agentdynamics.ai", "ashby", "agentdynamics",
        "https://www.agentdynamics.ai/"),
    "Apex Space": _software_board("apexspace.com", "ashby", "apex-technology-inc",
        "https://www.apexspace.com/careers", industry="aerospace_defense"),
    "Blee": _software_board("blee.com", "ashby", "Blee",
        "https://www.blee.com/careers"),
    "Bretton AI": _software_board("bretton.com", "ashby", "brettonai",
        "https://www.bretton.com/careers", industry="fintech", state="CONFIG"),
    "Canals": _software_board("canals.ai", "ashby", "canals",
        "https://www.canals.ai/careers"),
    "CentralReach": _software_board("centralreach.com", "greenhouse", "centralreach",
        "https://centralreach.com/careers/", industry="healthtech"),
    "Delinea": _software_board("delinea.com", "ashby", "delinea",
        "https://delinea.com/careers"),
    "General Medicine": _software_board("generalmedicine.co", "ashby", "general-medicine",
        "https://generalmedicine.co/company/careers", industry="healthtech"),
    "Kaluza": _software_board("kaluza.com", "ashby", "kaluza",
        "https://www.kaluza.com/careers", industry="energy"),
    "Kira Learning": _software_board("kira-learning.com", "ashby", "kira",
        "https://www.kira-learning.com/about", industry="education"),
    "Lightspeed Commerce": _software_board("lightspeedhq.com", "ashby", "lightspeedhq",
        "https://www.lightspeedhq.com/careers/",
        evidence_url="https://www.lightspeedhq.com/careers/job/senior-software-developer/2f81978d-f9d2-4920-97b0-95f406bb4716/"),
    "LiveRamp": _software_board("liveramp.com", "ashby", "liveramp-inc",
        "https://liveramp.com/careers"),
    "Metropolis": _software_board("metropolis.io", "greenhouse", "metropolis",
        "https://www.metropolis.io/careers"),
    "Monaco": _software_board("monaco.com", "ashby", "monaco",
        "https://www.monaco.com/careers"),
    "Nebulock": _software_board("nebulock.io", "ashby", "nebulock",
        "https://nebulock.io/careers", state="CONFIG"),
    "Netic": _software_board("netic.ai", "ashby", "netic",
        "https://www.netic.ai/company"),
    "Obviant": _software_board("obviant.com", "ashby", "obviant",
        "https://www.obviant.com/careers"),
    "OpenArt": _software_board("openart.ai", "ashby", "openart",
        "https://openart.ai/careers/"),
    "Outset": _software_board("outset.ai", "ashby", "outset",
        "https://outset.ai/"),
    "Posh AI": _software_board("posh.ai", "ashby", "posh-ai",
        "https://www.posh.ai/careers", industry="fintech"),
    "Revel": _software_board("revel.io", "ashby", "revel",
        "https://www.revel.io/careers", state="CONFIG"),
    "Rillet": _software_board("rillet.com", "ashby", "rillet",
        "https://www.rillet.com/about/careers", industry="fintech"),
    "Shield AI": _software_board("shield.ai", "ashby", "shield",
        "https://shield.ai/careers/", industry="aerospace_defense"),
    "Skylo Technologies": _software_board("skylo.tech", "ashby", "skylo",
        "https://www.skylo.tech/careers", industry="telecom", state="CONFIG"),
    "Smartsheet": _software_board("smartsheet.com", "greenhouse", "smartsheetjobads",
        "https://www.smartsheet.com/careers-list",
        evidence_url="https://www.smartsheet.com/careers/position/8497149/software-engineering-internship-create-onboarding-learning-team"),
    "Space Kinetic": _software_board("spacekinetic.com", "greenhouse", "spacekinetic",
        "https://www.spacekinetic.com/careers", industry="aerospace_defense"),
    "Sunday Robotics": _software_board("sunday.ai", "ashby", "sunday",
        "https://www.sunday.ai/"),
    "Wolt": _software_board("wolt.com", "greenhouse", "wolt",
        "https://careers.wolt.com/en/jobs", industry="ecommerce_retail",
        evidence_url="https://careers.wolt.com/en/jobs/1/8262197"),
}


#: ~25 well-known large US hirers per domain (30 for electrical/power, the
#: measured gap in docs/audit/feed-fidelity.md). A company may matter to two
#: domains; it is listed once, under the domain it is best known for.
TOP_EMPLOYERS: Dict[str, Any] = {
    "software_hiring": list(SOFTWARE_HIRING),
    # November employer-board research: these names must participate in the
    # owner onboarding report as well as carrying a plan and a crawl seed.
    "researched_boards": ["Synopsys", "Charter Communications", "Optum"],
    "software": ["Microsoft", "Google", "Apple", "Amazon", "Meta", "Oracle",
                 "Salesforce", "Adobe", "IBM", "Intuit", "ServiceNow", "Workday",
                 "Atlassian", "Uber", "Airbnb", "Stripe", "Shopify", "Cisco",
                 "Autodesk", "PayPal", "Block", "Netflix", "DoorDash", "Bloomberg",
                 "Qualcomm"],
    "ai_ml": ["OpenAI", "Anthropic", "Google DeepMind", "NVIDIA", "xAI", "Scale AI",
              "Cohere", "Perplexity", "Character.AI", "Cursor", "Hugging Face",
              "Runway", "Glean", "Harvey", "Cerebras", "SambaNova", "Groq",
              "Together AI", "Figure AI", "Waymo", "Aurora Innovation",
              "Physical Intelligence", "Mistral AI", "ElevenLabs", "Abridge"],
    "data_science": ["Databricks", "Snowflake", "Palantir", "Confluent", "MongoDB",
                     "Datadog", "Elastic", "Fivetran", "dbt Labs", "Teradata",
                     "Cloudera", "Informatica", "Alteryx", "Domo", "ThoughtSpot",
                     "Sigma Computing", "Hex", "Starburst", "ClickHouse",
                     "Amplitude", "Two Sigma", "Capital One", "Nielsen",
                     "Experian", "Splunk"],
    "cloud": ["Cloudflare", "DigitalOcean", "CoreWeave", "Akamai", "Fastly",
              "HashiCorp", "Broadcom", "Red Hat", "Nutanix", "NetApp", "Equinix",
              "Digital Realty", "Rackspace", "Lambda", "Crusoe", "Vercel", "Okta",
              "Zscaler", "Palo Alto Networks", "Dell Technologies",
              "Hewlett Packard Enterprise", "Arista Networks", "Pure Storage",
              "Twilio", "Supermicro"],
    "electrical_power": ["Duke Energy", "Southern Company", "NextEra Energy",
                         "Dominion Energy", "American Electric Power", "Xcel Energy",
                         "Exelon", "PG&E", "Southern California Edison", "Entergy",
                         "Con Edison", "National Grid", "Eversource", "PSEG",
                         "DTE Energy", "Consumers Energy", "GE Vernova",
                         "Siemens Energy", "Hitachi Energy", "Schneider Electric",
                         "ABB", "Eaton", "Hubbell", "Quanta Services",
                         "Burns & McDonnell", "Black & Veatch", "Sargent & Lundy",
                         "POWER Engineers", "Texas Instruments", "Analog Devices",
                         # Second pass (owner: power first). Utilities, grid
                         # equipment, A/E power-design firms, EE manufacturers
                         # that no crawl table carried.
                         "FirstEnergy", "Evergy", "PacifiCorp", "PPL", "WEC Energy Group",
                         "NiSource", "Arizona Public Service", "CenterPoint Energy",
                         "Puget Sound Energy", "Constellation Energy",
                         "Schweitzer Engineering Laboratories", "S&C Electric",
                         "Ulteig", "HDR", "Bechtel", "Emerson", "Vertiv", "First Solar",
                         "Landis+Gyr", "Southwire", "Westinghouse Electric",
                         "Sempra", "Tennessee Valley Authority", "Littelfuse",
                         "Avangrid", "Oncor", "Siemens", "Kiewit", "Stantec",
                         "Mott MacDonald", "Jacobs", "NRG Energy", "Enphase Energy",
                         "Mitsubishi Electric Power Products", "Wabtec", "Fluor"],
    "november_2026_research": [
        "TSMC", "Teradyne", "Boston Consulting Group", "Riot Games", "Pydantic",
        "Procore", "Etsy", "EY", "Electronic Arts", "Deloitte", "Oxide Computer",
        "KPMG US", "Deel",
    ],
}


def _existing(endpoint: Dict[str, Any], **kw: Any) -> Dict[str, Any]:
    return dict(plan="existing", endpoint=endpoint, where="catalog_or_seed",
                state="EXISTING", **kw)


def _blocked(reason: str, **kw: Any) -> Dict[str, Any]:
    return dict(plan="blocked", reason=reason, state="BLOCKED", **kw)


def _pending(reason: str, **kw: Any) -> Dict[str, Any]:
    return dict(plan="pending", reason=reason, state="PENDING", **kw)


def _cand(domain: str, endpoint: Dict[str, Any], career_url: str, *,
          where: str = "seed", note: str = "") -> Dict[str, Any]:
    return dict(domain=domain, state="CHAIN", plan="candidate", endpoint=endpoint,
                where=where, industry="energy", career_url=career_url, note=note)


def _added(*a: Any, **kw: Any) -> Dict[str, Any]:
    out = _cand(*a, **kw)
    out["plan"] = "added"
    return out


TOP_EMPLOYER_PLAN: Dict[str, Dict[str, Any]] = {
    **SOFTWARE_HIRING,
    "Synopsys": dict(domain="synopsys.com", state="FRONTEND", plan="added",
                     endpoint=_ep("radancy_talentbrew", "44408", host="careers.synopsys.com"),
                     where="seed", industry="tech", career_url="https://careers.synopsys.com/",
                     checked_at="2026-11-05T23:23:56Z", evidence_url="https://careers.synopsys.com/",
                     note="2026-11-05: 15/676 advertised rows validated; public HTML only, truncated."),
    "Charter Communications": dict(domain="spectrum.com", state="FRONTEND", plan="added",
                     endpoint=_ep("radancy_talentbrew", "4673", host="jobs.spectrum.com"),
                     where="seed", industry="telecom", career_url="https://jobs.spectrum.com/",
                     checked_at="2026-11-05T23:23:59Z", evidence_url="https://jobs.spectrum.com/",
                     note="2026-11-05: 15/1458 advertised rows validated; public HTML only, truncated."),
    "Optum": dict(domain="optum.com", state="CHAIN", plan="added",
                  endpoint=_ep("radancy_talentbrew", "34088", site="optum", host="careers.unitedhealthgroup.com"),
                  where="seed", industry="healthcare", career_url="https://www.optum.com/en/careers.html",
                  checked_at="2026-11-05T23:24:05Z", evidence_url="https://www.optum.com/en/careers.html",
                  note="2026-11-05: official /optum-jobs entry and checked custom_fields.UHGAJDType=Optum required; 15/5933 advertised rows, truncated. Never the unfiltered UHG board."),
    # --- already crawled: the exact rows the crawl tables carry -------------
    "Microsoft": _existing(_ep("eightfold", "microsoft", host="apply.careers.microsoft.com"), note='Eightfold PCSX answered 403 to our validation (may be IP-specific; production inventory not visible here)'),
    "Google": _existing(_ep("google_careers", "google", host="www.google.com")),
    "Apple": _existing(_ep("custom_apple", "apple", host="jobs.apple.com")),
    "Amazon": _existing(_ep("amazon", "amazon", host="www.amazon.jobs")),
    "Oracle": _existing(_ep("oracle_orc", "eeho", site="CX_1", host="eeho.fa.us2.oraclecloud.com")),
    "Salesforce": _existing(_ep("workday", "salesforce", site="External_Career_Site", wd_host="wd12")),
    "Adobe": _existing(_ep("workday", "adobe", site="external_experienced", wd_host="wd5")),
    "IBM": _existing(_ep("custom_ibm", "ibm", host="www-api.ibm.com")),
    "ServiceNow": _existing(_ep("smartrecruiters", "servicenow")),
    "Workday": _existing(_ep("workday", "workday", site="Workday", wd_host="wd5")),
    "Atlassian": _existing(_ep("custom_atlassian", "atlassian", host="www.atlassian.com")),
    "Airbnb": _existing(_ep("greenhouse", "airbnb")),
    "Stripe": _existing(_ep("greenhouse", "stripe")),
    "Cisco": _existing(_ep("workday", "cisco", site="Cisco_Careers", wd_host="wd5")),
    "Autodesk": _existing(_ep("workday", "autodesk", site="Ext", wd_host="wd1")),
    "PayPal": _existing(_ep("workday", "paypal", site="jobs", wd_host="wd1")),
    "Block": _existing(_ep("greenhouse", "block")),
    "Netflix": _existing(_ep("eightfold", "netflix", host="explore.jobs.netflix.net")),
    "DoorDash": _existing(_ep("greenhouse", "doordashusa")),
    "Qualcomm": _existing(_ep("eightfold", "qualcomm", host="careers.qualcomm.com"), note='Eightfold answered 403 to our validation (may be IP-specific)'),
    "OpenAI": _existing(_ep("ashby", "openai")),
    "Anthropic": _existing(_ep("greenhouse", "anthropic")),
    "NVIDIA": _existing(_ep("workday", "nvidia", site="NVIDIAExternalCareerSite", wd_host="wd5")),
    "xAI": _existing(_ep("greenhouse", "xai")),
    "Scale AI": _existing(_ep("greenhouse", "scaleai")),
    "Cohere": _existing(_ep("ashby", "cohere")),
    "Perplexity": _existing(_ep("ashby", "perplexity")),
    "Character.AI": _existing(_ep("ashby", "character")),
    "Cursor": _existing(_ep("ashby", "cursor")),
    "Hugging Face": _existing(_ep("workable", "huggingface")),
    "Glean": _existing(_ep("greenhouse", "gleanwork")),
    "Harvey": _existing(_ep("ashby", "harvey")),
    "Cerebras": _existing(_ep("ashby", "cerebras")),
    "SambaNova": _existing(_ep("greenhouse", "sambanovasystems")),
    "Together AI": _existing(_ep("greenhouse", "togetherai")),
    "Waymo": _existing(_ep("greenhouse", "waymo")),
    "Aurora Innovation": dict(
        plan="added", state="CHAIN", domain="aurora.tech", where="career_pages_catalog",
        endpoint=_ep("ashby", "aurora-operations-inc"), industry="manufacturing_automotive",
        career_url="https://aurora.tech/careers", evidence_url="https://aurora.tech/careers",
        checked_at="2026-11-05T23:25:39.293769Z",
        note="2026-11-05: old Greenhouse token still answers 404. Official careers HTML "
             "publishes ashbyOrgSlug=aurora-operations-inc; its public posting API returned "
             "90 distinct requisitions. Replaced the stale catalog endpoint."),
    "Physical Intelligence": _existing(_ep("ashby", "physicalintelligence")),
    "Mistral AI": _existing(_ep("ashby", "mistral.ai"),
                            note="Catalog slug `mistral.ai` was crawled as `mistral-ai` "
                                 "(404) because the loader slugged the dot; fixed in "
                                 "job_ingest_worker._board_token. 222 jobs on 2026-10-21."),
    "ElevenLabs": _existing(_ep("ashby", "elevenlabs")),
    "Abridge": _existing(_ep("ashby", "abridge")),
    "Databricks": _existing(_ep("greenhouse", "databricks")),
    "Palantir": _existing(_ep("lever", "palantir")),
    "Confluent": _existing(_ep("ashby", "confluent"), note='ashby/confluent answers 200 with zero jobs; careers.confluent.io answered 429'),
    "MongoDB": _existing(_ep("greenhouse", "mongodb")),
    "Datadog": _existing(_ep("greenhouse", "datadog")),
    "Elastic": _existing(_ep("greenhouse", "elastic")),
    "Fivetran": _existing(_ep("greenhouse", "fivetran")),
    "dbt Labs": _existing(_ep("greenhouse", "dbtlabsinc"), note='greenhouse/dbtlabsinc answers 404; getdbt.com careers page shows Jibe/RMK hints, board not established'),
    "Cloudera": _existing(_ep("workday", "cloudera", site="External_Career", wd_host="wd5")),
    "Sigma Computing": _existing(_ep("greenhouse", "sigmacomputing")),
    "Hex": dict(
        plan="added", state="CHAIN", domain="hex.tech", where="career_pages_catalog",
        endpoint=_ep("ashby", "hex"), industry="tech",
        career_url="https://hex.tech/careers/",
        evidence_url="https://hex.tech/careers/ai-research-engineer/",
        checked_at="2026-11-05T23:25:40.344476Z",
        note="2026-11-05: old Greenhouse token still answers 404. Official job detail "
             "embeds jobs.ashbyhq.com/hex/embed?version=2; the public posting API "
             "returned 39 distinct requisitions. Replaced the stale catalog endpoint."),
    "Starburst": _existing(_ep("greenhouse", "starburst")),
    "ClickHouse": dict(
        plan="added", state="CHAIN", domain="clickhouse.com", where="career_pages_catalog",
        endpoint=_ep("ashby", "clickhouse"), industry="tech",
        career_url="https://clickhouse.com/company/careers",
        evidence_url="https://clickhouse.com/_next/static/immutable/chunks/2r_8--qdyl7-p.js",
        checked_at="2026-11-05T23:25:41.396673Z",
        note="2026-11-05: old Greenhouse token still answers 404. Official careers bundle "
             "names the public Ashby posting API for clickhouse, which returned 202 distinct "
             "requisitions (80 explicitly US). Replaced the stale catalog endpoint."),
    "Amplitude": dict(domain="amplitude.com", state="CHAIN", plan="added",
                      endpoint=_ep("ashby", "amplitude"), where="career_pages_catalog",
                      industry="tech", career_url="https://amplitude.com/careers",
                      note="Moved: greenhouse/amplitude 404s; the official careers page "
                           "links jobs.ashbyhq.com/amplitude. Catalog row repaired in place."),
    "Capital One": _existing(_ep("workday", "capitalone", site="Capital_One", wd_host="wd12")),
    "Experian": _existing(_ep("smartrecruiters", "experian")),
    "Cloudflare": _existing(_ep("greenhouse", "cloudflare")),
    "CoreWeave": _existing(_ep("greenhouse", "coreweave")),
    "Fastly": _existing(_ep("greenhouse", "fastly")),
    "Broadcom": _existing(_ep("workday", "broadcom", site="External_Career", wd_host="wd1")),
    "Red Hat": _existing(_ep("workday", "redhat", site="jobs", wd_host="wd5")),
    "Equinix": _existing(_ep("workday", "equinix", site="External", wd_host="wd1")),
    "Rackspace": _existing(_ep("workday", "rackspace", site="External", wd_host="wd1")),
    "Lambda": _existing(_ep("ashby", "lambda")),
    "Crusoe": _existing(_ep("ashby", "crusoe")),
    "Vercel": _existing(_ep("greenhouse", "vercel")),
    "Okta": _existing(_ep("greenhouse", "okta")),
    "Zscaler": _existing(_ep("greenhouse", "zscaler")),
    "Palo Alto Networks": _existing(_ep("workday", "paloaltonetworks", site="panwexternalcareers", wd_host="wd5")),
    "Dell Technologies": _existing(_ep("oracle_orc", "dell", site="CX_1001", host="enterpriseplatform.dell.com")),
    "Hewlett Packard Enterprise": _existing(_ep("workday", "hpe", site="Jobsathpe", wd_host="wd5")),
    "Pure Storage": _existing(_ep("greenhouse", "purestorage")),
    "Twilio": _existing(_ep("greenhouse", "twilio")),
    "Duke Energy": _existing(_ep("workday", "dukeenergy", site="Search", wd_host="wd1")),
    "American Electric Power": _existing(_ep("workday", "aep", site="AEPCareerSite", wd_host="wd1")),
    "Xcel Energy": _existing(_ep("workday", "xcelenergy", site="External", wd_host="wd1")),
    "Eversource": _existing(_ep("workday", "eversource", site="ExternalSite", wd_host="wd1")),
    "GE Vernova": _existing(_ep("workday", "gevernova", site="Vernova_ExternalSite", wd_host="wd5")),
    "Texas Instruments": _existing(_ep("oracle_orc", "edbz", site="CX_1", host="edbz.fa.us2.oraclecloud.com")),
    "Analog Devices": _existing(_ep("workday", "analogdevices", site="External", wd_host="wd1")),
    # Acquired; their roles are on the parent's board (no second employer).
    "Informatica": _existing(_ep("workday", "salesforce", site="External_Career_Site", wd_host="wd12"),
                             business_unit_of="Salesforce",
                             note="informatica.com/careers redirects to Salesforce careers "
                                  "(search=informatica), observed 2026-10-21."),
    "HashiCorp": _existing(_ep("custom_ibm", "ibm", host="www-api.ibm.com"),
                           business_unit_of="IBM", note="HashiCorp is an IBM company."),
    "Splunk": _existing(_ep("workday", "cisco", site="Cisco_Careers", wd_host="wd5"),
                        business_unit_of="Cisco", note="Splunk is a Cisco company."),

    # --- validated this pass on existing providers ---------------------------
    "Runway": dict(domain="runwayml.com", state="CHAIN", plan="added",
                   endpoint=_ep("ashby", "runway-ml"), where="career_pages_catalog",
                   industry="tech", career_url="https://runwayml.com/careers",
                   note="runwayml.com/careers -> runway.com/careers links jobs.ashbyhq.com/runway-ml."),
    "Alteryx": dict(domain="alteryx.com", state="CHAIN", plan="added",
                    endpoint=_ep("workday", "alteryx", site="AlteryxCareers", wd_host="wd108"),
                    where="workday_tenant_catalog", industry="tech",
                    career_url="https://www.alteryx.com/about-us/careers"),
    "Snowflake": dict(domain="snowflake.com", state="FRONTEND", plan="added",
                      endpoint=_ep("phenom", "snowflake", host="careers.snowflake.com"),
                      where="seed", industry="tech",
                      career_url="https://careers.snowflake.com/us/en"),
    "NetApp": dict(domain="netapp.com", state="CHAIN", plan="added",
                   endpoint=_ep("eightfold", "netapp", host="netapp.eightfold.ai",
                                domain="netapp.com"),
                   where="seed", industry="tech", career_url="https://careers.netapp.com/",
                   note="careers.netapp.com (TalentBrew front end) links netapp.eightfold.ai."),
    "Dominion Energy": dict(domain="dominionenergy.com", state="FRONTEND", plan="added",
                            endpoint=_ep("successfactors", "dominionenergy",
                                         host="careers.dominionenergy.com"),
                            where="seed", industry="energy",
                            career_url="https://careers.dominionenergy.com/"),
    "Entergy": dict(domain="entergy.com", state="CHAIN", plan="added",
                    endpoint=_ep("successfactors", "entergy", host="jobs.entergy.com"),
                    where="seed", industry="energy",
                    career_url="https://www.entergy.com/careers/",
                    note="entergy.com/careers redirects to jobs.entergy.com (RMK)."),
    "DTE Energy": dict(domain="dteenergy.com", state="FRONTEND", plan="added",
                       endpoint=_ep("successfactors", "dteenergy", host="careers.dteenergy.com"),
                       where="seed", industry="energy",
                       career_url="https://careers.dteenergy.com/"),
    "Consumers Energy": dict(domain="consumersenergy.com", state="CHAIN", plan="added",
                             endpoint=_ep("successfactors", "consumersenergy",
                                          host="careers.consumersenergy.com"),
                             where="seed", industry="energy",
                             career_url="https://www.consumersenergy.com/company/careers"),
    "NextEra Energy": dict(domain="nexteraenergy.com", state="CHAIN", plan="added",
                           endpoint=_ep("successfactors", "nexteraenergy",
                                        host="jobs.nexteraenergy.com"),
                           where="seed", industry="energy",
                           career_url="https://www.nexteraenergy.com/careers.html",
                           note="Includes Florida Power & Light (an NextEra company)."),
    "PSEG": dict(domain="pseg.com", state="FRONTEND", plan="added",
                 endpoint=_ep("successfactors", "pseg", host="jobs.pseg.com"),
                 where="seed", industry="energy", career_url="https://jobs.pseg.com/",
                 note="PSEG Long Island's own host (jobs.psegliny.com) is a separate source."),
    "Hubbell": dict(domain="hubbell.com", state="FRONTEND", plan="added",
                    endpoint=_ep("successfactors", "hubbell", host="careers.hubbell.com"),
                    where="seed", industry="manufacturing_automotive",
                    career_url="https://careers.hubbell.com/"),
    "Black & Veatch": dict(domain="bv.com", state="FRONTEND", plan="added",
                           endpoint=_ep("successfactors", "bv", host="careers.bv.com"),
                           where="seed", industry="energy",
                           career_url="https://careers.bv.com/"),
    "Con Edison": dict(domain="coned.com", state="CHAIN", plan="added",
                       endpoint=_ep("oracle_orc", "ejcu", site="CX_1033",
                                    host="ejcu.fa.us6.oraclecloud.com"),
                       where="seed", industry="energy",
                       career_url="https://www.coned.com/en/about-us/careers"),
    "Exelon": dict(domain="exeloncorp.com", state="FRONTEND", plan="added",
                   endpoint=_ep("radancy", "exeloncorp", host="jobs.exeloncorp.com"),
                   where="seed", industry="energy",
                   career_url="https://jobs.exeloncorp.com/careers-home/",
                   note="iCIMS Jibe front end (careers-exeloncorp.icims.com behind it)."),
    "Eaton": {'domain': 'eaton.com',
     'state': 'CHAIN',
     'plan': 'candidate',
     'endpoint': {'vendor': 'eightfold',
                  'tenant': 'eaton',
                  'site': '',
                  'host': 'eaton.eightfold.ai',
                  'extra': {'domain': 'eaton.com'}},
     'where': 'seed',
     'industry': 'manufacturing_automotive',
     'career_url': 'https://jobs.eaton.com/',
     'note': '2026-11-05: jobs.eaton.com redirects to eaton.eightfold.ai/careers; robots '
             'disallows /careers, so no listing API request sent. Earlier 403 is not '
             'reinterpreted as empty.',
     'checked_at': '2026-11-05T22:43:04.283975Z',
     'evidence_url': 'https://jobs.eaton.com/',
     'observation_outcome': 'robots_refusal',
     'reason': '2026-11-05: jobs.eaton.com redirects to eaton.eightfold.ai/careers; robots '
               'disallows /careers, so no listing API request sent. Earlier 403 is not '
               'reinterpreted as empty.'},
    "ABB": dict(domain="abb.com", state="FRONTEND", plan="added",
                endpoint=_ep("phenom", "abb", host="careers.abb"),
                where="seed", industry="manufacturing_automotive",
                career_url="https://careers.abb/global/en"),
    "Quanta Services": dict(domain="quantaservices.com", state="CHAIN", plan="added",
                            endpoint=_ep("icims", "allcareers-quanta",
                                         host="allcareers-quanta.icims.com"),
                            where="seed", industry="energy",
                            career_url="https://www.quantaservices.com/careers",
                            note="Quanta's all-companies board; Quanta operating "
                                 "companies hire under the Quanta family."),
    "Sargent & Lundy": dict(domain="sargentlundy.com", state="CHAIN", plan="added",
                            endpoint=_ep("icims", "careers-sargentlundy",
                                         host="careers-sargentlundy.icims.com"),
                            where="seed", industry="energy",
                            career_url="https://www.sargentlundy.com/careers/",
                            note="US board; international-sargentlundy is separate."),

    # --- surfaces no existing provider reads ---------------------------------
    "PG&E": dict(plan="added", state="FRONTEND", domain="pge.com", where="seed", industry="energy",
                 endpoint=_ep("radancy_talentbrew", "29673", host="jobs.pge.com"),
                 career_url="https://jobs.pge.com/",
                 checked_at="2026-11-05T23:24:06Z", evidence_url="https://jobs.pge.com/",
                 note="2026-11-05: 15/149 advertised jobs validated through public HTML; explicitly truncated. SAP RCM is not requested."),
    "Intuit": dict(plan="unsupported", state="FRONTEND", provider_needed="radancy_talentbrew",
                   domain="intuit.com", note="jobs.intuit.com is TalentBrew (/search-jobs)."),
    "Southern California Edison": dict(
        plan="unsupported", state="FRONTEND", provider_needed="symphony_cws",
        domain="edison.com",
        note="edisoncareers.com is a Symphony/CWS front end (jobsapi-google.m-cloud.io) "
             "over SAP RCM C0003043182P."),
    "Siemens Energy": dict(
        plan="added", state="FRONTEND", domain="siemens-energy.com", where="seed",
        endpoint=_ep("avature", "jobs.siemens-energy.com", site="en_US/jobs",
                     host="jobs.siemens-energy.com", listing_route="Jobs"),
        career_url="https://www.siemens-energy.com/global/en/home/careers.html",
        evidence_url="https://www.siemens-energy.com/global/en/home/careers.html",
        checked_at="2026-11-05T22:42:59.192108Z",
        note="2026-11-05: official careers redirect proves the exact Avature Jobs "
             "template. Live provider read all 1,905 distinct listings. Locations "
             "are detail-only; US share unknown. FolderDetail also read live."),
    "Hitachi Energy": {'plan': 'unsupported',
     'state': 'FRONTEND',
     'domain': 'hitachienergy.com',
     'shared_board': {'parent': 'Hitachi',
                      'entity': 'Hitachi Energy',
                      'provider_entity_filter': False},
     'reason': '2026-11-05: official careers/open-jobs is an XHR shell; shared Hitachi Workday '
               'link is published but no public entity-filter identity has been proven. No '
               'unfiltered shared board added.',
     'note': '2026-11-05: official careers/open-jobs is an XHR shell; shared Hitachi Workday '
             'link is published but no public entity-filter identity has been proven. No '
             'unfiltered shared board added.',
     'checked_at': '2026-11-05T22:43:03.072192Z',
     'evidence_url': 'https://www.hitachienergy.com/careers',
     'observation_outcome': 'needs_entity_filter'},
    "Uber": dict(plan="unsupported", state="OWN", provider_needed="uber_careers",
                 domain="uber.com",
                 note="MNC catalog engine `uber` has no termless provider (only "
                      "Uber Freight, a separate company, is crawled)."),
    "Meta": dict(plan="unsupported", state="OWN", provider_needed="meta_careers",
                 domain="meta.com",
                 note="metacareers.com is a JS app needing a browser session "
                      "(mnc_catalog record); left on the metered path."),

    # --- blocked to our fetcher (unverified, never zero) ---------------------
    "Bloomberg": _blocked("PerimeterX captcha (mnc_catalog record); not bypassed",
                          domain="bloomberg.com"),
    "Schneider Electric": _blocked("careers.se.com answered 403 on 2026-10-21",
                                   domain="se.com"),
    "National Grid": _blocked("careers.nationalgrid.com answered 403 on 2026-10-21",
                              domain="nationalgrid.com"),
    "POWER Engineers": _blocked("powereng.com/careers redirects to wsp.com (now WSP), "
                                "which answered 403 on 2026-10-21",
                                domain="powereng.com"),
    "Nutanix": _blocked("careers.nutanix.com answered 403 on 2026-10-21",
                        domain="nutanix.com"),
    "Akamai": _blocked("akamai.com/careers answered 403 on 2026-10-21",
                       domain="akamai.com"),
    "Arista Networks": _blocked("arista.com/en/careers answered 406 on 2026-10-21",
                                domain="arista.com"),
    "Domo": _blocked("domo.com/company/careers answered 405 on 2026-10-21",
                     domain="domo.com"),
    "Digital Realty": _blocked("TLS error fetching digitalrealty.com/about/careers "
                               "on 2026-10-21", domain="digitalrealty.com"),

    # --- next batch: official page is a JS shell / chain not yet observed ----
    "Google DeepMind": _pending("official careers page is client-rendered; board link "
                                "not in served HTML", domain="deepmind.google"),
    "Groq": _pending("groq.com/careers redirects to the homepage; no board link served",
                     domain="groq.com"),
    "Figure AI": _pending("official careers page served no ATS link", domain="figure.ai"),
    "Teradata": _pending("official careers page served no ATS link", domain="teradata.com"),
    "ThoughtSpot": {'endpoint': {'vendor': 'rippling', 'tenant': 'thoughtspot'},
     'domain': 'thoughtspot.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-06T00:14:28.510501Z',
     'career_url': 'https://thoughtspot.com/',
     'evidence_url': 'https://thoughtspot.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 48 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Two Sigma": {'endpoint': {'vendor': 'avature',
                  'tenant': 'careers.twosigma.com',
                  'host': 'careers.twosigma.com',
                  'site': 'careers',
                  'extra': {'listing_route': 'OpenRoles'}},
     'domain': 'twosigma.com',
     'industry': 'fintech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:35:16.247200Z',
     'career_url': 'https://twosigma.com/',
     'evidence_url': 'https://twosigma.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 66 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "DigitalOcean": {'endpoint': {'vendor': 'greenhouse', 'tenant': 'digitalocean98'},
     'domain': 'digitalocean.com',
     'industry': 'tech',
     'where': 'career_pages_catalog',
     'checked_at': '2026-11-05T23:41:50.775144Z',
     'career_url': 'https://www.digitalocean.com/careers/open-roles',
     'evidence_url': 'https://www.digitalocean.com/careers/open-roles',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 152 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Shopify": {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'shopify.com',
                  'host': 'shopify.com',
                  'extra': {'listing_url': 'https://www.shopify.com/careers'}},
     'domain': 'shopify.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-06T00:01:45.240401Z',
     'career_url': 'https://www.shopify.com/careers',
     'evidence_url': 'https://www.shopify.com/careers',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 25 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Supermicro": {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'jobs.supermicro.com',
                  'host': 'jobs.supermicro.com',
                  'extra': {}},
     'domain': 'supermicro.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:32:54.359419Z',
     'career_url': 'https://supermicro.com/',
     'evidence_url': 'https://supermicro.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 1000 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Nielsen": _pending("careers URL answered 404; NielsenIQ (crawled) is a different "
                        "company", domain="nielsen.com"),
    "Southern Company": _pending("only a DirectEmployers .jobs site "
                                 "(southerncompany.jobs) observed; employer ATS not "
                                 "established", domain="southerncompany.com"),
    "Burns & McDonnell": _pending("official link is burnsmcd.jobs (DirectEmployers); "
                                  "underlying ATS not established",
                                  domain="burnsmcd.com"),
    # --- power, second pass ----------------------------------------------
    "FirstEnergy": _added("firstenergycorp.com", _ep("oracle_orc", "fa-etjd-saasfaprod1", site="CX_1",
                         host="fa-etjd-saasfaprod1.fa.ocs.oraclecloud.com"),
                         "https://careers.firstenergycorp.com/",
                         note="careers.firstenergycorp.com is an ORC vanity front end; its "
                              "page names pod fa-etjd-saasfaprod1, site FirstEnergyCareers "
                              "in the hash route and CX_1 in the API config."),
    "Evergy": {'domain': 'evergy.com',
     'state': 'CHAIN',
     'plan': 'candidate',
     'endpoint': {'vendor': 'taleo',
                  'tenant': 'evergy',
                  'site': '',
                  'host': 'evergy.taleo.net',
                  'extra': {}},
     'where': 'seed',
     'industry': 'energy',
     'career_url': 'https://www.evergy.com/careers',
     'note': '2026-11-05: official careers page links '
             '/careersection/evergy_external_career_section/jobsearch.ftl?lang=en. Current Taleo '
             'reader returned 0 from an HTML shell with no resolved portal; zero is unverified, '
             'not empty. No seed added.',
     'checked_at': '2026-11-05T22:43:05.042653Z',
     'evidence_url': 'https://www.evergy.com/careers',
     'observation_outcome': 'unverified',
     'reason': '2026-11-05: official careers page links '
               '/careersection/evergy_external_career_section/jobsearch.ftl?lang=en. Current '
               'Taleo reader returned 0 from an HTML shell with no resolved portal; zero is '
               'unverified, not empty. No seed added.'},
    "PacifiCorp": _added("pacificorp.com", _ep("successfactors", "pacificorp",
                        host="careers.pacificorp.com"), "https://careers.pacificorp.com/"),
    "PPL": _added("pplweb.com", _ep("radancy", "pplweb", host="careers.pplweb.com"),
                 "https://www.pplweb.com/careers/",
                 note="The official page links careers-pplweb.icims.com, which now "
                      "redirects to careers.pplweb.com/jobs - an iCIMS Jibe front end "
                      "(observed 2026-10-21). Recorded as a move, read via /api/jobs."),
    "WEC Energy Group": _added("wecenergygroup.com", _ep("successfactors", "wecenergygroup",
                              host="careers.wecenergygroup.com"),
                              "https://careers.wecenergygroup.com/"),
    "NiSource": _added("nisource.com", _ep("workday", "nisource", site="NiSource", wd_host="wd1"),
                      "https://www.nisource.com/careers", where="workday_tenant_catalog"),
    "Arizona Public Service": _added("aps.com", _ep("successfactors", "aps", host="careers.aps.com"),
                                    "https://careers.aps.com/"),
    "CenterPoint Energy": _added("centerpointenergy.com", _ep("successfactors", "centerpointenergy",
                                host="careers.centerpointenergy.com"),
                                "https://careers.centerpointenergy.com/"),
    "Puget Sound Energy": _added("pse.com", _ep("successfactors", "pse", host="jobs.pse.com"),
                                "https://www.pse.com/en/careers",
                                note="pse.com/en/careers redirects to jobs.pse.com (RMK)."),
    "Constellation Energy": _added("constellationenergy.com", _ep("radancy", "constellationenergy",
                                  host="jobs.constellationenergy.com"),
                                  "https://jobs.constellationenergy.com/careers-home",
                                  note="iCIMS Jibe front end (careers-constellationenergy.icims.com)."),
    "Schweitzer Engineering Laboratories": _added("selinc.com", _ep("workday", "selinc", site="SEL",
                                                 wd_host="wd1"),
                                                 "https://selinc.com/company/careers/",
                                                 where="workday_tenant_catalog"),
    "S&C Electric": _added("sandc.com", _ep("oracle_orc", "ejia", site="CX_1001",
                          host="ejia.fa.us6.oraclecloud.com"), "https://www.sandc.com/en/careers/"),
    "Ulteig": _added("ulteig.com", _ep("ukg", "ULT1008ULTE",
                    site="71bc1da6-c7b0-4b37-9f7b-076d7d68c57b", host="recruiting2.ultipro.com"),
                    "https://ulteig.com/careers/"),
    "HDR": _added("hdrinc.com", _ep("taleo", "hdr", host="hdr.taleo.net"),
                 "https://www.hdrinc.com/careers",
                 note="Official page links hdr.taleo.net sections `ex` (external) and "
                      "`iam`; the provider reads the portal the zone publishes."),
    "Bechtel": _added("bechtel.com", _ep("phenom", "bechtel", host="jobs.bechtel.com"),
                     "https://jobs.bechtel.com/"),
    "Emerson": _added("emerson.com", _ep("oracle_orc", "hdjq", site="CX_1",
                     host="hdjq.fa.us2.oraclecloud.com"), "https://www.emerson.com/en-us/careers"),
    "Vertiv": _added("vertiv.com", _ep("oracle_orc", "egup", site="CX",
                    host="egup.fa.us2.oraclecloud.com"), "https://www.vertiv.com/en-us/about/careers/"),
    "First Solar": _added("firstsolar.com", _ep("oracle_orc", "fa-esbv-saasfaprod1", site="CX_1",
                         host="fa-esbv-saasfaprod1.fa.ocs.oraclecloud.com"),
                         "https://www.firstsolar.com/en/Careers",
                         note="Official page links several sites on one pod (CX_1, CX_4, "
                              "CX_7, CX_1001); CX_1 is the one validated here."),
    "Landis+Gyr": _added("landisgyr.com", _ep("successfactors", "landisgyr",
                        host="careers.landisgyr.com"),
                        "https://www.landisgyr.com/us/en/home/careers"),
    "Southwire": _added("southwire.com", _ep("successfactors", "southwire",
                       host="careers.southwire.com"), "https://www.southwire.com/careers"),
    "Westinghouse Electric": _added("westinghousenuclear.com", _ep("successfactors",
                                   "westinghousenuclear", host="careers.westinghousenuclear.com"),
                                   "https://westinghousenuclear.com/careers"),
    "Sempra": _blocked("sempra.com/careers answered 403 on 2026-10-21", domain="sempra.com"),
    "Tennessee Valley Authority": _blocked("tva.com/careers answered 403 on 2026-10-21",
                                           domain="tva.com"),
    "Littelfuse": _blocked("littelfuse.com/careers answered 403 on 2026-10-21",
                           domain="littelfuse.com"),
    "Avangrid": _blocked("avangrid.com/careers timed out on 2026-10-21", domain="avangrid.com"),
    "Oncor": _blocked("oncor.com careers page timed out on 2026-10-21", domain="oncor.com"),
    "Fluor": _blocked("careers.fluor.com is disallowed to our agent by robots.txt",
                      domain="fluor.com"),
    "Siemens": dict(
        plan="added", state="FRONTEND", domain="siemens.com", where="seed",
        endpoint=_ep("avature", "jobs.siemens.com", site="en_US/externaljobs",
                     host="jobs.siemens.com"),
        career_url="https://www.siemens.com/global/en/company/jobs.html",
        evidence_url="https://www.siemens.com/global/en/company/jobs.html",
        checked_at="2026-11-05T22:42:55.788294Z",
        note="2026-11-05: official careers page links exact Avature SearchJobs "
             "board. Live 150-second crawl read 516 distinct listings, 94 with US "
             "locations, and correctly flagged truncation. Board displays 999+; "
             "exact total unknown. Paging follows its own folderOffset links."),
    "Kiewit": {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'kiewitcareers.kiewit.com',
                  'host': 'kiewitcareers.kiewit.com',
                  'extra': {}},
     'domain': 'kiewit.com',
     'industry': 'engineering',
     'where': 'seed',
     'checked_at': '2026-11-05T23:33:36.779911Z',
     'career_url': 'https://kiewit.com/',
     'evidence_url': 'https://kiewit.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 995 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Stantec": dict(
        domain="stantec.com", state="CHAIN", plan="added", where="seed",
        industry="electrical_power",
        endpoint=_ep("directemployers_nlx", "stantec", site="usa", host="stantec.jobs"),
        career_url="https://www.stantec.com/en/careers",
        evidence_url="https://stantec.jobs/locations/usa/jobs/",
        checked_at="2026-11-05T23:52:57.574242Z",
        note="Official career chain to stantec.jobs. Served NLX frontend publishes "
             "the shared public API, X-Origin owner scope and location=usa. "
             "650 permitted location rows proved 300 distinct US requisitions. "
             "The final registered read on November 6 merged all 2,760 US "
             "location rows into 995 requisitions; onboarding's separate "
             "400-requisition probe remains explicitly budget-limited."),
    "Mott MacDonald": {'endpoint': {'vendor': 'custom_mottmac', 'tenant': 'mottmac', 'host': 'www.mottmac.com'},
     'domain': 'mottmac.com',
     'industry': 'engineering',
     'where': 'seed',
     'checked_at': '2026-11-06T00:15:41.459006Z',
     'career_url': 'https://mottmac.com/',
     'evidence_url': 'https://mottmac.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 1070 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Jacobs": _pending("jobs.jacobs.com does not resolve; current board not observed",
                       domain="jacobs.com"),
    "NRG Energy": {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'careers.nrgenergy.com',
                  'host': 'careers.nrgenergy.com',
                  'extra': {'search_path': '/nrg/search/'}},
     'domain': 'nrg.com',
     'industry': 'energy',
     'where': 'seed',
     'checked_at': '2026-11-05T23:35:07.582871Z',
     'career_url': 'https://nrg.com/',
     'evidence_url': 'https://nrg.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 75 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Enphase Energy": {'endpoint': {'vendor': 'custom_enphase', 'tenant': 'enphase'},
     'domain': 'enphase.com',
     'industry': 'energy',
     'where': 'seed',
     'checked_at': '2026-11-05T23:39:01.305764Z',
     'career_url': 'https://enphase.com/',
     'evidence_url': 'https://enphase.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 33 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    "Mitsubishi Electric Power Products": _pending("Greenhouse referenced but no board "
                                                   "token in served HTML", domain="meppi.com"),
    "Wabtec": _pending("careers.wabtec.com is a custom front end over SmartRecruiters; "
                       "company id not observed", domain="wabteccorp.com"),
    'TSMC': {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'ro.careers.tsmc.com',
                  'host': 'ro.careers.tsmc.com',
                  'extra': {}},
     'domain': 'tsmc.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:34:27.972547Z',
     'career_url': 'https://www.tsmc.com/static/english/careers/index.htm',
     'evidence_url': 'https://www.tsmc.com/static/english/careers/index.htm',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 339 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Teradyne': {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'jobs.teradyne.com',
                  'host': 'jobs.teradyne.com',
                  'extra': {}},
     'domain': 'teradyne.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:34:42.979461Z',
     'career_url': 'https://jobs.teradyne.com/viewalljobs/',
     'evidence_url': 'https://jobs.teradyne.com/viewalljobs/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 570 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Boston Consulting Group': {'endpoint': {'vendor': 'phenom', 'tenant': 'bcg', 'host': 'careers.bcg.com'},
     'domain': 'bcg.com',
     'industry': 'consulting',
     'where': 'seed',
     'checked_at': '2026-11-05T23:19:30.554525Z',
     'career_url': 'https://www.bcg.com/',
     'evidence_url': 'https://www.bcg.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 100 distinct requisitions; '
             'listing_truncated=True. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Riot Games': {'endpoint': {'vendor': 'greenhouse', 'tenant': 'riotgames'},
     'domain': 'riotgames.com',
     'industry': 'tech',
     'where': 'career_pages_catalog',
     'checked_at': '2026-11-05T23:19:36.160020Z',
     'career_url': 'https://www.riotgames.com/en/work-with-us',
     'evidence_url': 'https://www.riotgames.com/en/work-with-us',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 187 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Pydantic': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'pydantic.dev',
                  'host': 'pydantic.dev',
                  'extra': {'listing_url': 'https://pydantic.dev/about#join-the-team'}},
     'domain': 'pydantic.dev',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:19:36.361280Z',
     'career_url': 'https://pydantic.dev/careers',
     'evidence_url': 'https://pydantic.dev/careers',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 12 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Procore': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'careers.procore.com',
                  'host': 'careers.procore.com',
                  'extra': {'listing_url': 'https://careers.procore.com/jobs/search'}},
     'domain': 'procore.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:19:38.795445Z',
     'career_url': 'https://careers.procore.com/jobs/search',
     'evidence_url': 'https://careers.procore.com/jobs/search',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 110 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Etsy': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'careers.etsy.com',
                  'host': 'careers.etsy.com',
                  'extra': {'listing_url': 'https://careers.etsy.com/jobs/search'}},
     'domain': 'etsy.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:19:44.285393Z',
     'career_url': 'https://careers.etsy.com/home',
     'evidence_url': 'https://careers.etsy.com/home',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 30 distinct requisitions; '
             'listing_truncated=True. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Electronic Arts': {'endpoint': {'vendor': 'avature',
                  'tenant': 'jobs.ea.com',
                  'host': 'jobs.ea.com',
                  'site': 'en_US/careers',
                  'extra': {}},
     'domain': 'ea.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:35:24.781862Z',
     'career_url': 'https://jobs.ea.com/en_US/careers',
     'evidence_url': 'https://jobs.ea.com/en_US/careers',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 342 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Deloitte': {'endpoint': {'vendor': 'avature',
                  'tenant': 'apply.deloitte.com',
                  'host': 'apply.deloitte.com',
                  'site': 'en_US/careers?3_5_3=477%2C478%2C480&sort=relevancy',
                  'extra': {}},
     'domain': 'deloitte.com',
     'industry': 'consulting',
     'where': 'seed',
     'checked_at': '2026-11-05T23:35:54.890520Z',
     'career_url': 'https://www.deloitte.com/',
     'evidence_url': 'https://www.deloitte.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 19 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json. Two published members: entry-level 19 '
             'complete plus experienced 1120 partial at 180 seconds; 1139 distinct IDs across '
             'their disjoint captures. Owner must verify both member backlinks; this plan entry '
             'registers the primary entry-level member.'},
    'Oxide Computer': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'oxide.computer',
                  'host': 'oxide.computer',
                  'extra': {'listing_url': 'https://oxide.computer/careers'}},
     'domain': 'oxide.computer',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-05T23:39:06.722362Z',
     'career_url': 'https://oxide.computer/careers',
     'evidence_url': 'https://oxide.computer/careers',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 15 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'KPMG US': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'kpmguscareers.com',
                  'host': 'kpmguscareers.com',
                  'extra': {'listing_url': 'https://www.kpmguscareers.com/job-search/',
                            'pagination_param': 'spage'}},
     'domain': 'kpmg.com',
     'industry': 'consulting',
     'where': 'seed',
     'checked_at': '2026-11-06T00:00:06.338893Z',
     'career_url': 'https://kpmg.com/us/en/home/careers.html',
     'evidence_url': 'https://kpmg.com/us/en/home/careers.html',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 692 distinct requisitions; '
             'listing_truncated=True. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'Deel': {'endpoint': {'vendor': 'careers_page',
                  'tenant': 'deel.com',
                  'host': 'deel.com',
                  'extra': {'listing_url': 'https://www.deel.com/careers/'}},
     'domain': 'deel.com',
     'industry': 'tech',
     'where': 'seed',
     'checked_at': '2026-11-06T00:01:43.932298Z',
     'career_url': 'https://www.deel.com/careers/',
     'evidence_url': 'https://www.deel.com/careers/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 251 distinct requisitions; '
             'listing_truncated=False. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
    'EY': {'endpoint': {'vendor': 'successfactors',
                  'tenant': 'careers.ey.com',
                  'host': 'careers.ey.com',
                  'extra': {'search_path': '/ey/search/'}},
     'domain': 'ey.com',
     'industry': 'consulting',
     'where': 'seed',
     'checked_at': '2026-11-06T00:06:33.887876Z',
     'career_url': 'https://www.ey.com/',
     'evidence_url': 'https://www.ey.com/',
     'state': 'CHAIN',
     'plan': 'added',
     'note': '2026-11-05 public provider validation read 1974 distinct requisitions; '
             'listing_truncated=True. Exact official link/config chain and bounds: '
             'docs/coverage/research-evidence-2026-11.json.'},
}

