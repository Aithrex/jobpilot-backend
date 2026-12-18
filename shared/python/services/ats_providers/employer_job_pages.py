"""Employer-specific fields for job_sitemap. Pure parsing, no network or JS execution."""
import json
import re
from datetime import datetime
from html import unescape
from urllib.parse import urljoin, urlsplit

from lxml import html

from .own_site import _ld_identifier, ld_postings

HOSTS = {
    "asml": "www.asml.com",
    "parsons": "jobs.parsons.com",
    "ineos": "careers.ineos.com",
    "huntington": "huntington-careers.com",
    "erickson": "www.ericksonseniorlivingcareers.com",
}


def _workday_id(body, board, pattern):
    """Read only this board's job link. Reposts can add a numeric suffix."""
    match = re.search(r'https://' + re.escape(board) + r'/job/[^"\'<>\s?#]+_(' + pattern +
                      r')(?:-\d+)?(?:/apply)?(?=["\'\s?#]|$)', body)
    return match.group(1) if match else ""


def _posting(title, description, ident, date, city, country, employment, employer):
    return {"title": title, "description": description, "identifier": {"value": ident},
            "datePosted": date, "employmentType": employment,
            "hiringOrganization": {"name": employer},
            "jobLocation": {"address": {"addressLocality": city, "addressCountry": country}}}


def _asml(body):
    marker = re.search(r'<script\b[^>]*\bid="__NEXT_DATA__"[^>]*>\s*', body)
    if not marker:
        return None
    try:
        data, _ = json.JSONDecoder().raw_decode(body, marker.end())
        job = data["props"]["pageProps"]["jobData"]
    except (KeyError, ValueError, TypeError, RecursionError):
        return None
    if not isinstance(job, dict) or job.get("status") != "Open" or job.get("source") != "workday":
        return None
    req = _workday_id(str(job.get("applyUrl")), "asml.wd3.myworkdayjobs.com/ASMLEXT1", r"J-\d+")
    if not req or req != job.get("id"):
        return None
    description = job.get("descriptionExternal")
    experience = job.get("experienceLevel")
    if (description and job.get("technicalField") == ["Software"]
            and isinstance(experience, list) and len(experience) == 1
            and re.fullmatch(r"\d{1,2}[-–]\d{1,2} years?", str(experience[0]))):
        description = f"Work experience {experience[0]} Technical field Software\n{description}"
    return _posting(job.get("displayJobTitle"), description, req,
                    job.get("datePosted"), job.get("location"), "", job.get("timeType"), "ASML")


def _parsons(body):
    # The site constructs its JobPosting in JS. Read string literals only.
    def field(name):
        marker = re.search(r"\bvar\s+" + name + r'\s*=\s*(?=")', body)
        if not marker:
            return ""
        try:
            value, _ = json.JSONDecoder(strict=False).raw_decode(body, marker.end())
            return unescape(value)
        except ValueError:
            return ""

    req = _workday_id(body, "parsons.wd5.myworkdayjobs.com/Search", r"R\d+")
    if not req or req != field("requisitionId"):
        return None
    place = ", ".join(filter(None, [field("addressLocality"), field("addressRegion")]))
    return _posting(field("jobTitle"), field("jobDescriptionHtml"), req, field("postedDate"),
                    place, field("addressCountry"), field("employmentType"), "Parsons")


def _regeneron(body, board):
    doc = html.fromstring(body)
    titles = doc.xpath("//h1")
    sections = doc.xpath('//h2[normalize-space(.)="The role"]/following-sibling::div[1]')
    dates = doc.xpath('//meta[@property="article:published_time"]/@content')
    if not titles or not sections or not dates:
        return None
    fields = {}
    for li in titles[0].xpath("following::ul[1]/li"):
        key, _, value = " ".join(li.itertext()).partition(":")
        fields[key.strip()] = value.strip()
    req = fields.get("Req ID")
    if not req or not any(_workday_id(url, board, r"R\d+") == req for url in doc.xpath("//a/@href")):
        return None
    return _posting(titles[0].text_content(), html.tostring(sections[0], encoding="unicode", with_tail=False),
                    req, dates[0], fields.get("Location"), "", fields.get("Contract"), "Regeneron")


def featured_urls(base, body):
    """Collect only direct, same-origin job links, never the search widget."""
    if not body.strip():
        return []
    host = urlsplit(base).netloc
    pattern = r"/en/jobs/r\d+/[A-Za-z0-9_-]+/?" if host == "careers.regeneron.com" else r"/job/\d+/[A-Za-z0-9_-]+/?"
    urls = {}
    for href in html.fromstring(body).xpath("//a/@href"):
        try:
            target = urlsplit(urljoin(base, href))
        except ValueError:
            continue
        if target.scheme != "https" or target.netloc != host:
            continue
        if re.fullmatch(pattern, target.path):
            urls[urljoin(base, target.path)] = ""
    return list(urls.items())


def posting(tenant, body, featured_board=None):
    """Return one JobPosting with a verified requisition, or no usable record."""
    if tenant == "asml":
        return _asml(body)
    if tenant == "parsons":
        return _parsons(body)
    if tenant == "regeneron" and featured_board:
        return _regeneron(body, featured_board)
    rows = ld_postings(body)
    if len(rows) != 1:
        return None
    ld = rows[0]
    if featured_board:
        ident = _ld_identifier(ld)
        if not ident or not featured_board.startswith(tenant + "."):
            return None
        # Some pages put the apply URL in an escaped JSON string. Local ids
        # for openings on other systems (e.g. PracticeMatch) are not portable.
        if _workday_id(body.replace(r"\/", "/"), featured_board, re.escape(ident)):
            return ld
        return None
    if tenant == "erickson":
        org = ld.get("hiringOrganization")
        if (isinstance(org, dict) and org.get("name") == "Erickson Senior Living"
                and re.fullmatch(r"R\d+", _ld_identifier(ld))):
            return ld
        return None
    if tenant == "huntington":
        # Their JSON-LD identifier is a local UUID, not the Workday requisition.
        req = _workday_id(body, "huntington.wd12.myworkdayjobs.com/HNBcareers", r"R\d+")
        try:
            ld["datePosted"] = datetime.strptime(str(ld.get("datePosted")), "%m/%d/%Y").date().isoformat()
        except ValueError:
            return None
    elif tenant == "ineos":
        # Only some divisions advertise via Workday.
        req = _workday_id(body, "ineos.wd503.myworkdayjobs.com/INEOScareers", r"REQ-\d+")
        if req:
            # The JSON-LD has only the first 160 characters and the country.
            page = html.fromstring(body)
            sections = page.find_class("s-wysiwyg")
            if sections:
                ld["description"] = html.tostring(sections[0], encoding="unicode", with_tail=False)
            places = page.xpath('//aside//span[normalize-space(.)="Location"]/following-sibling::text()[1]')
            if places and places[0].strip():
                ld["jobLocation"] = {"address": {"addressLocality": places[0].strip()}}
    else:
        return None
    return dict(ld, identifier={"value": req}) if req else None
