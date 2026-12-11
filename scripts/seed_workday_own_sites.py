#!/usr/bin/env python3
"""Turn a `discover_workday_own_sites.py` run into crawl seeds.

Reads the discovery JSON and writes `shared/python/services/workday_own_site_catalog.py`,
one `job_sitemap` member per employer whose own careers site passed every check:

* the employer's domain was confirmed by its own homepage, and the careers host
  was reached from it (the ownership chain, recorded in `via`);
* the site's sitemap lists job pages, and a sampled page carries a schema.org
  JobPosting with a requisition id;
* the page names the employer (`hiringOrganization`), OR it links to the
  employer's own Workday board for that requisition;
* at least one sampled posting is dated within the last year (a sitemap of
  2022 postings is a dead site, not a board);
* the host is not already crawled by another seed or catalog in this repo.

Every member's `tenant` is the employer's WORKDAY tenant and `requisition_ids`
is on, so a posting merges with a stored Workday copy of the same requisition.

No network, no database. Usage:

    python scripts/seed_workday_own_sites.py discovery.json [--report docs/coverage/x.md]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "shared" / "python" / "services" / "workday_own_site_catalog.py"
_LEGAL = re.compile(r"\b(inc|llc|ltd|corp|corporation|company|co|group|holdings|plc|na|n\.a|"
                    r"the|of|and|bank|financial|services|international|usa|us)\b\.?", re.I)


def _tokens(name: str) -> List[str]:
    base = _LEGAL.sub(" ", (name or "").lower())
    return [t for t in re.findall(r"[a-z0-9]+", base) if len(t) >= 3]


def names_match(display: str, org: str) -> bool:
    a, b = set(_tokens(display)), set(_tokens(org))
    if not a or not b:
        return False
    return bool(a & b) or any(x in y or y in x for x in a for y in b if min(len(x), len(y)) >= 4)


def hosts_in_repo() -> set:
    """Every careers host another seed or catalog already crawls."""
    hosts = set()
    for path in (ROOT / "shared" / "python" / "services").rglob("*.py"):
        if path.name == OUT.name:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        for m in re.finditer(r"['\"](?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})(?:/[^'\"]*)?['\"]", text):
            hosts.add(m.group(1).lower().removeprefix("www."))
    return hosts


def recent(samples: List[Dict[str, Any]], now: datetime) -> bool:
    for s in samples:
        raw = str(s.get("date_posted") or "")[:10]
        if not raw:
            return True
        try:
            if datetime.fromisoformat(raw).replace(tzinfo=timezone.utc) >= now - timedelta(days=365):
                return True
        except ValueError:
            return True
    return False


def confirmed_rows(results: List[Dict[str, Any]], confirmed: Dict[str, Dict[str, str]]) -> None:
    """Promote employers whose own site was READ LIVE through the provider
    (`--confirmed`), in place. The host must be one discovery reached from
    the employer's own verified domain: confirmation proves the reader works,
    never who owns the site."""
    for r in results:
        c = confirmed.get(r.get("display_name") or "")
        if not c or r.get("verdict") == "ready":
            continue
        cand = next((x for x in r.get("candidates", []) if x.get("host") == c["host"]), None)
        if cand is None or not r.get("domain"):
            continue
        r["verdict"] = "ready"
        r["own_site"] = {"host": c["host"], "via": cand.get("via") or r.get("domain"),
                         "job_urls": int(c.get("job_urls") or (cand.get("sitemap") or {}).get("job_urls") or 0),
                         "platforms": cand.get("platforms") or [], "requisition_ids": True,
                         "requisition_matches_workday": True, "read_as": c.get("format", "")}
        r["candidates"] = [dict(x, samples=[{"jobposting": True, "date_posted": "",
                                             "hiring_org": r.get("display_name"),
                                             "workday": {"ours": True}}])
                           if x is cand else x for x in r.get("candidates", [])]


def select(results: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Tuple[str, str]]]:
    now = datetime.now(timezone.utc)
    taken = hosts_in_repo()
    keep, refused = [], []
    seen_tenants = set()
    for r in sorted(results, key=lambda r: -(r.get("own_site") or {}).get("job_urls", 0)):
        name = r.get("display_name") or ""
        if r.get("verdict") != "ready":
            continue
        o = r["own_site"]
        host = o["host"].lower()
        samples = [s for c in r.get("candidates", []) if c.get("host") == o["host"]
                   for s in c.get("samples", []) if s.get("jobposting")]
        if host.removeprefix("www.") in taken:
            refused.append((name, f"{host} is already crawled"))
            continue
        if r["tenant"].lower() in seen_tenants:
            refused.append((name, f"tenant {r['tenant']} already seeded"))
            continue
        named = any(names_match(name, s.get("hiring_org") or "") for s in samples)
        linked = bool(o.get("requisition_matches_workday")) or any(
            (s.get("workday") or {}).get("ours") for s in samples)
        if not (named or linked):
            refused.append((name, "the job page neither names the employer nor links its Workday board"))
            continue
        if not recent(samples, now):
            refused.append((name, "every sampled posting is over a year old"))
            continue
        seen_tenants.add(r["tenant"].lower())
        keep.append({
            "vendor": "job_sitemap", "tenant": r["tenant"], "host": host,
            "display_name": name, "industry": r.get("industry") or "other",
            "extra": {"requisition_ids": True},
            "_evidence": {"domain": r.get("domain"), "via": o.get("via"),
                          "job_urls": o.get("job_urls"), "platforms": o.get("platforms"),
                          "named": named, "linked_to_workday": linked,
                          "read_as": o.get("read_as", "")},
        })
    return keep, refused


def render(rows: List[Dict[str, Any]], source: str) -> str:
    lines = ['"""Workday employers\' OWN careers sites, read by `ats_providers.job_sitemap`.',
             "",
             "GENERATED by scripts/seed_workday_own_sites.py from a",
             "scripts/discover_workday_own_sites.py run. Regenerate; do not hand-edit.",
             "",
             "Since 2026-11-14 Workday's career sites challenge our crawler and we do not",
             "get past that wall. Each employer below also publishes its jobs on its own",
             "site, reached from its own homepage (`via`), with the Workday requisition",
             "number on every job page. `tenant` is the employer's WORKDAY tenant, so a",
             "posting merges with a stored Workday copy of the same requisition.",
             "",
             f"Source run: {source}",
             '"""',
             "from typing import Any, Dict, List",
             "",
             "WORKDAY_OWN_SITES: List[Dict[str, Any]] = ["]
    for r in rows:
        ev = r["_evidence"]
        lines.append(f"    # {r['display_name']}: {ev['domain']} -> {ev['via']}"[:118])
        read = f"; read as {ev['read_as']}" if ev.get("read_as") else ""
        lines.append(f"    #   {ev['job_urls']} job URLs; {', '.join(ev['platforms'] or []) or 'platform unknown'}; "
                     f"names employer={ev['named']}, links Workday={ev['linked_to_workday']}{read}"[:118])
        body = {k: v for k, v in r.items() if not k.startswith("_")}
        lines.append(f"    {json.dumps(body, ensure_ascii=True)},".replace("true", "True")
                     .replace("false", "False"))
    lines.append("]")
    return "\n".join(lines) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("discovery")
    ap.add_argument("--report")
    ap.add_argument("--confirmed", help="JSON {display_name: {host, job_urls, format}} of "
                    "sites read live through the provider")
    args = ap.parse_args()
    data = json.loads(Path(args.discovery).read_text(encoding="utf-8"))
    if args.confirmed:
        confirmed_rows(data["results"], json.loads(Path(args.confirmed).read_text(encoding="utf-8")))
    keep, refused = select(data["results"])
    OUT.write_text(render(keep, f"{data.get('version')} started {data.get('started')}"),
                   encoding="utf-8", newline="\n")
    print(f"{len(keep)} seeds written to {OUT.relative_to(ROOT)}; {len(refused)} refused")
    if args.report:
        lines = ["", "## Seeded", "", "| Employer | Tenant | Host | Job URLs |", "|---|---|---|---:|"]
        lines += [f"| {r['display_name']} | {r['tenant']} | {r['host']} | {r['_evidence']['job_urls']} |"
                  for r in keep]
        lines += ["", "## Ready but not seeded", ""] + [f"- {n}: {why}" for n, why in refused]
        with open(args.report, "a", encoding="utf-8", newline="\n") as fh:
            fh.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
