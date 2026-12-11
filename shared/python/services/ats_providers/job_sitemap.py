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

So one reader covers every such site, with no per-vendor parser.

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
from datetime import datetime, timezone
from typing import Any, Dict, Iterator, List, Optional, Tuple
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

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
    return m.group(1) if m else ""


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
        status, body = ctx.get_text(url, timeout=timeout, vendor=self.vendor)
        if self.policy.is_challenge(status, body or ""):
            raise ChallengeError(self.vendor, status)
        return status, body or ""

    def job_urls(self, endpoint: Endpoint, ctx: FetchContext) -> Tuple[List[Tuple[str, str]], bool]:
        """`([(url, lastmod)], complete)` from the member's sitemaps."""
        robots, robots_txt = self._robots(endpoint, ctx)
        extra = endpoint.extra or {}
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
                if not self._own(endpoint, loc):
                    continue
                path = urlparse(loc).path
                if pattern.search(path) and not _NOT_JOB.search(path):
                    found.setdefault(loc, mod)
        ctx.options["job_sitemap_sitemaps_read"] = read
        return list(found.items()), complete

    def read_page(self, url: str, endpoint: Endpoint, ctx: FetchContext,
                  robots: RobotFileParser) -> Dict[str, Any]:
        """What one job page says, as a cache entry. Never raises for a page
        that is merely not a job; a challenge still raises."""
        from services.ats_providers.own_site import _ld_date, _ld_location, ld_postings
        status, body = self._get(url, endpoint, ctx, robots, self.policy.detail_timeout)
        entry: Dict[str, Any] = {"checked_at": _now().isoformat(), "status": status or 0}
        if status in (404, 410):
            entry["kind"] = "gone"
            return entry
        if status != 200:
            entry["kind"] = "error"
            return entry
        postings = ld_postings(body)
        if not postings:
            entry["kind"] = "no_jobposting"
            return entry
        ld = postings[0]
        title = re.sub(r"\s+", " ", str(ld.get("title") or "")).strip()[:300]
        if not title:
            entry["kind"] = "no_jobposting"
            return entry
        location, country = _ld_location(ld)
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
            fresh = False
            if entry:
                try:
                    fresh = datetime.fromisoformat(entry["checked_at"]).timestamp() >= stale_before
                except (KeyError, ValueError, TypeError):
                    fresh = False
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
