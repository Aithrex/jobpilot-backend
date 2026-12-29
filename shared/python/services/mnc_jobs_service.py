"""MNCs / Big-Tech search — third variant of the career-pages engine.

Fans out across the curated MNC_CATALOG (mnc_catalog.py) with one task per
company, dispatching per engine:

  career_pages - board ATS JSON APIs (reuses career_pages_service.FETCHERS)
  enterprise   - Amazon / Eightfold / Phenom search APIs (reuses
                 career_pages_service.ENTERPRISE_FETCHERS)
  workday      - the public Workday CXS endpoint (reuses
                 workday_cxs_fetcher._fetch_tenant; NVIDIA-style configs)
  orc          - Oracle Recruiting Cloud public CE API (reuses
                 career_pages_service ENTERPRISE_FETCHERS["orc"];
                 JPMorgan Chase / Oracle, host + site_number per row)
  uber         - Uber's first-party careers search API (reuses
                 ENTERPRISE_FETCHERS["uber"]; single company, no config)
  aggregator   - JSearch "<title> <company>" for bot-walled companies
                 (Google/Meta/Apple/Tesla/...) with a STRICT employer-name
                 match so only that company's postings pass; skipped
                 gracefully (and reported in diagnostics) without a key.

Everything downstream — resume profile, query/skill terms, US filter,
relevance gate, deterministic scoring, ranking, streaming partials, caching —
is the SAME pipeline as run_career_pages_search, so the result renders in the
existing WorkdayJobsPanel unchanged. No LLM anywhere.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, TimeoutError, as_completed
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Set, Tuple  # noqa: F401

from services.career_pages_service import (
    ENTERPRISE_FETCHERS,
    FETCHERS,
    _apply_career_sponsorship,
    _drain_pools,
    _enrich_details,
    _keep_relevant,
    _keep_us,
    _posted_text,
    _read_cache,
    _write_cache,
)
from services.domain_classifier import user_role_noun_re
from services.mnc_catalog import MNC_CATALOG, MNC_ENGINES, MNC_SECTORS, board_slug
from services.workday_cxs_fetcher import WorkdayUnavailable, _fetch_tenant
from services.workday_jobs_service import (
    GLOBAL_KEEP,
    WINDOW_DAYS,
    _IN_LAMBDA,
    _SERVER_BOUNDS,
    _attach_feasibility,
    _attach_sponsorship,
    _build_match_regex,
    _clamp_tz_offset,
    _days_ago,
    _derive_query_terms,
    _derive_skill_terms,
    _env_int,
    _load_resume_profile,
    _role_matchers,
    _score_jobs,
)

logger = logging.getLogger(__name__)

# ~69 companies (vs career-pages' ~624) — a smaller pool finishes well inside
# the resume Lambda's 300s budget even with the per-term enterprise/workday
# fan-in. Env-overridable, optional (defaults always work).
OVERALL_TIMEOUT = _env_int("MNC_OVERALL_TIMEOUT", 180 if _SERVER_BOUNDS else 420)
MAX_WORKERS = _env_int("MNC_MAX_WORKERS", 16 if _SERVER_BOUNDS else 32)
PER_COMPANY_KEEP = 30
DETAIL_ENRICH_TOP = 150
DETAIL_ENRICH_RECENT = 150
STREAM_EVERY_TASKS = 8
STREAM_TOP = 120
MAX_QUERY_TERMS = 4
TOTAL_TERMS_CAP = 6
WORKDAY_TERM_CAP = 3      # per-term fan-in, like the enterprise fetchers
AGGREGATOR_TERM_CAP = 2   # JSearch calls cost RapidAPI credits — keep tight
WORKDAY_PER_TERM_LIMIT = 20
RESULT_SCHEMA_VERSION = 2
FREE_RETRY_SECONDS = 10 * 60

CACHE_COLLECTION = "mnc_pages_cache"
CACHE_TTL_SECONDS = 6 * 3600
CACHE_FRESH_SECONDS = 3 * 3600


# ----------------------------------------------------------------------
# Cost classes
# ----------------------------------------------------------------------
# Every source in this catalog is one of two cost classes:
#
#   free — the company's OWN ATS/careers API. Unmetered: the only cost is our
#          own egress, so an anonymous caller can safely fan out across it.
#   paid — a metered third-party aggregator. Today that is JSearch on RapidAPI
#          (engine "aggregator"), which bills PER CALL against a plan quota.
#
# Anonymous/guest traffic must never spend a paid source: an unauthenticated
# visitor could otherwise burn the platform's RapidAPI credits at will. Callers
# opt into that protection with payload["exclude_paid"] (alias "guest_safe"),
# which drops paid rows BEFORE any fetch. Authed callers default to False and
# keep full coverage.
#
# NOTE: a missing JSEARCH_API_KEY is NOT the control here. The key IS
# configured in this deployment; the cost class is.
COST_CLASS_FREE = "free"
COST_CLASS_PAID = "paid"

ENGINE_COST_CLASS = {
    "career_pages": COST_CLASS_FREE,   # board ATS JSON APIs
    "enterprise": COST_CLASS_FREE,     # Amazon / Eightfold / Phenom
    "workday": COST_CLASS_FREE,        # public Workday CXS
    "orc": COST_CLASS_FREE,            # Oracle Recruiting Cloud CE
    "uber": COST_CLASS_FREE,           # Uber first-party careers API
    "aggregator": COST_CLASS_PAID,     # JSearch / RapidAPI — metered
}


def cost_class_for_engine(engine: Any) -> str:
    """Cost class of a catalog engine. An UNKNOWN engine is treated as paid:
    a new metered source must be opted in explicitly, never inherited into
    anonymous traffic by omission."""
    return ENGINE_COST_CLASS.get(str(engine or ""), COST_CLASS_PAID)


def is_paid_source(row: Dict[str, Any]) -> bool:
    return cost_class_for_engine((row or {}).get("engine")) == COST_CLASS_PAID


# ----------------------------------------------------------------------
# Catalog helpers
# ----------------------------------------------------------------------

def _source_kind(row: Dict[str, Any]) -> str:
    """The source label used as `ats` in the catalog summary and cache key."""
    engine = row.get("engine")
    if engine == "career_pages":
        return row["ats"]
    if engine == "enterprise":
        return row["fetcher"]
    if engine in ("workday", "orc", "uber"):
        return engine
    return "aggregator"


def _company_dict(row: Dict[str, Any]) -> Dict[str, Any]:
    """Adapt an MNC row to the company dict the career-pages fetchers expect."""
    engine = row.get("engine")
    if engine == "career_pages":
        ats = row["ats"]
    elif engine in ("orc", "uber"):
        ats = engine
    else:
        ats = row.get("fetcher", "")
    return {
        "display_name": row["display_name"],
        "ats": ats,
        "slug": board_slug(row),
        "industry": row["sector"],
        "host": row.get("host", ""),
        "extra": row.get("extra") or {},
    }


# ----------------------------------------------------------------------
# Per-engine fetchers (module-level names so tests can monkeypatch them)
# ----------------------------------------------------------------------

def _fetch_board(row: Dict[str, Any]) -> List[Dict[str, Any]]:
    return FETCHERS[row["ats"]](_company_dict(row))


def _fetch_enterprise(row: Dict[str, Any], terms: List[str]) -> List[Dict[str, Any]]:
    jobs = ENTERPRISE_FETCHERS[row["fetcher"]](_company_dict(row), terms)
    # Same posting often matches several terms — dedupe here.
    return list({j["job_id"]: j for j in jobs}.values())


def _fetch_orc(row: Dict[str, Any], terms: List[str]) -> List[Dict[str, Any]]:
    jobs = ENTERPRISE_FETCHERS["orc"](_company_dict(row), terms)
    return list({j["job_id"]: j for j in jobs}.values())


def _fetch_uber(row: Dict[str, Any], terms: List[str]) -> List[Dict[str, Any]]:
    jobs = ENTERPRISE_FETCHERS["uber"](_company_dict(row), terms)
    return list({j["job_id"]: j for j in jobs}.values())


def _normalize_workday(row: Dict[str, Any], raw: Dict[str, Any]) -> Dict[str, Any]:
    days = _days_ago(raw.get("date_posted") or "")
    return {
        "job_id": raw.get("job_id") or f"workday:{row['slug']}:{raw.get('apply_link', '')[-24:]}",
        "title": str(raw.get("title") or "").strip()[:200],
        "company": row["display_name"],
        "tenant": row["slug"],
        "ats": "workday",
        "industry": row["sector"],
        "location": str(raw.get("location") or "").strip()[:160],
        "country_hint": "",
        "date_posted": raw.get("date_posted") or "",
        "days_ago": days,
        "posted_text": raw.get("posted_text") or _posted_text(days),
        "apply_link": raw.get("apply_link") or "",
        "description": "",
        "is_remote": bool(raw.get("is_remote")),
        "source": "Workday",
    }


def _fetch_workday(row: Dict[str, Any], terms: List[str], *,
                   failed: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    options = {"verified_site": True} if row.get("verified_site") else {}
    for term in (terms[:WORKDAY_TERM_CAP] or [""]):
        try:
            out.extend(_fetch_tenant(
                row["tenant"], row["wd_host"], row["site"], row["display_name"],
                term, "", limit=WORKDAY_PER_TERM_LIMIT, **options,
            ))
        except WorkdayUnavailable as exc:
            if failed is None:
                raise
            out.extend(exc.partial)
            failed.append("WorkdayUnavailable")
            if exc.refused:
                break
    normalized = [_normalize_workday(row, j) for j in out]
    return list({j["job_id"]: j for j in normalized}.values())


# Legal-form / generic suffix tokens stripped from the END of employer names
# before the strict match ("Google LLC" -> "google", "Uber Technologies,
# Inc." -> "uber"). Both sides of the comparison run through the same
# normalizer, so display names lose their suffixes identically.
_NAME_SUFFIXES = frozenset({
    "inc", "incorporated", "corp", "corporation", "llc", "llp", "ltd",
    "limited", "co", "company", "plc", "se", "ag", "sa", "nv", "gmbh",
    "group", "holdings", "technologies", "usa", "us",
})
_NAME_CLEAN_RE = re.compile(r"[^a-z0-9]+")


def _normalize_employer(name: str) -> str:
    toks = [t for t in _NAME_CLEAN_RE.sub(" ", str(name or "").lower()).split() if t]
    while toks and toks[0] == "the":
        toks.pop(0)
    while toks and toks[-1] in _NAME_SUFFIXES:
        toks.pop()
    return " ".join(toks)


# --------------------------------------------------------------------------
# Which catalog employers the crawl inventory already carries.
#
# The For-you board is ONE list. Its two inventory tabs already hold every
# employer the crawler reads - 60 of these 69 included (Amazon, Google, Apple,
# NVIDIA, JPMorgan... measured 2026-11-02) - scored with the user's parsed
# resumes and each posting's stored requirements. Live-crawling those
# employers again added copies scored from a bare skill list and mostly no
# description (median 40 against 52-62), and spent up to 180 s of the box's
# CPU per board build. The board crawls live only what the inventory lacks.
# --------------------------------------------------------------------------
INVENTORY_HELD_MIN = _env_int("MNC_INVENTORY_HELD_MIN", 20)
_HELD_TTL_SECONDS = 6 * 3600
_held_cache: Dict[str, Any] = {"at": 0.0, "slugs": None}
#: The grouped read both `inventory_held_slugs` and `company_type` use:
#: active postings counted per (source, tenant, employer name). One read
#: per process every six hours, shared, so a second consumer costs nothing.
_groups_cache: Dict[str, Any] = {"at": 0.0, "groups": None}
#: The inventory `source` an engine's postings land under; None = any source.
_ENGINE_SOURCE = {"workday": "workday", "career_pages": "career-pages",
                  "enterprise": "career-pages", "orc": "oracle", "uber": "career-pages"}


def _inventory_keys(row: Dict[str, Any]) -> Tuple[Optional[str], set, set]:
    """(source, tenants, normalized names) that identify one catalog employer."""
    tenants = {str(row.get("slug") or "").lower(), str(row.get("tenant") or "").lower()}
    if row.get("engine") == "orc" and row.get("host"):
        tenants.add(str(row["host"]).split(".")[0].lower())   # jpmc.fa.oraclecloud.com
    names = {_normalize_employer(row["display_name"])}
    names.update(_normalize_employer(a) for a in row.get("aliases") or [])
    tenants.discard("")
    names.discard("")
    return _ENGINE_SOURCE.get(str(row.get("engine") or "")), tenants, names


def reset_inventory_held_cache() -> None:
    _held_cache.update(at=0.0, slugs=None)
    _groups_cache.update(at=0.0, groups=None)


def inventory_groups(now: Optional[float] = None) -> Optional[List[Dict[str, Any]]]:
    """Active postings counted per (source, tenant, employer name), or None
    when the inventory cannot be read. Cached for six hours per process."""
    import time as _time
    now = _time.time() if now is None else now
    if _groups_cache["groups"] is not None and now - _groups_cache["at"] < _HELD_TTL_SECONDS:
        return _groups_cache["groups"]
    try:
        from utils.db_connect import DBConnect
        groups = list(DBConnect().get_db().job_postings.aggregate([
            {"$match": {"status": "active"}},
            {"$group": {"_id": {"s": "$source", "t": "$tenant", "n": "$employer_name"},
                        "c": {"$sum": 1}}},
        ], allowDiskUse=True))
    except Exception as exc:
        logger.warning("mnc: inventory coverage unreadable (%s)", type(exc).__name__)
        return None
    _groups_cache.update(at=now, groups=groups)
    return groups


def inventory_held_slugs(now: Optional[float] = None) -> Optional[set]:
    """Catalog slugs with at least `INVENTORY_HELD_MIN` active postings in the
    crawl inventory, or None when the inventory cannot be read (the caller then
    crawls the whole catalog, exactly as before). One grouped read of active
    postings, cached for six hours."""
    import time as _time
    now = _time.time() if now is None else now
    if _held_cache["slugs"] is not None and now - _held_cache["at"] < _HELD_TTL_SECONDS:
        return set(_held_cache["slugs"])
    groups = inventory_groups(now)
    if groups is None:
        logger.warning("mnc: inventory coverage unreadable; crawling the catalog")
        return None
    by_tenant: Dict[Tuple[str, str], int] = {}
    by_name: Dict[str, int] = {}
    for g in groups:
        key, c = g.get("_id") or {}, int(g.get("c") or 0)
        src, ten = str(key.get("s") or ""), str(key.get("t") or "").lower()
        by_tenant[(src, ten)] = by_tenant.get((src, ten), 0) + c
        name = _normalize_employer(key.get("n") or "")
        if name:
            by_name[name] = by_name.get(name, 0) + c
    held = set()
    for row in MNC_CATALOG:
        source, tenants, names = _inventory_keys(row)
        n_tenant = sum(c for (s, t), c in by_tenant.items()
                       if t in tenants and (source is None or s == source))
        n_name = sum(by_name.get(n, 0) for n in names)
        if max(n_tenant, n_name) >= INVENTORY_HELD_MIN:
            held.add(row["slug"])
    _held_cache.update(at=now, slugs=frozenset(held))
    return held


def _employer_allowed(row: Dict[str, Any], employer_name: str) -> bool:
    """STRICT employer gate for aggregator rows — exact normalized-name match
    only, so "Google Operations Center" / "Apple Bank" never ride in on a
    "Google" / "Apple" search."""
    norm = _normalize_employer(employer_name)
    if not norm:
        return False
    allowed = {_normalize_employer(row["display_name"])}
    allowed.update(_normalize_employer(a) for a in row.get("aliases") or [])
    allowed.discard("")
    return norm in allowed


def _normalize_aggregator(row: Dict[str, Any], raw: Dict[str, Any]) -> Dict[str, Any]:
    date_posted = raw.get("date_posted") or ""
    days = _days_ago(date_posted)
    return {
        "job_id": f"aggregator:{row['slug']}:{raw.get('job_id') or ''}",
        "title": str(raw.get("title") or "").strip()[:200],
        "company": row["display_name"],
        "tenant": row["slug"],
        "ats": "aggregator",
        "industry": row["sector"],
        "location": str(raw.get("location") or "").strip()[:160],
        "country_hint": "us",   # JSearch queried with country=us
        "date_posted": date_posted,
        "days_ago": days,
        "posted_text": _posted_text(days) or str(raw.get("posted_text") or ""),
        "apply_link": raw.get("apply_link") or "",
        "description": str(raw.get("description") or "")[:5000],
        "is_remote": bool(raw.get("is_remote")),
        "source": "JSearch",
    }


class _PartialAggregatorSearch(Exception):
    """A later query failed after the employer had already returned matches."""

    def __init__(self, jobs, diagnostic):
        super().__init__(diagnostic)
        self.jobs = jobs
        self.diagnostic = diagnostic


def _fetch_aggregator(row: Dict[str, Any], terms: List[str]) -> List[Dict[str, Any]]:
    from services.job_service import get_job_service
    svc = get_job_service()
    out: List[Dict[str, Any]] = []
    for term in terms[:AGGREGATOR_TERM_CAP]:
        try:
            raw = svc._search_jsearch_raw(
                query=f"{term} {row['display_name']}",
                location="United States",
                date_posted="month",   # aligned with the 30d WINDOW_DAYS window
                remote_only=False,
                employment_type="",
            )
        except Exception as exc:
            if not out:
                raise
            from services.job_service import JSearchUnavailable
            code = exc.diagnostic if isinstance(exc, JSearchUnavailable) else type(exc).__name__
            raise _PartialAggregatorSearch(out, code) from exc
        for j in raw:
            if not _employer_allowed(row, j.get("company") or ""):
                continue
            out.append(_normalize_aggregator(row, j))
    return list({j["job_id"]: j for j in out}.values())


def _jsearch_configured() -> bool:
    try:
        from services.job_service import JobService
        return bool(JobService._get_jsearch_key())
    except Exception:
        return False


# ----------------------------------------------------------------------
# Cache (same two-tier pattern as career-pages, own collection)
# ----------------------------------------------------------------------

def _get_cache_collection():
    try:
        from utils.db_connect import DBConnect
        db = DBConnect().get_db()
        coll = db[CACHE_COLLECTION]
        try:
            # Named explicitly so scripts/migrate_indexes.py can re-assert the
            # same specs on a fresh DB without a name conflict.
            coll.create_index("cached_at", expireAfterSeconds=CACHE_TTL_SECONDS,
                              name="mnc_pages_cache_ttl")
            coll.create_index("cache_key")
        except Exception:
            pass
        return coll
    except Exception as e:
        logger.warning("mnc-jobs: cache unavailable: %s", e)
        return None


def _cache_key(rows: List[Dict[str, Any]], titles: List[str], skills: List[str], us_only: bool) -> str:
    basis = json.dumps({
        "v": RESULT_SCHEMA_VERSION,
        "slugs": sorted(f"{_source_kind(r)}:{r['slug']}" for r in rows),
        # Fetchers cap ordered titles and pre-cache relevance also uses
        # full role nouns and up to 30 skills, beyond the query terms.
        "titles": titles,
        "skills": skills[:30],
        "us": bool(us_only),
    }, sort_keys=True)
    return hashlib.sha256(basis.encode()).hexdigest()


# ----------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------

def run_mnc_search(
    payload: Dict[str, Any],
    partial_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Execute one MNCs search (async job runner entry, job_type mnc_jobs).

    payload mirrors the Career Pages tab: titles, industries (sector keys),
    companies (slugs), location (unused server-side beyond US filter),
    remote_only, us_only, force_refresh, user_email.
    """
    titles = [str(t).strip() for t in (payload.get("titles") or []) if str(t or "").strip()]
    industries = {str(i).strip() for i in (payload.get("industries") or []) if str(i or "").strip()}
    companies = {str(x).strip().lower() for x in (payload.get("companies") or []) if str(x or "").strip()}
    remote_only = bool(payload.get("remote_only", False))
    us_only = bool(payload.get("us_only", True))
    # Salary floor on the legacy crawl path - see career_pages_service.
    _min_salary = payload.get("min_salary")
    _include_unknown_salary = payload.get("include_unknown_salary")
    _include_unknown_salary = (True if _include_unknown_salary is None
                               else bool(_include_unknown_salary))
    force_refresh = bool(payload.get("force_refresh", False))
    user_email = str(payload.get("user_email") or "")
    # Viewer timezone (recency in the USER's calendar day) + optional tighter
    # fan-out budget for embedded callers (guest scan). See workday service.
    tz_offset = _clamp_tz_offset(payload.get("tz_offset_minutes"))
    try:
        overall_timeout = min(OVERALL_TIMEOUT, max(30, int(payload.get("overall_timeout") or OVERALL_TIMEOUT)))
    except (TypeError, ValueError):
        overall_timeout = OVERALL_TIMEOUT
    # Detail-enrichment cap for embedded callers (guest scan) — shrink only.
    try:
        _enrich_cap = int(payload.get("enrich_top")) if payload.get("enrich_top") else None
    except (TypeError, ValueError):
        _enrich_cap = None
    enrich_top_n = min(DETAIL_ENRICH_TOP, _enrich_cap) if _enrich_cap else DETAIL_ENRICH_TOP
    enrich_recent_n = min(DETAIL_ENRICH_RECENT, _enrich_cap) if _enrich_cap else DETAIL_ENRICH_RECENT

    rows = [
        r for r in MNC_CATALOG
        if r.get("engine") in MNC_ENGINES
        and (not industries or r.get("sector") in industries)
        and (not companies or r["slug"].lower() in companies)
    ]
    diagnostics: Dict[str, Any] = {"task_errors": 0}
    # cost_class gate (guest-safe runs): drop metered aggregator rows BEFORE
    # any fetch, exactly like the missing-key path below. Default False, so
    # authed callers are unchanged.
    exclude_paid = bool(payload.get("exclude_paid") or payload.get("guest_safe"))
    if exclude_paid:
        paid = sorted(r["slug"] for r in rows if is_paid_source(r))
        if paid:
            diagnostics["paid_sources_excluded"] = paid
            logger.info("mnc-jobs: guest-safe run; skipping %d paid "
                        "(cost_class=%s) companies", len(paid), COST_CLASS_PAID)
        rows = [r for r in rows if not is_paid_source(r)]
    configured = _jsearch_configured()
    if not configured:
        skipped = sorted(r["slug"] for r in rows if r["engine"] == "aggregator")
        if skipped:
            diagnostics["aggregator_skipped"] = skipped
            logger.info("mnc-jobs: JSEARCH_API_KEY not configured; skipping %d "
                        "aggregator companies", len(skipped))
        rows = [r for r in rows if r["engine"] != "aggregator"]

    skills, resume_years = _load_resume_profile(user_email)
    # Anonymous callers (guest scan) pass parsed skills/years directly so
    # scoring quality matches an authed run. Never overrides a real profile.
    if not user_email:
        payload_skills = [str(s).strip() for s in (payload.get("resume_skills") or []) if str(s or "").strip()]
        if payload_skills:
            skills = payload_skills[:60]
        try:
            if payload.get("resume_years") is not None:
                resume_years = max(0, int(payload["resume_years"]))
        except (TypeError, ValueError):
            pass
    title_terms = _derive_query_terms(titles, cap=MAX_QUERY_TERMS)
    # Widen tier-1 recall to the user's OWN profession (unions with the
    # engineering net, so tech users are unaffected).
    role_noun_re = user_role_noun_re(titles)
    skill_terms = _derive_skill_terms(skills, title_terms,
                                      cap=TOTAL_TERMS_CAP - len(title_terms))
    terms = title_terms + skill_terms
    term_res = [re.compile(re.escape(t), re.IGNORECASE) for t in title_terms]
    # Broaden title matching: individual role tokens too ("devops engineer"
    # must keep "Senior DevOps & Platform Engineer").
    for t in title_terms:
        toks = [w for w in t.split() if len(w) > 3]
        if len(toks) >= 2:
            term_res.append(re.compile(
                r".*".join(re.escape(w) for w in toks), re.IGNORECASE))
    skill_res = [rx for rx in (_build_match_regex(s) for s in skills[:30]) if rx]

    errors: List[str] = []
    coll = _get_cache_collection()
    key = _cache_key(rows, titles, skills, us_only)
    paid_fallback = bool(user_email and configured and not exclude_paid
                         and any(r.get("aggregator_fallback") for r in rows))
    if paid_fallback:
        # Do not mix a fallback response with the free-only cache.
        key = hashlib.sha256((key + ":fallback").encode()).hexdigest()
    metadata: Dict[str, Any] = {}
    raw_jobs: Optional[List[Dict[str, Any]]] = None
    # Only an explicit, authenticated retry can repeat metered failures.
    # Keep the original cache timestamp and the provider's shared backoff.
    retry_failed = bool(force_refresh and user_email and payload.get("retry_failed")
                        and payload.get("board") == "for_you" and not exclude_paid)
    if not force_refresh or retry_failed:
        raw_jobs = _read_cache(coll, key, metadata=metadata)
    failures = dict(metadata.get("failed_sources") or {})
    todo = rows if raw_jobs is None else []
    if raw_jobs is not None and failures:
        attempted = metadata.get("attempted_at") or metadata["cached_at"]
        age = (datetime.now(timezone.utc) - attempted.replace(tzinfo=timezone.utc)).total_seconds()
        if retry_failed:
            todo = [r for r in rows if r["slug"] in failures]
        elif age >= FREE_RETRY_SECONDS:
            todo = [r for r in rows if r["slug"] in failures and not is_paid_source(r)]
    cache_hit = raw_jobs is not None and not todo

    companies_total = len(rows)
    companies_done = 0
    companies_with_results = 0

    if not cache_hit:
        collected = list(raw_jobs or [])
        done = companies_total - len(todo)
        hits = {j.get("tenant") for j in collected}
        matchers = _role_matchers(titles)
        stream_rx = [(s, _build_match_regex(s)) for s in skills[:30]]
        prov_cache: Dict[str, Tuple[int, List[str]]] = {}

        def _provisional(j: Dict[str, Any]) -> Tuple[int, List[str]]:
            cached = prov_cache.get(j["job_id"])
            if cached is None:
                blob = (j["title"] + "\n" + (j.get("description") or "")[:1500]).lower()
                tl = j["title"].lower()
                tm = any(all(tok in tl for tok in m) for m in matchers)
                matched = [s for s, rx in stream_rx if rx is not None and rx.search(blob)]
                score = min(100, min(55, len(matched) * 6) + (45 if tm else (20 if matched else 0)))
                if not skills and not tm:
                    score = 15
                cached = (score, matched[:8])
                prov_cache[j["job_id"]] = cached
            return cached

        def _snapshot() -> None:
            if not partial_cb:
                return
            rows_snap = list({j["job_id"]: dict(j) for j in collected}.values())
            for j in rows_snap:
                sc, mt = _provisional(j)
                j["match_score"] = sc
                j["matched_skills"] = mt
                j.setdefault("missing_skills", [])
            rows_snap.sort(key=lambda x: (
                -x["match_score"],
                x.get("days_ago") if x.get("days_ago") is not None else 99))
            try:
                partial_cb({
                    "progress": {"tenants_done": done,
                                 "tenants_total": companies_total,
                                 "jobs_found": len(rows_snap)},
                    "jobs": [
                        {k: v for k, v in j.items() if k not in ("description", "_meta", "_exp", "_fam_counts")}
                        for j in rows_snap[:STREAM_TOP]
                    ],
                    "total": len(rows_snap),
                    "streaming": True,
                })
            except Exception:
                pass

        def _one_company(r: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], Optional[str]]:
            # Belt and braces: paid rows are already filtered out above, so
            # this can only fire if a future caller reaches _one_company by
            # another path. Spending a metered call is not recoverable.
            if exclude_paid and is_paid_source(r):
                return [], None
            term_errors = []
            try:
                engine = r["engine"]
                if engine == "career_pages":
                    jobs_c = _fetch_board(r)
                elif engine == "enterprise":
                    jobs_c = _fetch_enterprise(r, title_terms)
                elif engine == "workday":
                    if r.get("verified_site"):
                        jobs_c = _fetch_workday(r, title_terms, failed=term_errors)
                        # Retain Walmart's prior authenticated path if its
                        # direct board fails. Never bill a free cache retry.
                        if (term_errors and r.get("aggregator_fallback") and paid_fallback
                                and raw_jobs is None and not jobs_c):
                            logger.warning("mnc-jobs: direct board unavailable slug=%s, trying aggregator",
                                           r["slug"])
                            jobs_c = _fetch_aggregator(r, title_terms)
                            term_errors.clear()
                    else:
                        jobs_c = _fetch_workday(r, title_terms)
                elif engine == "orc":
                    jobs_c = _fetch_orc(r, title_terms)
                elif engine == "uber":
                    jobs_c = _fetch_uber(r, title_terms)
                else:
                    jobs_c = _fetch_aggregator(r, title_terms)
            except _PartialAggregatorSearch as exc:
                jobs_c = exc.jobs
                term_errors.append(exc.diagnostic)
            except Exception as e:
                from services.job_service import JSearchUnavailable
                if isinstance(e, JSearchUnavailable):
                    return [], e.diagnostic
                return [], type(e).__name__
            jobs_c = [j for j in jobs_c
                      if j.get("days_ago") is not None and j["days_ago"] <= WINDOW_DAYS]
            if us_only:
                jobs_c = [j for j in jobs_c if _keep_us(j)]
            jobs_c = _keep_relevant(jobs_c, term_res, skill_res, role_noun_re)
            jobs_c.sort(key=lambda j: (j.get("_tier", 1), j.get("days_ago") or 0))
            jobs_c = jobs_c[:PER_COMPANY_KEEP]
            for j in jobs_c:
                j.pop("_tier", None)
                j["sector"] = r["sector"]
            return jobs_c, term_errors[0] if term_errors else None

        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            futures = {pool.submit(_one_company, r): r for r in todo}
            pending_slugs = {r["slug"] for r in todo}
            try:
                for fut in as_completed(futures, timeout=overall_timeout):
                    r = futures[fut]
                    done += 1
                    try:
                        items, err = fut.result()
                    except Exception as e:  # pragma: no cover
                        items, err = [], type(e).__name__
                    pending_slugs.discard(r["slug"])
                    if err:
                        failures[r["slug"]] = err
                    else:
                        failures.pop(r["slug"], None)
                        # A successful retry replaces this employer's earlier
                        # partial rows, including when it now has no vacancies.
                        if raw_jobs:
                            tenant = board_slug(r)
                            collected = [j for j in collected if j.get("tenant") != tenant]
                            hits.discard(tenant)
                    if items:
                        hits.add(board_slug(r))
                        collected.extend(items)
                    if partial_cb and done % STREAM_EVERY_TASKS == 0:
                        _snapshot()
            except TimeoutError:
                failures.update(dict.fromkeys(pending_slugs, "TimeoutError"))
                errors.append(f"timeout: {len(pending_slugs)} companies did not finish")
                for f in futures:
                    if not f.done():
                        f.cancel()
        companies_done = done
        companies_with_results = len(hits)
        raw_jobs = list({j["job_id"]: j for j in collected}.values())
        metadata.update(failed_sources=failures, attempted_at=datetime.now(timezone.utc))
        _write_cache(coll, key, raw_jobs, metadata=metadata)
        if failures:
            logger.warning("mnc-jobs: failed sources=%s", failures)
    else:
        companies_done = companies_total
        companies_with_results = len({j.get("tenant") for j in raw_jobs})
    diagnostics.update(task_errors=len(failures), failed_sources=failures)

    # Serve path: recompute recency IN THE VIEWER'S TIMEZONE, apply window +
    # remote filters.
    jobs = []
    for j0 in raw_jobs:
        j = dict(j0)
        days = _days_ago(j.get("date_posted") or "", tz_offset)
        if days is None or days > WINDOW_DAYS:
            continue
        j["days_ago"] = days
        j["posted_text"] = _posted_text(days)
        jobs.append(j)
    if remote_only:
        jobs = [j for j in jobs if j.get("is_remote")]

    def _rank(items: List[Dict[str, Any]]) -> None:
        items.sort(key=lambda j: (
            -(j.get("match_score") or 0),
            j.get("days_ago") if j.get("days_ago") is not None else 99))

    jobs = _score_jobs(jobs, titles, skills, skill_terms, resume_years)
    _rank(jobs)

    if partial_cb:
        try:
            partial_cb({
                "progress": {"tenants_done": companies_total,
                             "tenants_total": companies_total,
                             "jobs_found": len(jobs), "phase": "details"},
                "jobs": [{k: v for k, v in j.items() if k not in ("description", "_meta", "_exp", "_fam_counts")}
                         for j in jobs[:STREAM_TOP]],
                "total": len(jobs), "streaming": True,
            })
        except Exception:
            pass

    top = jobs[:enrich_top_n] + [
        j for j in jobs[enrich_top_n:]
        if (j.get("days_ago") if j.get("days_ago") is not None else 99) <= 3
    ][:enrich_recent_n]
    if _enrich_details(top):
        _score_jobs(top, titles, skills, skill_terms, resume_years)
        _rank(jobs)
        if coll is not None:
            by_id = {j["job_id"]: j for j in top if j.get("description")}
            for rj in raw_jobs:
                e = by_id.get(rj["job_id"])
                if e is not None:
                    rj["description"] = e["description"]
            _write_cache(coll, key, raw_jobs, metadata=metadata)

    jobs = jobs[:GLOBAL_KEEP]
    _attach_feasibility(jobs, skills, resume_years)
    _rank(jobs)
    _attach_sponsorship(jobs)
    _apply_career_sponsorship(jobs)
    _drain_pools()

    window_counts = {"today": 0, "d1": 0, "d3": 0, "d7": 0, "d30": 0}
    for j in jobs:
        d = j.get("days_ago")
        if d is None:
            continue
        if d == 0:
            window_counts["today"] += 1
        if d <= 1:
            window_counts["d1"] += 1
        if d <= 3:
            window_counts["d3"] += 1
        if d <= 7:
            window_counts["d7"] += 1
        if d <= 30:
            window_counts["d30"] += 1

    for j in jobs:  # scoring-only signals — never exposed to the client
        j.pop("_meta", None)
        j.pop("_exp", None)
        j.pop("_fam_counts", None)
    from services.salary_normalizer import apply_salary_floor
    jobs, _salary_dropped = apply_salary_floor(
        jobs, _min_salary, include_unknown=_include_unknown_salary)

    return {
        "ok": True,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "jobs": jobs,
        "total": len(jobs),
        "window_counts": window_counts,
        "query_terms": terms,
        "tenants_total": companies_total,
        "tenants_done": companies_done,
        "tenants_with_results": companies_with_results,
        "industries_available": [s for s in MNC_SECTORS
                                 if any(r["sector"] == s for r in MNC_CATALOG)],
        "ats_available": sorted({_source_kind(r) for r in MNC_CATALOG}),
        "cache_hit": cache_hit,
        "us_only": us_only,
        "min_salary": (float(_min_salary) if _min_salary else None),
        "include_unknown_salary": _include_unknown_salary,
        "salary_filtered_out": _salary_dropped,
        "resume_skill_count": len(skills),
        "diagnostics": diagnostics,
        "errors": errors[:20],
    }


def catalog_summary() -> Dict[str, Any]:
    by_sector: Dict[str, List[Dict[str, Any]]] = {}
    for r in MNC_CATALOG:
        by_sector.setdefault(r["sector"], []).append(r)
    return {
        "total": len(MNC_CATALOG),
        "industries": [
            {"key": k, "count": len(by_sector[k]),
             # `display_name` canonical, `name` legacy alias - see the note
             # in career_pages_service.catalog_summary.
             "companies": [{"display_name": r["display_name"],
                            "name": r["display_name"], "tenant": r["slug"],
                            "ats": _source_kind(r)} for r in
                           sorted(by_sector[k], key=lambda x: x["display_name"].lower())]}
            for k in MNC_SECTORS if k in by_sector
        ],
    }
