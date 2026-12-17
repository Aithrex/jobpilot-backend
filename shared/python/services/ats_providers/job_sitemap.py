"""An employer's own careers site, read from its sitemap (`job_sitemap`).

Why this exists
---------------
Since 2026-11-14 Workday's career sites challenge our crawler, and we do not
get past that wall. Many large Workday employers also run their OWN branded
careers site (Radancy TalentBrew, Paradox, Phenom, a custom build) that lists
the same requisitions and hands the applicant to Workday to apply. Those sites
publish two things for search engines that make a generic reader possible:

  * a sitemap listing every job page (TalentBrew does this even where its
    `/search-jobs/` Ajax route is disallowed in robots.txt), and
  * a schema.org `JobPosting` on each job page, for Google for Jobs, whose
    `identifier` is the Workday requisition number (Sysco `R278661`,
    Capital One `R1007349`, measured 2026-12-10).

The same cache and pacing also serve a few hand-verified exceptions.
Snap publishes the index on /jobs. Other employers expose only featured
jobs or a first results page, which always leave the listing incomplete.
See employer_job_pages for the site-specific fields and identity checks.

How a run works
---------------
1. robots.txt, then the sitemaps it names (or `/sitemap.xml`), following a
   sitemap index. Only URLs on the member's own host whose path matches the
   member's job pattern are kept. That list is the census of current jobs.
2. A job page is fetched ONCE. What it said is kept in the injected
   `ctx.options["page_cache"]` (the crawler supplies a Mongo-backed one,
   `services/job_sitemap_cache.py`), so later runs list it with no request.
3. New pages are fetched newest first (by `lastmod`, then by the trailing
   number most job URLs end in), at most `PAGES_PER_RUN` per run. A board of
   4,000 jobs therefore fills in over a few hours and then costs one sitemap
   read per run.
4. Only when every URL in the sitemap has been read is the listing complete.
   Until then `ctx.listing_truncated` is set, so the crawler closes nothing.
   Once complete, a job that leaves the sitemap is a job the employer took
   down, and the crawler's normal close applies.

Identity
--------
With `extra.requisition_ids` (the Workday employers), `source_job_id` is the
JobPosting `identifier`, or failing that the requisition in the page's link
to Workday, and the endpoint's `tenant` is the employer's WORKDAY tenant. The
feed's `(tenant, requisition)` key then shows one card when an old Workday
copy is still stored. Without it, the id is the URL's trailing number.

What it never does
------------------
* Fetch off the member's host. The crawler pins this vendor to its own host
  (`job_ingest_worker._own_site_host`), and the reader filters URLs too.
* Fetch any Workday host. A Workday URL is only ever read out of a page.
* Retry a challenge. A 403/429 or a challenge page raises `ChallengeError`.
"""
from __future__ import annotations

import re
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

from services.ats_providers import employer_job_pages, snap_careers
from services.ats_providers.base import (
    AtsProvider, ChallengeError, CrawlPolicy, DATE_EXACT, DATE_UNKNOWN,
    STATUS_BLOCKED, STATUS_CANDIDATE, STATUS_EMPTY, STATUS_VALIDATED,
    Endpoint, FetchContext, RawJob, ValidationResult,
)
from services.ats_providers.registry import register
from services.ats_providers.util import html_to_text, looks_remote

VENDOR = "job_sitemap"

#: New job pages fetched per run. The member budget bounds it again in time.
PAGES_PER_RUN = 60
#: Sitemap documents read per run (an index plus its children).
MAX_SITEMAPS = 12
#: Bump when `read_page` learns to read a page shape it could not before. A
#: cached "not a job" verdict from an older reader is then read again on the
#: next run instead of waiting out RECHECK_DAYS (a "job" verdict is kept).
#: 2 = Phenom embedded job + labelled pages + hollow JSON-LD (2026-12-11).
READER_VERSION = 2
#: How long a cached page is trusted before it is read again. A posting's
#: text rarely changes; its presence is what the sitemap re-proves every run.
RECHECK_DAYS = 14

#: Default job-page shape: a path segment naming a job, then more path.
DEFAULT_JOB_PATH = r"/(?:job|jobs|job-details|position|positions|opening|requisition)/[^?#]+"
_NOT_JOB = re.compile(r"/(?:search-jobs|saved-jobs|category|categories|location|locations|"
                      r"business|employment|benefits|events?|blog|talent-?community)(?:/|$)", re.I)
_WORKDAY_HOST = re.compile(r"(^|\.)(myworkdayjobs|myworkdaysite|myworkday|workday)\.com$", re.I)
_WORKDAY_REQ = re.compile(
    r"https?://[a-z0-9.-]*myworkday(?:jobs|site)\.com/[^\s\"'<>]*?_([A-Za-z]{0,4}-?\d[\w-]{2,20})"
    r"(?:/apply|[?\"'<\s/]|$)", re.I)
_TRAILING_NUM = re.compile(r"(\d{3,})/?$")

#: Used when no cache is injected (scripts, tests): lives for the process.
_PROCESS_CACHE: Dict[str, Dict[str, Any]] = {}
_PROCESS_LOCK = threading.Lock()


class _DictCache:
    def __init__(self, member_key: str) -> None:
        self.member_key = member_key

    def load(self) -> Dict[str, Dict[str, Any]]:
        prefix = self.member_key + "|"
        with _PROCESS_LOCK:
            return {k[len(prefix):]: dict(v) for k, v in _PROCESS_CACHE.items()
                    if k.startswith(prefix)}

    def put(self, url: str, entry: Dict[str, Any]) -> None:
        with _PROCESS_LOCK:
            _PROCESS_CACHE[f"{self.member_key}|{url}"] = dict(entry)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except ValueError:
        return ""


def _bare(host: str) -> str:
    return host[4:] if host.startswith("www.") else host


def parse_sitemap(xml_text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """`(kind, [(loc, lastmod)])`; kind is `index`, `urlset` or ``.

    Tolerates a UTF-8 BOM (TalentBrew), mojibake before the first `<`, and a
    body cut short by a size cap: what arrived is still read."""
    text = xml_text or ""
    start = text.find("<")
    text = text[start:] if start > 0 else text
    head = text[:500].lower()
    kind = "index" if "<sitemapindex" in head else ("urlset" if "<urlset" in head else "")
    out: List[Tuple[str, str]] = []
    try:
        root = ElementTree.fromstring(text.encode("utf-8", "ignore"))
        for node in root:
            loc = mod = ""
            for child in node:
                name = child.tag.rsplit("}", 1)[-1].lower()
                if name == "loc":
                    loc = (child.text or "").strip()
                elif name == "lastmod":
                    mod = (child.text or "").strip()
            if loc:
                out.append((loc, mod))
        return kind, out
    except ElementTree.ParseError:
        pass
    for block in re.findall(r"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", text, re.S | re.I):
        loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", block, re.I)
        mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", block, re.I)
        if loc:
            out.append((loc.group(1), mod.group(1) if mod else ""))
    return kind, out


def _robots_sitemaps(robots_txt: str) -> List[str]:
    return [m.group(1) for m in re.finditer(r"(?im)^\s*sitemap\s*:\s*(\S+)", robots_txt or "")]


def _newest_first(item: Tuple[str, str]) -> Tuple[str, int]:
    url, lastmod = item
    m = _TRAILING_NUM.search(urlparse(url).path)
    return (lastmod or "", int(m.group(1)) if m else 0)


def requisition_from_page(ld: Dict[str, Any], body: str) -> str:
    """The Workday requisition: the JobPosting identifier, else the `_R123`
    on the page's own link to Workday."""
    from services.ats_providers.own_site import _ld_identifier
    ident = _ld_identifier(ld) if ld else ""
    if ident:
        return ident
    m = _WORKDAY_REQ.search(body or "")
    return _bare_requisition(m.group(1)) if m else ""


def _bare_requisition(req: str) -> str:
    """`R39892-1` -> `R39892`. A reposted Workday requisition's LINK gains a
    `-N` suffix, but the crawl stored the listing's bare number
    (`bulletFields[0]`), and the feed merges on that. `R-118759` keeps its
    hyphen: the suffix is one or two digits, never the number itself."""
    return re.sub(r"(?<=\d)-\d{1,2}$", "", req or "")


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def _iso_date(raw: str) -> str:
    """An ISO date from the shapes careers sites print, or `` (never now())."""
    text = (raw or "").strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)
    if m:
        y, mo, d = map(int, m.groups())
    else:
        m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", text)
        if not m or m.group(1).lower() not in _MONTHS:
            return ""
        y, mo, d = int(m.group(3)), _MONTHS[m.group(1).lower()], int(m.group(2))
    try:
        return datetime(y, mo, d, tzinfo=timezone.utc).isoformat()
    except ValueError:
        return ""


def _hollow(ld: Dict[str, Any]) -> bool:
    """A JobPosting with no real description: empty, the literal "None"
    (Avature has published that), or just the title again. Its page is then
    read by the other readers, and the JobPosting is kept only if they fail."""
    text = html_to_text(str(ld.get("description") or "")).strip()
    title = str(ld.get("title") or "").strip().lower()
    return len(text) < 200 or text.lower() in ("none", "null", "n/a", title)


def phenom_job(body: str) -> Dict[str, Any]:
    """The job Phenom embeds in its own page (`phApp.ddo.jobDetail.data.job`).

    Phenom sites that publish no JobPosting still render every job page from
    this object: title, requisition, posting date, place and the full
    description (PNC, Michaels; measured 2026-12-11)."""
    import json
    i = (body or "").find("phApp.ddo")
    if i < 0:
        return {}
    start = body.find("{", i)
    if start < 0 or start - i > 40:
        return {}
    try:
        ddo, _ = json.JSONDecoder(strict=False).raw_decode(body[start:])
    except ValueError:
        return {}
    job = (((ddo.get("jobDetail") or {}).get("data") or {}).get("job") or {}) if isinstance(ddo, dict) else {}
    if not isinstance(job, dict):
        return {}
    title = re.sub(r"\s+", " ", str(job.get("title") or "")).strip()[:300]
    description = html_to_text(str(job.get("description") or ""))[:15000]
    if not title or len(description) < 200:
        return {}
    posted = _iso_date(str(job.get("postedDate") or job.get("dateCreated") or ""))
    return {
        "title": title,
        "location": str(job.get("cityStateCountry") or job.get("location") or "")[:200],
        "country": str(job.get("country") or "")[:80],
        "posted_at": posted,
        "raw_posted": str(job.get("postedDate") or "")[:40],
        "employment_type": str(job.get("type") or job.get("employeeType") or "")[:80],
        "description": description,
        "requisition": str(job.get("jobRequisitionId") or job.get("reqId") or job.get("jobId") or "")[:80],
        "hiring_org": str(job.get("companyName") or "")[:120],
        "remote": bool(job.get("isRemote")) and str(job.get("isRemote")).lower() != "false",
        "format": "phenom_ddo",
    }


_DROP_BLOCKS = re.compile(r"<(script|style|noscript|svg|header|nav|footer|form|iframe)\b.*?</\1\s*>",
                          re.S | re.I)
_LABEL = r"(?im)^\s*{label}\s*:?\s*$\n\s*(.+?)\s*$|^\s*{label}\s*:\s*(.+?)\s*$"


def _labelled(text: str, *labels: str) -> str:
    for label in labels:
        m = re.search(_LABEL.format(label=label), text)
        if m:
            return (m.group(1) or m.group(2) or "").strip()
    return ""


def _meta(body: str, name: str) -> str:
    m = re.search(r'<meta[^>]+(?:property|name)=["\']%s["\'][^>]+content=["\']([^"\']*)' % re.escape(name),
                  body, re.I)
    return m.group(1).strip() if m else ""


_URL_REQ = re.compile(r"/jobs?/(r[-_]?\d{4,}(?:[-_]\d+)?)(?:/|$)", re.I)


def _page_title(body: str) -> str:
    """The page's own title from og:title or <title>, with the site name and
    a trailing requisition number cut off: "Hospice Aide Full-time - 2026-60369
    - Compassus Careers" -> "Hospice Aide Full-time"."""
    from html import unescape
    raw = _meta(body, "og:title")
    if not raw:
        m = re.search(r"<title[^>]*>(.*?)</title>", body or "", re.S | re.I)
        raw = m.group(1) if m else ""
    title = re.sub(r"\s+", " ", unescape(raw)).strip().split(" | ")[0]
    title = re.sub(r"\s+[-\u2013]\s+[^-\u2013]*\bcareers?\b.*$", "", title, flags=re.I)
    title = re.sub(r"\s+[-\u2013]\s+[A-Za-z]{0,4}-?\d[\w-]*$", "", title)
    return title.strip()


def labelled_job(body: str, url: str = "") -> Dict[str, Any]:
    """A job page with no structured data at all, read only where the page
    itself proves it is ONE job: it carries a link to its Workday posting
    (the requisition), a heading that is the page's own title, and a body of
    real length. Place and date come only from fields the page LABELS
    ("Location", "Date Posted", ...); missing ones stay empty."""
    from html import unescape
    m = _WORKDAY_REQ.search(body or "")
    requisition = m.group(1) if m else ""
    if not requisition:
        # Clinch-built sites put the Workday requisition in their own path
        # (`/en/jobs/r342366/...`) and link Workday only to its login page.
        m = _URL_REQ.search(urlparse(url).path) if url else None
        if not m:
            return {}
        requisition = "R" + re.sub(r"^[rR][-_]?", "", m.group(1)) if re.match(r"[rR]\d", m.group(1)) \
            else m.group(1).upper()
    og_title = unescape(_meta(body, "og:title"))
    clean = _DROP_BLOCKS.sub(" ", body)
    h1s = [re.sub(r"\s+", " ", html_to_text(h)).strip() for h in re.findall(r"<h1[^>]*>(.*?)</h1>", clean, re.S | re.I)]
    title = ""
    for h in h1s:
        if h and (not og_title or h.lower() in og_title.lower() or og_title.lower() in h.lower()):
            title = h
            break
    if title:
        start = clean.lower().find("<h1")
    else:
        # No usable heading: the page's own title, and the text from where
        # that title first appears in the body.
        title = _page_title(body)
        body_at = clean.lower().find("<body")
        text_all = clean[body_at if body_at >= 0 else 0:]
        at = text_all.find(title) if title else -1
        start = -1 if at < 0 else (body_at if body_at >= 0 else 0) + at
    if not title or len(title) > 200 or start < 0:
        return {}
    text = html_to_text(clean[start:])
    if len(text) < 600:
        return {}
    location = _labelled(text, "Locations?", "Job Location", "Primary Location", "Work Location")
    raw_date = _labelled(text, "Date Posted", "Posted Date", "Posted", "Published", "Posting Date")
    return {
        "title": title[:300],
        "location": location[:200],
        "country": "",
        "posted_at": _iso_date(raw_date),
        "raw_posted": raw_date[:40],
        "employment_type": _labelled(text, "Job Type", "Employment Type", "Contract Type")[:80],
        "description": text[:15000],
        "requisition": _bare_requisition(requisition),
        "hiring_org": "",
        "remote": False,
        "format": "labelled_html",
    }


class JobSitemapProvider(AtsProvider):
    vendor = VENDOR
    label = "Employer careers site (sitemap)"
    termless = True
    has_detail = False
    date_confidence = DATE_EXACT
    slug_probe = False
    readiness_note = ("Reads the employer's own sitemap and each job page's schema.org "
                      "JobPosting, once per page; never fetches off the member's host.")
    policy = CrawlPolicy(
        min_interval=1.0, jitter=0.2, max_concurrency=1, timeout=20.0,
        detail_timeout=12.0, page_size=PAGES_PER_RUN, max_pages=MAX_SITEMAPS,
        challenge_statuses=frozenset({403, 429, 503}),
        challenge_markers=("just a moment", "cf-chl-", "verify you are human",
                           "px-captcha", "pardon our interruption",
                           "_incapsula_resource", "attention required"),
    )

    # -- configuration --------------------------------------------------
    @staticmethod
    def _job_path(endpoint: Endpoint) -> re.Pattern:
        raw = str((endpoint.extra or {}).get("job_path") or DEFAULT_JOB_PATH)
        return re.compile(raw, re.I)

    @staticmethod
    def _cache(endpoint: Endpoint, ctx: FetchContext):
        cache = ctx.options.get("page_cache")
        return cache if cache is not None else _DictCache(endpoint.member_key)

    def board_url(self, endpoint: Endpoint) -> str:
        if snap_careers.matches(endpoint):
            return snap_careers.INDEX
        if endpoint.host == "careers.regeneron.com":
            return "https://careers.regeneron.com/en/jobs/"
        return f"https://{endpoint.host}/" if endpoint.host else ""

    def _own(self, endpoint: Endpoint, url: str) -> bool:
        h = _bare(_host(url))
        own = _bare((endpoint.host or "").lower())
        return bool(own) and (h == own or h.endswith("." + own)) and not _WORKDAY_HOST.search(h) \
            and url.lower().startswith("https://")

    # -- fetching -------------------------------------------------------
    def _robots(self, endpoint: Endpoint, ctx: FetchContext) -> Tuple[RobotFileParser, str]:
        key = "_job_sitemap_robots"
        cache = ctx.options.setdefault(key, {})
        origin = f"https://{endpoint.host}"
        if origin not in cache:
            status, body = ctx.get_text(origin + "/robots.txt", timeout=self.policy.timeout,
                                        vendor=self.vendor)
            if self.policy.is_challenge(status, body or ""):
                raise ChallengeError(self.vendor, status, "robots refusal")
            if status not in (200, 404, 410):
                raise ChallengeError(self.vendor, status, "robots unverified")
            cache[origin] = body if status == 200 else ""
            ctx.options["_job_sitemap_last_read"] = time.monotonic()
        parser = RobotFileParser()
        parser.parse((cache[origin] or "").splitlines())
        return parser, cache[origin] or ""

    def _get(self, url: str, endpoint: Endpoint, ctx: FetchContext, robots: RobotFileParser,
             timeout: float) -> Tuple[Optional[int], str]:
        if not self._own(endpoint, url):
            return None, ""
        from services import web_bot_auth
        if not web_bot_auth.robots_allows(robots, url):
            return None, ""
        delay = max(robots.crawl_delay(token) or 0 for token in web_bot_auth.ROBOTS_TOKENS)
        if delay > self.policy.timeout:
            return None, ""  # never block an entire worker on a long robots delay
        if delay > self.policy.min_interval:
            remaining = ctx.options.get("_job_sitemap_last_read", 0) + delay - time.monotonic()
            if remaining > 0:
                if time.monotonic() + remaining >= ctx.deadline or ctx.should_stop():
                    return None, ""
                if ctx.stop is not None and hasattr(ctx.stop, "wait"):
                    if ctx.stop.wait(remaining):
                        return None, ""
                else:
                    time.sleep(remaining)
        status, body = ctx.get_text(url, timeout=timeout, vendor=self.vendor)
        ctx.options["_job_sitemap_last_read"] = time.monotonic()
        if self.policy.is_challenge(status, body or ""):
            raise ChallengeError(self.vendor, status)
        return status, body or ""

    def job_urls(self, endpoint: Endpoint, ctx: FetchContext) -> Tuple[List[Tuple[str, str]], bool]:
        """`([(url, lastmod)], complete)` from the member's sitemaps."""
        robots, robots_txt = self._robots(endpoint, ctx)
        if snap_careers.matches(endpoint):
            status, body = self._get(snap_careers.INDEX, endpoint, ctx, robots, self.policy.timeout)
            return snap_careers.listing(body, ctx) if status == 200 else ([], False)
        extra = endpoint.extra or {}
        if extra.get("featured_board"):
            base = self.board_url(endpoint)
            status, body = self._get(base, endpoint, ctx, robots, self.policy.timeout)
            links = employer_job_pages.featured_urls(base, body) if status == 200 else []
            return links, False  # rotation off the homepage is not a closure
        queue = [u for u in (extra.get("sitemaps") or _robots_sitemaps(robots_txt))
                 if self._own(endpoint, u)]
        if not queue:
            queue = [f"https://{endpoint.host}/sitemap.xml"]
        pattern = self._job_path(endpoint)
        seen, found, complete, read = set(), {}, True, 0
        while queue:
            url = queue.pop(0)
            if url in seen:
                continue
            seen.add(url)
            if read >= MAX_SITEMAPS or ctx.should_stop():
                complete = False
                break
            read += 1
            status, body = self._get(url, endpoint, ctx, robots, self.policy.timeout)
            if status != 200:
                complete = False
                continue
            kind, locs = parse_sitemap(body)
            if body and "</urlset>" not in body[-200:] and "</sitemapindex>" not in body[-200:]:
                complete = False            # cut short: a lower bound, not a census
            if kind == "index":
                children = [loc for loc, _ in locs if self._own(endpoint, loc)]
                children.sort(key=lambda u: 0 if re.search(r"job|career|posting", u, re.I) else 1)
                queue = children + queue
                continue
            for loc, mod in locs:
                # INEOS advertises HTTP links in XML. Only request the HTTPS equivalent.
                if endpoint.host == "careers.ineos.com" and loc.startswith("http://careers.ineos.com/"):
                    loc = "https:" + loc[5:]
                if not self._own(endpoint, loc):
                    continue
                path = urlparse(loc).path
                if pattern.search(path) and not _NOT_JOB.search(path):
                    found.setdefault(loc, mod)
        ctx.options["job_sitemap_sitemaps_read"] = read
        if not found and employer_job_pages.HOSTS.get(endpoint.tenant) == endpoint.host:
            complete = False  # a changed path pattern must not retire the board
        return list(found.items()), complete

    def read_page(self, url: str, endpoint: Endpoint, ctx: FetchContext,
                  robots: RobotFileParser) -> Dict[str, Any]:
        """What one job page says, as a cache entry. Never raises for a page
        that is merely not a job; a challenge still raises."""
        from services.ats_providers.own_site import _ld_date, _ld_location, ld_postings
        status, body = self._get(url, endpoint, ctx, robots, self.policy.detail_timeout)
        entry: Dict[str, Any] = {"checked_at": _now().isoformat(), "status": status or 0,
                                 "reader": READER_VERSION}
        if snap_careers.matches(endpoint):
            job = snap_careers.detail(url, body, ctx) if status == 200 else None
            if not job or not _iso_date(job["raw_posted"]):
                return dict(entry, kind="error")
            return dict(entry, **job, posted_at=_iso_date(job["raw_posted"]))
        if status in (404, 410):
            entry["kind"] = "gone"
            return entry
        if status != 200:
            entry["kind"] = "error"
            return entry
        featured = (endpoint.extra or {}).get("featured_board")
        custom = bool(featured) or employer_job_pages.HOSTS.get(endpoint.tenant) == endpoint.host
        if custom:
            ld = employer_job_pages.posting(endpoint.tenant, body, featured)
            if not ld or _hollow(ld):
                other_division = endpoint.tenant == "ineos" and "myworkdayjobs.com" not in body and ld_postings(body)
                return dict(entry, kind="no_jobposting" if other_division else "error")
            postings = [ld]
        else:
            postings = [ld for ld in ld_postings(body) if not _hollow(ld)] or \
                ([] if (phenom_job(body) or labelled_job(body, url)) else ld_postings(body)[:1])
        if not postings:
            # Not every careers site publishes a schema.org JobPosting. Two
            # other shapes carry the same job, tried in order of how much we
            # can trust them; neither ever guesses a title or a requisition.
            found = phenom_job(body) or labelled_job(body, url)
            if not found:
                entry["kind"] = "no_jobposting"
                return entry
            entry.update(found)
            entry["kind"] = "job"
            if not entry.get("requisition"):
                entry["requisition"] = requisition_from_page({}, body)
            return entry
        ld = postings[0]
        title = re.sub(r"\s+", " ", str(ld.get("title") or "")).strip()[:300]
        if not title:
            entry["kind"] = "no_jobposting"
            return entry
        location, country = _ld_location(ld)
        if custom:
            raw_posted = str(ld.get("datePosted") or "")
            posted = _iso_date(raw_posted)
            if not posted:
                return dict(entry, kind="error")
        else:
            posted, raw_posted = _ld_date(ld)
        employment = ld.get("employmentType") or ""
        employment = ", ".join(map(str, employment)) if isinstance(employment, list) else str(employment)
        org = ld.get("hiringOrganization")
        entry.update({
            "kind": "job",
            "title": title,
            "location": location,
            "country": country,
            "posted_at": posted or "",
            "raw_posted": raw_posted or "",
            "employment_type": employment[:80],
            "description": html_to_text(str(ld.get("description") or ""))[:15000],
            "requisition": requisition_from_page(ld, body),
            "hiring_org": str(org.get("name") or "")[:120] if isinstance(org, dict) else "",
            "remote": str(ld.get("jobLocationType") or "").upper() == "TELECOMMUTE",
        })
        return entry

    # -- the provider contract ------------------------------------------
    def _row(self, url: str, entry: Dict[str, Any], endpoint: Endpoint) -> Optional[RawJob]:
        if entry.get("kind") != "job":
            return None
        req_ids = bool((endpoint.extra or {}).get("requisition_ids"))
        m = _TRAILING_NUM.search(urlparse(url).path)
        rid = (entry.get("requisition") if req_ids else "") or (m.group(1) if m else "")
        rid = re.sub(r"[^A-Za-z0-9._-]", "", str(rid))[:80]
        if not rid:
            return None
        posted = entry.get("posted_at") or ""
        return RawJob(
            source_job_id=rid, title=entry["title"], apply_url=url,
            location=entry.get("location") or "", country=entry.get("country") or "",
            posted_at=posted, date_confidence=DATE_EXACT if posted else DATE_UNKNOWN,
            raw_posted_text=entry.get("raw_posted") or "",
            description=entry.get("description") or "",
            employment_type=entry.get("employment_type") or "",
            remote=True if entry.get("remote") else looks_remote(entry["title"], entry.get("location")),
            extra={"careers_site": endpoint.host,
                   "locations": entry.get("locations") or [],
                   "hiring_organization": entry.get("hiring_org") or ""},
        )

    def list_jobs(self, endpoint: Endpoint, ctx: FetchContext) -> Iterator[RawJob]:
        if not endpoint.host or ctx.should_stop():
            ctx.listing_truncated = True
            return
        urls, complete = self.job_urls(endpoint, ctx)
        robots, _ = self._robots(endpoint, ctx)
        cache = self._cache(endpoint, ctx)
        known = cache.load()
        stale_before = _now().timestamp() - RECHECK_DAYS * 86400
        ready: List[Tuple[str, Dict[str, Any]]] = []
        todo: List[Tuple[str, str]] = []
        for url, mod in urls:
            entry = known.get(url)
            if entry and snap_careers.matches(endpoint) and (
                entry.get("requisition") != ctx.options["snap_requisitions"].get(url)
            ):
                entry = None
            fresh = False
            if entry:
                try:
                    fresh = datetime.fromisoformat(entry["checked_at"]).timestamp() >= stale_before
                except (KeyError, ValueError, TypeError):
                    fresh = False
            if entry and entry.get("kind") == "no_jobposting" \
                    and int(entry.get("reader") or 1) < READER_VERSION:
                fresh = False                       # a newer reader may read it now
            if entry and fresh and entry.get("kind") in ("job", "no_jobposting", "gone"):
                ready.append((url, entry))
            else:
                todo.append((url, mod))
                if entry and entry.get("kind") == "job":
                    ready.append((url, entry))      # still listed while it waits
        todo.sort(key=_newest_first, reverse=True)
        fetched = 0
        for url, _mod in todo:
            if fetched >= PAGES_PER_RUN or ctx.should_stop():
                complete = False
                break
            entry = self.read_page(url, endpoint, ctx, robots)
            fetched += 1
            if entry.get("kind") != "error":
                cache.put(url, entry)
            else:
                complete = False
            ready = [(u, e) for u, e in ready if u != url] + [(url, entry)]
        ctx.options.update({"job_sitemap_urls": len(urls), "job_sitemap_fetched": fetched,
                            "job_sitemap_pending": max(0, len(todo) - fetched)})
        if not complete:
            ctx.listing_truncated = True
        seen_ids = set()
        for url, entry in ready:
            row = self._row(url, entry, endpoint)
            if row is None or row.source_job_id in seen_ids:
                continue
            seen_ids.add(row.source_job_id)
            if ctx.cutoff_iso and row.posted_at and row.posted_at < ctx.cutoff_iso:
                continue
            yield row

    def validate(self, endpoint: Endpoint, ctx: FetchContext) -> ValidationResult:
        try:
            urls, _ = self.job_urls(endpoint, ctx)
        except ChallengeError as exc:
            return ValidationResult(status=STATUS_BLOCKED, detail=str(exc))
        if not urls:
            return ValidationResult(status=STATUS_EMPTY, detail="no job URLs in the sitemap")
        robots, _ = self._robots(endpoint, ctx)
        entry = self.read_page(urls[0][0], endpoint, ctx, robots)
        if entry.get("kind") != "job":
            return ValidationResult(status=STATUS_CANDIDATE, job_count=len(urls),
                                    detail=f"first job page: {entry.get('kind')}")
        return ValidationResult(status=STATUS_VALIDATED, job_count=len(urls),
                                sample_title=entry.get("title", ""))


register(JobSitemapProvider())
