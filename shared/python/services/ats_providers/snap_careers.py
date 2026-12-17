"""Snap's public /jobs page is the index. Its sitemap points to /404.

Read the JSON embedded in the employer's response without executing scripts.
The id in a Snap link can be a campaign code. Only the requisition on the
matching Workday board is an inventory key. Never request the Workday URL.
"""
import json
import re

from .util import html_to_text

HOST = "careers.snap.com"
INDEX = f"https://{HOST}/jobs"
DETAIL = f"https://{HOST}/job?id="
_BOARD = re.compile(
    r"https://wd1\.myworkdaysite\.com/recruiting/snapchat/snap/job/"
    r"[^?#\s]+_([A-Z]\d[A-Z0-9]{2,39})(?:-\d+)?/?"
)


def matches(endpoint):
    return endpoint.host == HOST and endpoint.tenant == "snapchat"


def _data(body, key=None):
    anchor = re.search(r"window\.ASYNC_DATA_CONTROLLER_CACHE\s*=\s*", body or "")
    if anchor:
        try:
            cache, _ = json.JSONDecoder().raw_decode(body, anchor.end())
            if key is None:
                key, = [k for k in cache if k.startswith("jobs--")]
            return cache[key]["data"]["body"]
        except (AttributeError, ValueError, KeyError, TypeError, RecursionError):
            pass
    return None


def _identity(job):
    if not isinstance(job, dict) or job.get("External_Posting") != "1":
        return None
    code = job.get("id")
    match = _BOARD.fullmatch(str(job.get("absolute_url")))
    if match and isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code):
        return code, match.group(1)
    return None


def listing(body, ctx):
    hits = _data(body)
    if not isinstance(hits, list) or not hits:
        return [], False
    refs = {}
    complete = True
    for hit in hits:
        identity = _identity(hit.get("_source")) if isinstance(hit, dict) else None
        if not identity:
            complete = False
            continue
        code, req = identity
        url = DETAIL + code
        if url in refs and refs[url] != req:
            return [], False
        refs[url] = req
    ctx.options["snap_requisitions"] = refs
    return [(url, "") for url in refs], complete


def detail(url, body, ctx):
    code = url.removeprefix(DETAIL)
    job = _data(body, "job-" + code)
    expected = ctx.options.get("snap_requisitions", {}).get(url)
    if not expected or _identity(job) != (code, expected):
        return None
    title, description = job.get("title"), job.get("jobDescription")
    if not isinstance(title, str) or not isinstance(description, str):
        return None
    text = html_to_text(description)
    if not title.strip() or not text.strip():
        return None
    offices = job.get("offices")
    places = []
    if isinstance(offices, list):
        for office in offices:
            place = office.get("location") if isinstance(office, dict) else None
            if isinstance(place, str) and place.strip() and place.strip() not in places:
                places.append(place.strip()[:200])
    return {
        "kind": "job", "requisition": expected, "title": title.strip()[:300],
        "description": text[:15000], "location": "; ".join(places)[:500], "locations": places,
        "raw_posted": str(job.get("startDate") or "")[:40],
        "employment_type": str(job.get("timeType") or "")[:80],
        "hiring_org": "Snap Inc.",
    }
