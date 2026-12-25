"""Read-only: does every user's For-you board list the jobs we crawl for them?

    docker exec -i <worker> python - < scripts/board_fidelity_audit.py
    AUDIT_EMAIL=a@b.c  one user (default: every user)
    AUDIT_EMPLOYERS="Acme|Example"  optional names to look up in the crawl registry
    AUDIT_DAYS=7       ground-truth window
    AUDIT_TZ=-300      viewer offset for "today" when the user never sent one
    AUDIT_JSON=/tmp/x.jsonl   one JSON line per user (optional)

For each user it replays both personalized inventory tabs,
then takes every ACTIVE posting of the window from EVERY crawled vendor that
matches the user's titles or the role families the board retrieves, keeps the
ones the default view should show (US, the user's levels, the user's employer
policy), and checks which reached the board - per vendor, with the reason for
each one that did not. Count proven duplicates and named source variants,
never infer coverage from the same employer and title. Report the stored
snapshot separately from the replay. The default-view estimate applies
country, level, sponsorship and related-role filters before browser-only
folding, hidden jobs and personal filters. A deferred tab needs live review.
Counts cover only vacancies already in inventory. Each posting can
match several title phrases. Do not sum the per-phrase counts.

Flags per user: NO_RESUME, NO_TITLES, NO_FAMILIES, THIN_TODAY, THIN_7D,
LOW_SCORES, LOW_COVERAGE, VENDOR_GAP, MISFILED, OFF_TARGET, SLOW.

READ-ONLY, enforced: every pymongo write method raises.
"""
from __future__ import annotations

import json
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

# AUDIT_PYPATH replays a candidate build's code against live data (read-only),
# so a retrieval change is measured before it ships.
for candidate in reversed([os.environ.get("AUDIT_PYPATH") or "", "/app/shared/python",
                           os.path.join(os.getcwd(), "shared", "python")]):
    if candidate and os.path.isdir(candidate) and candidate not in sys.path:
        sys.path.insert(0, candidate)

import pymongo.collection as _pc  # noqa: E402
from services.experience_view import _VIEW_OF_BAND  # noqa: E402
from services.workday_jobs_service import _load_resume_profile  # noqa: E402
from utils.db_connect import DBConnect  # noqa: E402

from services import (  # noqa: E402
    board_snapshot,
    experience_view,
    fit_score,
    job_title_seed,
    resume_access,
    us_geo,
)
from services import employer_policy as ep
from services import inventory_feed as feed
from services import job_inventory_service as inv

DAYS = int(os.environ.get("AUDIT_DAYS", "7"))
TZ = int(os.environ.get("AUDIT_TZ", "-300"))
ONLY = os.environ.get("AUDIT_EMAIL", "").strip().lower()
JSON_OUT = os.environ.get("AUDIT_JSON", "").strip()
NOW = datetime.now(UTC)
_HEAVY = {"description": 0, "description_html": 0, "raw": 0, "requirements": 0}


@contextmanager
def _prevent_writes():
    """Keep the CLI and imported audit read-only without leaking patches into other tools."""
    with ExitStack() as stack:
        for method in ("insert_one", "insert_many", "update_one", "update_many", "replace_one",
                       "delete_one", "delete_many", "find_one_and_update", "find_one_and_replace",
                       "find_one_and_delete", "bulk_write", "create_index", "create_indexes",
                       "drop", "drop_index", "drop_indexes", "rename"):
            def deny(self, *args, _method=method, **kwargs):
                raise RuntimeError(f"read-only audit: refused {_method} on {self.name}")
            stack.enter_context(patch.object(_pc.Collection, method, deny))
        yield


def posting_keys(rows):
    """Card identity and known duplicates. A look-alike is a separate opening."""
    keys = set()
    for row in rows:
        keys.add(feed.dedupe_key_of(row))
        for item in [row, *(row.get("source_variants") or [])]:
            if item.get("job_id"):
                keys.add("job|" + str(item["job_id"]))
    return keys


def registry_sources(names):
    """Name matches are evidence of a configured board, not a successful crawl."""
    found = {inv.employer_id_of(name): set() for name in names if inv.employer_id_of(name)}
    if found:
        from services import job_ingest_worker as worker

        for source in worker.SOURCES:
            for member in worker.registry_members(source):
                for field in ("display_name", "tenant", "slug"):
                    key = inv.employer_id_of(member.get(field))
                    if key in found:
                        found[key].add(source)
    return {k: sorted(v) for k, v in found.items()}


def pct(a: int, b: int) -> str:
    return f"{(100 * a / b):.0f}%" if b else "n/a"


@_prevent_writes()
def audit_user(email: str, *, employers=()) -> dict[str, Any]:
    db = DBConnect().get_db()
    t_user = time.time()
    out: dict[str, Any] = {"email": email, "flags": []}
    flags: list[str] = out["flags"]
    assets = resume_access.list_parsed_assets(email)
    out["resumes"] = len(assets)
    skills, years = _load_resume_profile(email)
    out["skills"], out["years"] = len(skills), years
    if not assets:
        flags.append("NO_RESUME")
    seed = job_title_seed.search_titles_view(email, assets, job_title_seed.load_title_seed(email))
    req = db.board_requests.find_one({"_id": email})
    if req:
        params = dict(req.get("params") or {})
        out["request"] = "board_requests"
    else:
        params = {"titles": seed.get("match_titles") or [], "location": "", "remote_only": False,
                  "us_only": True, "tz_offset_minutes": TZ}
        out["request"] = "title_seed"
    params = board_snapshot.params_of(params)
    titles = params["titles"]
    out["request_titles"] = titles
    out["resume_titles"] = seed.get("resume_titles") or []
    out["suggested_titles"] = seed.get("match_titles") or []
    levels = list((experience_view.for_user(email) or {}).get("levels") or [])
    out["levels"] = levels
    profile = feed._build_profile(email, skills, years)
    declared = [title for p in (profile or {}).get("_profiles", [])
                for title in p["profile"].get("declared_target_roles") or []]
    titles = list(dict.fromkeys(declared + titles))
    out["titles"] = titles
    if not titles:
        flags.append("NO_TITLES")
    phrases = feed.title_phrases(titles, cap=52)
    effective = set(phrases)
    out["unsearched_seed_phrases"] = [
        p for p in feed.title_phrases(out["suggested_titles"]) if p not in effective]
    res_fams = sorted(feed._resume_families(profile))
    families = list(feed._role_families(titles, skills, res_fams) or [])
    out["resume_families"], out["families"] = res_fams, families
    if not families:
        flags.append("NO_FAMILIES")
    prefs = ep.get_prefs(email)
    tz = params["tz_offset_minutes"]
    payload = dict(params, user_email=email, board=board_snapshot.BOARD_FOR_YOU)
    snapshot = board_snapshot.load(payload)
    stored = {k: v for k, v in snapshot["sources"].items() if v is not None}
    out["snapshot"] = {"fresh": snapshot["fresh"], "age_seconds": snapshot["age_seconds"],
                       "tabs": {k: len(v.get("jobs") or []) for k, v in stored.items()}}
    stored_keys = posting_keys(r for v in stored.values() for r in v.get("jobs") or [])
    from services import resume_service

    # ---- the board, replayed
    board: dict[str, dict[str, Any]] = {}
    out["tabs"] = {}
    for tab in (feed.SOURCE_WORKDAY, feed.SOURCE_CAREER):
        t0 = time.time()
        res = feed.build_feed(tab, dict(payload))
        dt = round(time.time() - t0, 1)
        if res is None:
            out["tabs"][tab] = {"deferred_to_crawl": True, "seconds": dt}
            continue
        res = resume_service.fit_feed_result(resume_service._stamp_job_logos(res), personalized=True)
        rows = res.get("jobs") or []
        diag = res.get("diagnostics") or {}
        out["tabs"][tab] = {"cards": len(rows), "candidates": diag.get("candidates"),
                            "title_slice": diag.get("title_slice"), "seconds": dt}
        if dt > 45:
            flags.append(f"SLOW({tab} {dt}s)")
        for r in rows:
            board[str(r.get("job_id"))] = r
    board_keys = posting_keys(board.values())

    def in_levels(row: dict[str, Any]) -> bool:
        band = str(row.get("posted_seniority") or row.get("seniority") or "unknown").lower()
        return not levels or band in ("", "unknown") or _VIEW_OF_BAND.get(band, "mid") in levels

    def age(r):
        a = r.get("days_ago")
        return r.get("first_seen_days_ago") if a is None else a

    shown = [r for r in board.values() if in_levels(r) and r.get("sponsorship") != "refused"
             and r.get("geo_us", True) and not r.get("related_opportunity")]
    shown_keys = posting_keys(shown)
    win = {name: [r for r in shown if age(r) is not None and 0 <= age(r) <= hi]
           for name, hi in (("today", 0), ("3d", 2), ("7d", 6), ("30d", 29))}
    win["today"] = [r for r in shown if age(r) == 0]
    s7 = [r.get("match_score") or 0 for r in win["7d"]]
    out["shown"] = {k: len(v) for k, v in win.items()}
    out["scores_7d"] = {"median": statistics.median(s7) if s7 else None,
                        ">=82": sum(x >= 82 for x in s7), ">=70": sum(x >= 70 for x in s7),
                        "unscored": sum(x == 0 for x in s7)}
    out["vendors_on_board"] = dict(Counter(r.get("ats") or r.get("source") for r in shown).most_common(12))
    if out["shown"]["today"] < 20:
        flags.append("THIN_TODAY")
    if out["shown"]["7d"] < 100:
        flags.append("THIN_7D")
    if assets and out["scores_7d"][">=70"] < 20:
        flags.append("LOW_SCORES")
    top = sorted(win["7d"], key=lambda r: -(r.get("match_score") or 0))[:50]
    fam_set = set(families)
    off = [r for r in top if fam_set and (fit_score.classify_role(r.get("title") or "") or "")
           not in fam_set | {""}]
    out["off_target_top50"] = len(off)
    out["off_target_samples"] = [f"{r.get('title')} | {r.get('company')}" for r in off[:4]]
    if len(off) >= 10:
        flags.append("OFF_TARGET")

    # ---- ground truth: every crawled vendor, the window
    since = NOW - timedelta(days=DAYS)
    # Query each title independently of the combined retrieval pattern so
    # a broken or truncated search cannot also hide its own misses here.
    phrase_res = {p: re.compile(pattern, re.IGNORECASE) for p in phrases
                  if (pattern := feed.title_pattern([p]))}
    match_or = [{"title_raw": {"$regex": rx.pattern, "$options": "i"}}
                for rx in phrase_res.values()]
    out["registry_sources"] = registry_sources(employers)
    out["by_title"] = {phrase: Counter() for phrase in phrases}
    out["by_employer"] = {name: Counter() for name in out["registry_sources"]}
    if fam_set:
        match_or.append({"role_family": {"$in": sorted(fam_set)}})
    if not match_or:
        out["seconds"] = round(time.time() - t_user, 1)
        return out
    t_q = time.time()
    query = {"status": "active",
             "$and": [{"$or": [{"posted_at": {"$gte": since}},
                               {"posted_at": None, "first_seen_at": {"$gte": since}}]},
                      {"$or": match_or}]}
    for param, field, size in (("companies", "tenant", 120), ("industries", "industry", 40)):
        values = [inv._safe_key(v, size) for v in params[param]]
        if any(values):
            query[field] = {"$in": [v for v in values if v]}
    docs = list(db.job_postings.find(query, _HEAVY))
    out["query_seconds"] = round(time.time() - t_q, 1)

    allowed = {id(d) for d in ep.apply(docs, prefs)[0]}
    gone = Counter()                       # not something the default view shows
    elig = Counter()                       # by vendor: (title-matched) eligible
    covered = Counter()
    elig_fam = covered_fam = 0             # family-only matches (broad pool)
    today_elig = today_cov = 0
    miss: dict[str, list[dict[str, Any]]] = defaultdict(list)
    rendered = []
    for d in docs:
        row = feed._row_from_posting(d, tz_offset=tz)
        if row is None:
            gone["unrenderable"] += 1
            continue
        rendered.append((d, row))
    from services import employer_display
    employer_display.apply_display_names([r for _, r in rendered])
    for d, row in rendered:
        if params.get("us_only", True) and not us_geo.keep_us_row(row):
            gone["not_us"] += 1
            continue
        if id(d) not in allowed:
            gone["employer_policy"] += 1
            continue
        if not in_levels(row):
            gone["other_levels"] += 1
            continue
        salary = row.get("salary_max_annual") or row.get("salary_min_annual")
        if ((salary is None and not params["include_unknown_salary"])
                or (salary is not None and salary < (params["min_salary"] or 0))):
            gone["salary_filter"] += 1
            continue
        hits = [p for p, rx in phrase_res.items() if rx.search(d.get("title_raw") or "")]
        keys = posting_keys([row])
        listed = bool(keys & board_keys)
        if hits:
            name = inv.employer_id_of(row.get("company") or d.get("employer_name")) or "unknown"
            counts = {"eligible": 1, "replay": int(listed), "default_view": int(bool(keys & shown_keys))}
            if stored:
                counts["snapshot"] = int(bool(keys & stored_keys))
            out["by_employer"].setdefault(name, Counter()).update(counts)
            for p in hits:
                out["by_title"][p].update(counts)
        vendor = d.get("ats") or d.get("source") or "?"
        if hits:
            elig[vendor] += 1
            covered[vendor] += listed
            if age(row) == 0:
                today_elig += 1
                today_cov += listed
        else:
            elig_fam += 1
            covered_fam += listed
        if listed or not hits:
            continue
        live = fit_score.classify_role(d.get("title_raw") or "")
        tab = feed.SOURCE_WORKDAY if d.get("source") == feed.SOURCE_WORKDAY else feed.SOURCE_CAREER
        if out["tabs"][tab].get("deferred_to_crawl"):
            why = "deferred_to_crawl"
        elif fam_set and d.get("role_family") not in fam_set:
            why = f"filed_as:{d.get('role_family')}"
        elif feed._contradicts_its_family(d):
            why = "non_tech_by_taxonomy"
        elif fam_set and live is not None and live not in fam_set:
            why = f"title_reads:{live}"
        else:
            why = "unexplained"
        miss[why].append(d)
    te, tc = sum(elig.values()), sum(covered.values())
    out["truth"] = {"docs": len(docs), "excluded": dict(gone), "title_eligible": te, "title_listed": tc,
                    "title_coverage": pct(tc, te), "family_only_eligible": elig_fam,
                    "family_only_listed": covered_fam, "family_only_coverage": pct(covered_fam, elig_fam),
                    "today_eligible": today_elig, "today_listed": today_cov,
                    "today_coverage": pct(today_cov, today_elig)}
    out["by_vendor"] = {v: f"{covered[v]}/{n} {pct(covered[v], n)}" for v, n in elig.most_common()}
    out["missing"] = {k: len(v) for k, v in sorted(miss.items(), key=lambda kv: -len(kv[1]))}
    out["missing_samples"] = {k: [f"{d.get('title_raw')} | {d.get('employer_name')} | {d.get('ats')}"
                                  for d in v[:5]] for k, v in list(miss.items())}
    if te >= 20 and tc / te < 0.8:
        flags.append("LOW_COVERAGE")
    gaps = [v for v, n in elig.items() if n >= 30 and covered[v] / n < 0.6]
    if gaps:
        flags.append("VENDOR_GAP(" + ",".join(gaps) + ")")
    misfiled = sum(len(v) for k, v in miss.items() if k.startswith("filed_as:"))
    if misfiled >= 20:
        flags.append(f"MISFILED({misfiled})")
    out["seconds"] = round(time.time() - t_user, 1)
    return out


def show(r: dict[str, Any]) -> None:
    print(f"\n=== Board  [{r.get('seconds')}s]  flags: {' '.join(r['flags']) or 'none'}")
    print(f"  resumes={r['resumes']} skills={r['skills']} years={r['years']} levels={r['levels']} "
          f"request={r['request']} titles={len(r['titles'])}")
    print(f"  families: board={r['families']} resume={r['resume_families']}")
    print(f"  tabs: {r.get('tabs')}  stored: {r['snapshot']}")
    if ONLY:
        print("  seed phrases missing from the current search:", r["unsearched_seed_phrases"])
        print("  per title:", {p: dict(c) for p, c in r["by_title"].items()})
        for name, sources in r["registry_sources"].items():
            print(f"  {name}: registry sources={sources}, title counts={dict(r['by_employer'][name])}")
    print(f"  estimated default view: {r.get('shown')}  scores(7d): {r.get('scores_7d')}")
    print(f"  vendors on board: {r.get('vendors_on_board')}")
    if r.get("off_target_top50"):
        print(f"  off-target in top 50: {r['off_target_top50']}  e.g. {r['off_target_samples']}")
    if "truth" in r:
        print(f"  truth: {r['truth']}")
        print(f"  title coverage by vendor: {r['by_vendor']}")
        print(f"  missing (title-matched, eligible): {r['missing']}")
        for k, v in r["missing_samples"].items():
            print(f"    {k}: {v[:3]}")


def main() -> None:
    db = DBConnect().get_db()
    employers = [name.strip() for name in os.environ.get("AUDIT_EMPLOYERS", "").split("|") if name.strip()]
    q = {"email": {"$regex": f"^{re.escape(ONLY)}$", "$options": "i"}} if ONLY else {}
    emails = [u["email"] for u in db.users.find(q, {"email": 1}).sort("last_login", -1) if u.get("email")]
    if ONLY and len(emails) > 1:
        raise SystemExit("Ambiguous account. No dashboard was evaluated.")
    if ONLY and not emails:
        raise SystemExit("No matching user in this database. No dashboard was evaluated.")
    print(f"auditing {len(emails)} users, window {DAYS}d, at {NOW.isoformat()}")
    results, fh = [], (open(JSON_OUT, "a") if JSON_OUT else None)
    for e in emails:
        try:
            r = audit_user(e, employers=employers)
        except Exception as exc:  # one bad account must not end the audit
            if ONLY:
                raise
            r = {"email": e, "flags": [f"AUDIT_ERROR:{type(exc).__name__}"]}
            print(f"\n=== Board ERROR {r['flags'][0]}")
        else:
            show(r)
        results.append(r)
        if fh:
            fh.write(json.dumps({k: v for k, v in r.items() if k != "email"}, default=str) + "\n")
            fh.flush()
        sys.stdout.flush()
    print("\n=== SUMMARY")
    flag_counts = Counter(re.sub(r"\(.*", "", f) for r in results for f in r["flags"])
    print("flags across users:", dict(flag_counts.most_common()))
    tot_e = sum((r.get("truth") or {}).get("title_eligible", 0) for r in results)
    tot_c = sum((r.get("truth") or {}).get("title_listed", 0) for r in results)
    print(f"title-matched eligible postings listed, all users: {tot_c}/{tot_e} {pct(tot_c, tot_e)}")
    vend = defaultdict(lambda: [0, 0])
    for r in results:
        for v, s in (r.get("by_vendor") or {}).items():
            a, b = s.split()[0].split("/")
            vend[v][0] += int(a)
            vend[v][1] += int(b)
    print("by vendor, all users:", {v: f"{a}/{b} {pct(a, b)}" for v, (a, b) in
                                    sorted(vend.items(), key=lambda kv: -kv[1][1])})
    reasons = Counter()
    for r in results:
        for k, n in (r.get("missing") or {}).items():
            reasons[re.sub(r":.*", "", k) if not k.startswith("filed_as") else k] += n
    print("why title-matched eligible postings were missing, all users:", dict(reasons.most_common(15)))


if __name__ == "__main__":
    main()
