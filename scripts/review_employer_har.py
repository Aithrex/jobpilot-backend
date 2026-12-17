"""Offline replay of public employer pages from Reverse API Engineer HARs.

Supply the public robots response, listing/index and a sample of details in
one or more recordings. Never reads browser profiles, executes scripts, sends
requests, loads .env or calls the inventory database. Only ids are reported.
"""
import argparse
import base64
import json
import sys
from datetime import date
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "shared" / "python"))

from services.ats_providers import registry
from services.ats_providers.base import FetchContext
from services.job_ingest_worker import _SEED_ENDPOINTS, _endpoint_from_member


def review(tenant, entries, since=None):
    member = next((row for row in _SEED_ENDPOINTS
                   if row["vendor"] == "job_sitemap" and row["tenant"] == tenant), None)
    if not member:
        raise ValueError("Expected a manually configured job_sitemap tenant")
    ep = _endpoint_from_member(member)
    provider = registry.get(ep.vendor)
    captured = {}
    for item in entries:
        request = item.get("request", {})
        url = request.get("url", "")
        if request.get("method") != "GET" or not url.startswith(f"https://{ep.host}/"):
            continue
        if urlsplit(url).netloc != ep.host:
            continue
        response = item.get("response", {})
        content = response.get("content", {})
        if "text" not in content:
            continue
        body = content["text"]
        if content.get("encoding") == "base64":
            body = base64.b64decode(body, validate=True).decode("utf-8", "replace")
        captured[url] = (response.get("status"), body)

    def local(url, **kwargs):
        return captured.get(url, (None, ""))

    ctx = FetchContext(get_text=local, get_json=None)
    urls, complete = provider.job_urls(ep, ctx)
    robots, _ = provider._robots(ep, ctx)
    verified = set()
    sampled = 0
    for url, _ in urls:
        if url not in captured:
            continue
        sampled += 1
        job = provider._row(url, provider.read_page(url, ep, ctx, robots), ep)
        if (job and job.title and job.location and len(job.description) >= 300
                and job.posted_at and (not since or job.posted_at[:10] >= since)):
            verified.add(job.source_job_id)
    return {"tenant": tenant, "index_complete": complete, "listed_urls": len(urls),
            "sampled": sampled, "verified": sorted(verified)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tenant")
    parser.add_argument("recordings", nargs="+", type=Path)
    parser.add_argument("--since", type=date.fromisoformat)
    args = parser.parse_args()
    entries = (item for path in args.recordings
               for item in json.loads(path.read_text(encoding="utf-8-sig"))["log"]["entries"])
    print(json.dumps(review(args.tenant, entries, args.since.isoformat() if args.since else None)))
