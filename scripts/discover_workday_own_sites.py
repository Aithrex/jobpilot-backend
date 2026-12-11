#!/usr/bin/env python3
"""Find each Workday employer's OWN careers site, and say whether we can read it.

Why
---
Since 2026-11-14 Workday's career sites challenge our crawler (Cloudflare,
`429` + `cf-mitigated: challenge`). We do not get past that wall. Many large
employers also run their own branded careers site (Phenom, Radancy TalentBrew,
Paradox, Eightfold, a custom build) that lists the SAME requisitions and sends
the applicant on to Workday to apply. That site is the employer's own
publication, and it is not behind Workday's wall.

What it does, per employer in the Workday catalogs
--------------------------------------------------
1. Finds the employer's domain (`career_portal_discovery.candidate_domains`)
   and confirms the homepage names the employer
   (`career_source_ownership.verify_domain`). A guess never counts on its own.
2. Follows the careers links on that domain. Every hop is recorded: the chain
   from the verified domain to the careers host is the ownership evidence
   ADR-006 asks for.
3. On a careers host that is NOT Workday, reads `robots.txt` and the sitemaps
   it names (or `/sitemap.xml`), and keeps URLs that look like job pages.
4. Opens up to two job pages and reads the schema.org `JobPosting`, its
   `identifier`, and any link to the employer's Workday board. The requisition
   number is what lets the feed show one card when both copies exist.

What it never does
------------------
* Sends a request to `myworkdayjobs.com` / `myworkdaysite.com`. Those URLs are
  only ever READ out of the employer's own pages (`_refuse`).
* Retries a 403/429 or a challenge page. A wall is recorded as `blocked`.
* Ignores robots.txt (every fetch goes through `RobotsGate`).
* Touches the database. Nothing loads `.env`. Output is files only.

Usage
-----
    PYTHONPATH=shared/python python scripts/discover_workday_own_sites.py \
        --out discovery.json [--markdown report.md] [--limit 50] \
        [--names "Citi,Sysco"] [--workers 10] [--extra tenants.json]

`--extra` takes a JSON list of `{display_name, tenant}` rows, for the Workday
boards that live only in production `company_ats_endpoints`.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared" / "python"))

from services import career_portal_discovery as cpd  # noqa: E402
from services import career_source_ownership as cso  # noqa: E402
from services.ats_providers import own_site  # noqa: E402

VERSION = "workday-own-sites-discovery-1.0.0"

WORKDAY_HOST_RE = re.compile(r"(^|\.)(myworkdayjobs|myworkdaysite|myworkday|workday)\.com$", re.IGNORECASE)
WORKDAY_LINK_RE = re.compile(
    r"https?://(?:([a-z0-9-]+)\.)?(wd\d+)\.(myworkdayjobs|myworkdaysite)\.com/"
    r"[^\s\"'<>]{0,300}", re.IGNORECASE)
# The trailing `_R123` / `_JR-0042` / `_12345` on a Workday job path.
WORKDAY_REQ_RE = re.compile(r"_([A-Za-z]{0,4}-?\d[\w-]{2,20})(?:/apply|\?|$|/)")
JOB_URL_RE = re.compile(
    r"/(?:job|jobs|job-details|jobdetail|position|positions|opening|openings|"
    r"vacancy|vacancies|requisition|careers?/job)[/-]", re.IGNORECASE)
NOT_JOB_URL_RE = re.compile(
    r"/(?:search-jobs|jobs/?$|category|categories|location|locations|"
    r"blog|events?|benefits|teams?|life-at|students?|talent-?community|saved-jobs)"
    r"(?:/|$)|\.(?:pdf|jpg|png|svg|css|js)$", re.IGNORECASE)

PLATFORM_MARKERS: Tuple[Tuple[str, re.Pattern], ...] = (
    ("phenom", re.compile(r"phenompeople|phenom\.com|/ph-|phApp\b|phenomtrack", re.I)),
    ("talentbrew", re.compile(r"tbcdn\.talentbrew|talentbrew|radancy", re.I)),
    ("paradox", re.compile(r"paradox\.ai|olivia\.paradox", re.I)),
    ("eightfold", re.compile(r"eightfold\.ai|eightfold-", re.I)),
    ("symphony", re.compile(r"symphonytalent|smashfly|symphony_40x40", re.I)),
    ("avature", re.compile(r"avature\.net|avature", re.I)),
    ("jibe", re.compile(r"jibeapply|icims-jibe|jibecdn|jibe\.com", re.I)),
    ("successfactors", re.compile(r"successfactors|sapsf|jobs2web", re.I)),
    ("clinch", re.compile(r"clinch\.io|clinchtalent", re.I)),
    ("beamery", re.compile(r"beamery", re.I)),
    ("attrax", re.compile(r"attrax", re.I)),
    ("cielo_talemetry", re.compile(r"talemetry", re.I)),
)

CHALLENGE_RE = re.compile(r"just a moment|cf-chl|challenge-platform|attention required|"
                          r"security check|captcha|access denied", re.I)

MAX_SITEMAPS = 6
MAX_SITEMAP_URLS_KEPT = 50
MAX_JOB_SAMPLES = 2
MAX_CAREER_PAGES = 4


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _host(url: str) -> str:
    try:
        return (urlparse(url).hostname or "").lower()
    except Exception:
        return ""


def _registrable(host: str) -> str:
    parts = [p for p in host.split(".") if p]
    if len(parts) >= 3 and parts[-2] in {"co", "com", "org", "net", "gov", "ac"} and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


class SafeFetcher:
    """`cso.Fetcher` behind a hard refusal of Workday hosts, with a page cache."""

    def __init__(self, min_interval: float) -> None:
        self.inner = cso.Fetcher(min_interval=min_interval)
        self.cache: Dict[str, Dict[str, Any]] = {}
        self.refused = 0
        self.lock = threading.Lock()

    def _refuse(self, url: str) -> bool:
        return bool(WORKDAY_HOST_RE.search(_host(url)))

    def get(self, url: str) -> Dict[str, Any]:
        if self._refuse(url):
            self.refused += 1
            return {"status": None, "text": "", "chain": [], "final_url": url,
                    "error": "refused:workday-host", "network_urls": [], "rendered": False}
        if url in self.cache:
            return self.cache[url]
        got = self.inner.get(url)
        # A redirect INTO Workday is recorded, but its body is not ours to read.
        if self._refuse(got.get("final_url") or ""):
            got = dict(got, text="", error="redirected:workday-host")
        self.cache[url] = got
        return got


def _blocked(got: Dict[str, Any]) -> bool:
    status = int(got.get("status") or 0)
    if status in (403, 429, 503):
        return True
    body = (got.get("text") or "")[:4000]
    return bool(status and len(body) < 20000 and CHALLENGE_RE.search(body)
                and "<loc>" not in body and "JobPosting" not in body)


def _platforms(text: str) -> List[str]:
    return [name for name, rx in PLATFORM_MARKERS if rx.search(text or "")]


def _workday_links(text: str, tenant: str) -> Dict[str, Any]:
    found = []
    for m in WORKDAY_LINK_RE.finditer(text or ""):
        url = m.group(0)
        sub = (m.group(1) or "").lower()
        path_tenant = ""
        if m.group(3).lower() == "myworkdaysite":
            seg = urlparse(url).path.strip("/").split("/")
            path_tenant = seg[1].lower() if len(seg) > 1 and seg[0] == "recruiting" else ""
        found.append({"url": url[:300], "tenant": sub or path_tenant})
    tenant = (tenant or "").lower()
    ours = [f for f in found if f["tenant"] == tenant]
    reqs = []
    for f in ours:
        r = WORKDAY_REQ_RE.search(f["url"])
        if r:
            reqs.append(r.group(1))
    return {"any": len(found), "ours": len(ours), "sample": (ours or found)[:2],
            "requisitions": list(dict.fromkeys(reqs))[:4]}


def _sitemap_locs(xml_text: str) -> Tuple[str, List[Tuple[str, str]]]:
    """`(kind, [(loc, lastmod)])` where kind is `index`, `urlset` or ``."""
    # TalentBrew serves a UTF-8 BOM, which `requests` can decode as latin-1
    # mojibake; either way the bytes before the first `<` break the parser.
    start = (xml_text or "").find("<")
    xml_text = xml_text[start:] if start > 0 else (xml_text or "")
    try:
        root = ElementTree.fromstring(xml_text.encode("utf-8", "ignore"))
    except Exception:
        # The fetcher caps a body at 1.5 MB, and big boards (Citi) serve more,
        # so the XML arrives truncated. What did arrive is still a lower bound.
        head = xml_text[:400].lower()
        kind = "index" if "<sitemapindex" in head else ("urlset" if "<urlset" in head else "")
        blocks = re.findall(r"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", xml_text, re.S | re.I)
        out = []
        for b in blocks:
            loc = re.search(r"<loc>\s*([^<\s]+)\s*</loc>", b, re.I)
            mod = re.search(r"<lastmod>\s*([^<\s]+)\s*</lastmod>", b, re.I)
            if loc:
                out.append((loc.group(1), mod.group(1) if mod else ""))
        return kind, out
    tag = root.tag.rsplit("}", 1)[-1].lower()
    out: List[Tuple[str, str]] = []
    for node in root:
        loc = lastmod = ""
        for child in node:
            name = child.tag.rsplit("}", 1)[-1].lower()
            if name == "loc":
                loc = (child.text or "").strip()
            elif name == "lastmod":
                lastmod = (child.text or "").strip()
        if loc:
            out.append((loc, lastmod))
    kind = "index" if tag == "sitemapindex" else ("urlset" if tag == "urlset" else "")
    return kind, out


def _robots_sitemaps(robots_txt: str) -> List[str]:
    out = []
    for line in (robots_txt or "").splitlines():
        m = re.match(r"\s*sitemap\s*:\s*(\S+)", line, re.I)
        if m:
            out.append(m.group(1))
    return out


def _looks_like_job(url: str, host: str) -> bool:
    if _host(url) != host:
        return False
    path = urlparse(url).path
    return bool(JOB_URL_RE.search(path + "/")) and not NOT_JOB_URL_RE.search(path)


def read_sitemaps(fx: SafeFetcher, host: str) -> Dict[str, Any]:
    base = f"https://{host}"
    robots = fx.get(base + "/robots.txt")
    named = _robots_sitemaps(robots.get("text") or "") if int(robots.get("status") or 0) == 200 else []
    queue = [u for u in named if _host(u) == host or _registrable(_host(u)) == _registrable(host)]
    if not queue:
        queue = [base + "/sitemap.xml", base + "/sitemap_index.xml"]
    seen, job_urls, lastmods, read, statuses = set(), [], 0, 0, []
    total_job_urls = 0
    while queue and read < MAX_SITEMAPS:
        url = queue.pop(0)
        if url in seen:
            continue
        seen.add(url)
        got = fx.get(url)
        read += 1
        statuses.append(f"{url[-60:]}={got.get('status') or got.get('error')}")
        if int(got.get("status") or 0) != 200:
            continue
        kind, locs = _sitemap_locs(got.get("text") or "")
        if kind == "index":
            # Child sitemaps that name jobs first.
            locs.sort(key=lambda t: (0 if re.search(r"job|career|posting|requisition", t[0], re.I) else 1))
            queue = [loc for loc, _ in locs] + queue
            continue
        for loc, mod in locs:
            if _looks_like_job(loc, host):
                total_job_urls += 1
                if mod:
                    lastmods += 1
                if len(job_urls) < MAX_SITEMAP_URLS_KEPT:
                    job_urls.append(loc)
    return {"named_in_robots": named[:6], "sitemaps_read": read, "statuses": statuses[:8],
            "job_urls": total_job_urls, "with_lastmod": lastmods, "sample_urls": job_urls[:5],
            "_urls": job_urls}


def sample_jobs(fx: SafeFetcher, urls: List[str], tenant: str) -> List[Dict[str, Any]]:
    out = []
    # Spread the samples: first and middle of the list.
    picks = [urls[0], urls[len(urls) // 2]] if len(urls) > 1 else urls[:1]
    for url in picks[:MAX_JOB_SAMPLES]:
        got = fx.get(url)
        body = got.get("text") or ""
        row: Dict[str, Any] = {"url": url, "status": got.get("status") or got.get("error")}
        if _blocked(got):
            row["blocked"] = True
            out.append(row)
            continue
        lds = own_site.ld_postings(body)
        ld = lds[0] if lds else {}
        row.update({
            "jobposting": bool(ld),
            "title": str(ld.get("title") or "")[:120],
            "identifier": own_site._ld_identifier(ld) if ld else "",
            "date_posted": str(ld.get("datePosted") or "")[:30],
            "has_description": len(str(ld.get("description") or "")) > 200,
            "hiring_org": str((ld.get("hiringOrganization") or {}).get("name") or "")[:80]
                          if isinstance(ld.get("hiringOrganization"), dict) else "",
            "workday": _workday_links(body, tenant),
        })
        ident = row["identifier"]
        reqs = row["workday"]["requisitions"]
        row["requisition"] = ident or (reqs[0] if reqs else "")
        row["requisition_matches_workday"] = bool(ident and reqs and any(
            ident.lower().strip() in r.lower() or r.lower() in ident.lower() for r in reqs))
        out.append(row)
    return out


def discover(row: Dict[str, Any], fx: SafeFetcher) -> Dict[str, Any]:
    name = str(row.get("display_name") or "")
    tenant = str(row.get("tenant") or "")
    res: Dict[str, Any] = {"display_name": name, "tenant": tenant,
                           "wd_host": row.get("wd_host", ""), "site": row.get("site", ""),
                           "industry": row.get("industry", ""), "verdict": "", "notes": []}
    # 1. The employer's domain, confirmed by its own homepage.
    domain = final = ""
    for cand in cpd.candidate_domains(name, row.get("domain") or ""):
        cand = cand[4:] if cand.startswith("www.") else cand
        try:
            ok, final_url, _ev = cso.verify_domain(fx, display_name=name, domain=cand)
        except Exception as exc:  # never let one employer stop the run
            res["notes"].append(f"verify_domain {cand}: {type(exc).__name__}")
            continue
        if ok:
            domain, final = cand, final_url
            break
    res["domain"] = domain
    if not domain:
        res["verdict"] = "no_domain"
        return res
    # 2. Careers pages on (or linked from) that domain.
    chain: List[str] = [final]
    first = fx.get(final)
    pages = [final]
    for link in cso.career_links(first.get("text") or "", first.get("final_url") or final, limit=8):
        if link not in pages:
            pages.append(link)
    hosts: Dict[str, Dict[str, Any]] = {}
    wd_on_careers = {"any": 0, "ours": 0}
    texts = []
    for page in pages[:MAX_CAREER_PAGES]:
        got = fx.get(page)
        fin = got.get("final_url") or page
        text = got.get("text") or ""
        texts.append(text)
        wl = _workday_links(text, tenant)
        wd_on_careers["any"] += wl["any"]
        wd_on_careers["ours"] += wl["ours"]
        h = _host(fin)
        if h and not WORKDAY_HOST_RE.search(h) and _blocked(got):
            hosts.setdefault(h, {"blocked": True, "via": page})
        elif h and not WORKDAY_HOST_RE.search(h):
            hosts.setdefault(h, {"blocked": False, "via": page, "final": fin})
        # Links off this page to a careers/jobs host under the same company.
        for link in cso.extract_urls(text, fin)[:400]:
            lh = _host(link)
            if not lh or WORKDAY_HOST_RE.search(lh) or lh in hosts:
                continue
            same_org = _registrable(lh) == _registrable(domain)
            jobsy = re.match(r"(jobs|careers|career|talent|work|join)[.-]", lh) or \
                lh.startswith("www.jobs.") or ".jobs" in lh[-6:]
            if jobsy and (same_org or _registrable(lh).split(".")[0] in domain):
                hosts[lh] = {"blocked": False, "via": fin, "final": f"https://{lh}/"}
    res["careers_pages"] = pages[:MAX_CAREER_PAGES]
    res["workday_links_on_careers"] = wd_on_careers
    res["platforms"] = sorted(set(sum((_platforms(t) for t in texts), [])))
    # 3. Each non-Workday careers host: sitemap and job pages.
    candidates = []
    for h, info in list(hosts.items())[:5]:
        if info.get("blocked"):
            candidates.append({"host": h, "via": info["via"], "blocked": True})
            continue
        if h in (domain, "www." + domain) and not re.search(r"career|job", info.get("final", ""), re.I):
            continue
        sm = read_sitemaps(fx, h)
        cand = {"host": h, "via": info["via"],
                "same_org": _registrable(h) == _registrable(domain),
                "sitemap": {k: v for k, v in sm.items() if not k.startswith("_")}}
        if sm["job_urls"]:
            cand["samples"] = sample_jobs(fx, sm["_urls"], tenant)
            home = fx.get(f"https://{h}/")
            cand["platforms"] = _platforms((home.get("text") or "") + " ".join(
                (fx.cache.get(s["url"], {}).get("text") or "")[:200000] for s in cand["samples"]))
        candidates.append(cand)
        if sm["job_urls"] and any(s.get("jobposting") for s in cand.get("samples", [])):
            break
    res["candidates"] = candidates
    # 4. Verdict.
    best = next((c for c in candidates if any(s.get("jobposting") for s in c.get("samples", []))), None)
    if best:
        samples = best["samples"]
        req = any(s.get("requisition") for s in samples)
        match = any(s.get("requisition_matches_workday") for s in samples)
        best_platforms = best.get("platforms") or res["platforms"]
        res["own_site"] = {"host": best["host"], "via": best["via"],
                           "job_urls": best["sitemap"]["job_urls"],
                           "platforms": best_platforms, "requisition_ids": req,
                           "requisition_matches_workday": match}
        res["verdict"] = "ready" if req else "ready_no_requisition"
    elif any(c.get("blocked") for c in candidates):
        res["verdict"] = "blocked"
    elif any((c.get("sitemap") or {}).get("job_urls") for c in candidates):
        res["verdict"] = "sitemap_without_jobposting"
    elif wd_on_careers["ours"] or wd_on_careers["any"]:
        res["verdict"] = "links_only_to_workday"
    else:
        res["verdict"] = "no_own_site_found"
    return res


def load_rows(extra: Optional[str]) -> List[Dict[str, Any]]:
    from services.workday_tenant_catalog import WORKDAY_TENANT_CATALOG
    rows = [dict(r) for r in WORKDAY_TENANT_CATALOG]
    try:
        from services.mnc_catalog import MNC_CATALOG  # type: ignore
        for r in MNC_CATALOG:
            if r.get("engine") == "workday":
                rows.append({"display_name": r.get("display_name") or r.get("name"),
                             "tenant": r.get("tenant"), "wd_host": r.get("wd_host"),
                             "site": r.get("site"), "industry": r.get("industry", "")})
    except Exception:
        pass
    if extra:
        rows += json.loads(Path(extra).read_text(encoding="utf-8"))
    seen, out = set(), []
    for r in rows:
        key = (str(r.get("tenant") or "").lower(), str(r.get("display_name") or "").lower())
        if key[0] and key not in seen:
            seen.add(key)
            out.append(r)
    return out


def to_markdown(results: List[Dict[str, Any]], started: str) -> str:
    from collections import Counter
    c = Counter(r["verdict"] for r in results)
    lines = [f"# Workday employers' own careers sites ({started[:10]})", "",
             f"`{VERSION}`. {len(results)} employers. No request was sent to any Workday host.", "",
             "| Verdict | Employers |", "|---|---:|"]
    for k, v in c.most_common():
        lines.append(f"| {k} | {v} |")
    lines += ["", "## Ready (sitemap + JobPosting)", "",
              "| Employer | Tenant | Host | Job URLs | Platform | Req id | Matches Workday |",
              "|---|---|---|---:|---|---|---|"]
    for r in sorted((r for r in results if r["verdict"].startswith("ready")),
                    key=lambda r: -r["own_site"]["job_urls"]):
        o = r["own_site"]
        lines.append(f"| {r['display_name']} | {r['tenant']} | {o['host']} | {o['job_urls']} | "
                     f"{', '.join(o['platforms']) or '?'} | {'yes' if o['requisition_ids'] else 'no'} | "
                     f"{'yes' if o['requisition_matches_workday'] else '-'} |")
    lines += ["", "## Blocked", ""]
    lines += [f"- {r['display_name']} ({r['tenant']}): "
              f"{', '.join(c['host'] for c in r.get('candidates', []) if c.get('blocked'))}"
              for r in results if r["verdict"] == "blocked"]
    lines += ["", "## Sitemap with job URLs but no JobPosting on the sampled pages", ""]
    lines += [f"- {r['display_name']} ({r['tenant']}): "
              f"{', '.join(c['host'] for c in r.get('candidates', []) if (c.get('sitemap') or {}).get('job_urls'))}"
              for r in results if r["verdict"] == "sitemap_without_jobposting"]
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    ap.add_argument("--out", required=True)
    ap.add_argument("--markdown")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--names", default="")
    ap.add_argument("--workers", type=int, default=10)
    ap.add_argument("--min-interval", type=float, default=1.0)
    ap.add_argument("--extra")
    args = ap.parse_args()
    rows = load_rows(args.extra)
    if args.names:
        want = {n.strip().lower() for n in args.names.split(",") if n.strip()}
        rows = [r for r in rows if str(r.get("display_name") or "").lower() in want
                or str(r.get("tenant") or "").lower() in want]
    if args.limit:
        rows = rows[: args.limit]
    started = _now()
    print(f"{len(rows)} employers, {args.workers} workers", flush=True)
    local = threading.local()

    def run(r: Dict[str, Any]) -> Dict[str, Any]:
        if not hasattr(local, "fx"):
            local.fx = SafeFetcher(args.min_interval)
        t0 = time.monotonic()
        try:
            out = discover(r, local.fx)
        except Exception as exc:
            out = {"display_name": r.get("display_name"), "tenant": r.get("tenant"),
                   "verdict": "error", "notes": [f"{type(exc).__name__}: {exc}"[:200]]}
        out["seconds"] = round(time.monotonic() - t0, 1)
        local.fx.cache.clear()
        return out

    results: List[Dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(run, r) for r in rows]
        for i, fut in enumerate(as_completed(futs), 1):
            res = fut.result()
            results.append(res)
            extra = res.get("own_site", {}).get("host", "")
            print(f"[{i}/{len(rows)}] {res['verdict']:<28} {res.get('display_name')} {extra}", flush=True)
            if i % 25 == 0:
                Path(args.out).write_text(json.dumps({"version": VERSION, "started": started,
                                                      "partial": True, "results": results},
                                                     indent=1), encoding="utf-8", newline="\n")
    Path(args.out).write_text(json.dumps({"version": VERSION, "started": started,
                                          "finished": _now(), "results": results}, indent=1),
                              encoding="utf-8", newline="\n")
    if args.markdown:
        Path(args.markdown).write_text(to_markdown(results, started), encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
