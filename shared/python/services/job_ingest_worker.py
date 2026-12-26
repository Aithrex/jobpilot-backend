"""Sharded job-inventory ingestion worker (ADR-003).

What this replaces
------------------
Before this module, a single anonymous guest request drove the whole crawl
inline. `workday_jobs_service.run_workday_jobs_search` crossed the 1013-tenant
`WORKDAY_TENANT_CATALOG` (`workday_tenant_catalog.py:18`) with up to 6 search
terms (`workday_jobs_service.py:1194`), and `career_pages_service` added 1309
companies, for roughly 7,400 outbound requests to about 1,100 third-party hosts
inside one 110-second budget. About 9% of tenants were reached, and WHICH 9%
was nondeterministic, so two identical guests got different job boards.

Here the crawl is a scheduled background sweep over BOUNDED shards, writing to
the canonical `job_postings` inventory via `job_inventory_service`. The request
path reads inventory (`job_inventory_service.find_active_fresh`) and makes zero
outbound calls.

Why shards and not a queue
--------------------------
ADR-003 keeps ingestion on the EXISTING EventBridge rules
(`infra/terraform/schedulers.tf`) instead of adding SQS, because infra cost must
not increase. That costs us the visibility timeout, the DLQ and partial-batch
retries, so the equivalents live in Mongo (`job_source_state`):

* at-most-one worker per shard -> `inv.acquire_lease` (expiry = the visibility
  timeout; a crashed worker's shard is stealable with no reaper)
* ordered progress             -> `inv.advance_watermark` (monotonic, guarded)
* at-least-once safety         -> `inv.upsert_posting` is idempotent on
                                  (source, source_job_id); a duplicate Lambda
                                  delivery is a no-op update, and `first_seen_at`
                                  is `$setOnInsert` so it never moves
* failure isolation            -> `inv.record_failure` + exponential backoff,
                                  plus a `job_ingestion_runs` row. `run_shard`
                                  NEVER raises, so one poisoned shard cannot
                                  take down the tick.
* backpressure                 -> `inv.due_shards` excludes leased shards, so a
                                  tick whose predecessors are still running
                                  enqueues fewer, not more.

Shard sizing
------------
ADR-003's accepted trade-off is "a shard is the retry unit, so shards must stay
small enough that re-running one is cheap". Both registries are partitioned to
about 20 sources per shard (48 Workday shards, 64 career-page shards), which
bounds one shard re-run at roughly 20 listing calls plus a capped number of
detail calls - tens of seconds, not the 110-second cliff. Partitioning is by
stable hash of the source key, NOT by list index, so appending a tenant to the
catalog does not reshuffle every other tenant into a different shard (which
would invalidate every watermark at once).

Cost and safety rules enforced here
-----------------------------------
* Search is NEWEST-FIRST and stops at the guest freshness boundary (7 days,
  ADR-001). We never page past it, so an ingest costs pages-of-fresh-jobs, not
  pages-of-the-whole-board.
* A description is fetched and hashed ONCE. If the listing fields that feed
  `compute_content_hash` are unchanged and we already stored a body, the row
  gets a cheap `touch_seen` and no detail request at all.
* Requirement extraction never runs in this hot path. Changed bodies are queued
  by `content_hash`, deduped against `inv.find_parsed_requirements` first, so an
  unchanged JD is never re-parsed and a JD shared by two boards is parsed once.
* Sources are tagged `cost_class` on write. Both registries here are direct ATS
  (`free`); nothing paid is ever ingested by this worker, so ADR-004's guest
  exclusion is structural rather than configured.
* Outbound URLs are built from the SERVER-SIDE registries only. No payload field
  is ever used as a URL. Every request additionally passes a per-source host
  allowlist and the `jd_fetcher` SSRF guard.

Vendors arrive through `ats_providers`, not through this file (ADR-004)
----------------------------------------------------------------------
The four tables a vendor used to have to be hand-added to (`_TERMLESS_ATS`,
`_ATS_WITH_DETAIL`, `_HOST_ALLOW`, `_PROBE_HOST_ALLOW`) are now DERIVED from
`services.ats_providers.registry`, and listing routes through
`provider.list_jobs` when a provider is registered for a member's vendor. The
comment on `_TERMLESS_ATS` used to warn that forgetting one table ships a source
returning nothing; that failure is now structural rather than documented, which
is the whole point of the registry.

Two things about that routing are load-bearing:

* the allowlist NEVER depends on a successful provider import. It falls back to
  the literal, known-good lists below, because this is the SSRF boundary and it
  must fail toward "the old list", never toward "empty" or "allow all";
* `JOB_INGEST_USE_PROVIDERS` turns the new path off without a deploy, and
  `_list_workday` / `_list_career` stay as the fallback, because Workday and the
  seven board vendors are live and working today.

Pacing is keyed on the VENDOR, not the hostname
-----------------------------------------------
`HostPolicy` used to space requests per hostname, which is right for Greenhouse
(every tenant shares one API host) and wrong for iCIMS: every tenant is its own
hostname (`careers-<slug>.icims.com`) but the anti-bot wall counts per SOURCE
IP across all of them. Measured (ADR-004 §3.2): six concurrent requests spread
over sixty distinct iCIMS hostnames returned 405 "Human Verification" on all
sixty. The key therefore comes from `ats_registry.pacing_key_for(vendor, host)`
whenever a vendor is known, and falls back to the hostname otherwise.

Concurrency shape (deliberately not the old shape)
--------------------------------------------------
`guest_service.py:1159-1194` calls `shutdown(wait=False, cancel_futures=True)`,
but the callables it is cancelling sit inside their own `with
ThreadPoolExecutor(...)` blocks, and `__exit__` is `shutdown(wait=True)`. So
about 80 threads keep running past the deadline and can thaw into the next
invocation on a warm container. `run_bounded` below therefore: never uses a
`with` block on an executor, gives every task a cooperative stop check as its
first statement, clamps each request timeout to the remaining budget, and
cancels plus `shutdown(wait=False)` in a `finally`.
"""
from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import random
import threading
import time
import uuid
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor
from concurrent.futures import wait as futures_wait
from datetime import datetime, timedelta, timezone
from typing import (Any, Callable, Dict, Iterable, List, Optional, Sequence,
                    Set, Tuple)
from urllib.parse import urlparse

from services import job_inventory_service as inv
from services import web_bot_auth

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Tunables
# ---------------------------------------------------------------------------

def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "") or default)
    except (TypeError, ValueError):
        return default


def _env_flag(name: str, default: bool = False) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


SOURCE_WORKDAY = "workday"
SOURCE_CAREER = "career-pages"
# Oracle ORC and iCIMS get their OWN sources rather than joining career-pages
# because a source is the unit of shard sizing and durable backoff, and both
# cost radically more per member than a board API does: an ORC pod can hold
# 7,381 requisitions (37 pages at a 15s timeout) and an iCIMS tenant is capped
# at one connection with 2.5s spacing. Sharing career-pages' 64 shards would let
# one Oracle pod eat a shard that also owed twenty Greenhouse boards.
#
# Taleo deliberately does NOT get one, and shares career-pages via
# `source_of_vendor`. It is a shrinking surface (ADR-004 §3.3: five of six
# probed zones are NXDOMAIN) and every endpoint needs a portal id we cannot
# derive, so a dedicated shard set would be almost entirely empty shards that
# `dispatch_due_shards` still pays a state upsert for on every tick.
SOURCE_ORACLE = "oracle"
SOURCE_ICIMS = "icims"
SOURCES = (SOURCE_WORKDAY, SOURCE_CAREER, SOURCE_ORACLE, SOURCE_ICIMS)

# ~21 tenants / ~20 companies per shard. See the module docstring: the shard is
# the retry unit under ADR-003, so it is sized for a cheap re-run, not for
# throughput. The two new counts are sized from COST PER MEMBER rather than
# from today's member count (which is a handful of seeds until discovery fills
# `company_ats_endpoints`): at ADR-004's G1/G2 targets these keep a shard at
# roughly one ORC pod and ~5 iCIMS tenants, which is what fits in 90 seconds.
SHARD_COUNTS: Dict[str, int] = {
    SOURCE_WORKDAY: _env_int("JOB_INGEST_WORKDAY_SHARDS", 48),
    SOURCE_CAREER: _env_int("JOB_INGEST_CAREER_SHARDS", 64),
    SOURCE_ORACLE: _env_int("JOB_INGEST_ORACLE_SHARDS", 48),
    SOURCE_ICIMS: _env_int("JOB_INGEST_ICIMS_SHARDS", 96),
}

# ADR-001: the guest boundary. Listing stops here; nothing older is paged for.
FRESHNESS_BOUNDARY_DAYS = _env_int("JOB_INGEST_MAX_AGE_DAYS", 7)
#: A daily deep run (`inv.deep_listing_due`) lists ~4x the pages of a normal
#: one on paged sources; it gets this multiple of the shard budget.
DEEP_BUDGET_MULTIPLIER = _env_float("JOB_INGEST_DEEP_BUDGET_MULTIPLIER", 2.0)

# Wall-clock budget for ONE shard run. Well inside the Lambda ceiling, and the
# lease TTL (900s) is deliberately longer so a lease cannot lapse mid-run.
SHARD_BUDGET_SECONDS = _env_float("JOB_INGEST_SHARD_BUDGET", 90.0)
LISTING_WORKERS = _env_int("JOB_INGEST_LISTING_WORKERS", 6)
DETAIL_WORKERS = _env_int("JOB_INGEST_DETAIL_WORKERS", 6)
MAX_DETAIL_FETCHES = _env_int("JOB_INGEST_MAX_DETAILS", 120)
MAX_LISTING_PAGES = _env_int("JOB_INGEST_MAX_PAGES", 5)
# Workday gets its OWN, much deeper page budget, and the same names the
# provider reads so the two listing paths cannot be tuned apart. `limit` is
# capped at 20 by CXS, so depth is the only dial; 5 pages could not physically
# reach the fresh block a large tenant keeps past offset 100.
WORKDAY_MAX_LISTING_PAGES = _env_int("WORKDAY_MAX_LISTING_PAGES", 30)
WORKDAY_STALE_PAGE_TOLERANCE = _env_int("WORKDAY_STALE_PAGE_TOLERANCE", 8)
LISTING_PAGE_SIZE = 20
REQUEST_TIMEOUT = _env_float("JOB_INGEST_REQUEST_TIMEOUT", 8.0)
DETAIL_TIMEOUT = _env_float("JOB_INGEST_DETAIL_TIMEOUT", 6.0)

# Route listing through `ats_providers` when a provider is registered for the
# member's vendor. ON by default; the flag exists so the live Workday and
# career-pages crawl can be reverted to `_list_workday` / `_list_career` from
# the console without a deploy.
USE_PROVIDERS = _env_flag("JOB_INGEST_USE_PROVIDERS", True)

# Wall-clock ceiling on ONE member's listing when it goes through a provider.
# Without it a single slow vendor consumes the shard: iCIMS paces at 2.5s with
# max_concurrency=1 and pages up to 25 times, which is 65 seconds of a 90-second
# budget for one tenant, and every other member of the shard would get nothing.
# A member cut short is a resumable partial, which ADR-003 already permits.
MEMBER_BUDGET_SECONDS = _env_float("JOB_INGEST_MEMBER_BUDGET", 30.0)

# Per-vendor overrides. Workday alone needs a longer one: its board is paged 20
# rows at a time and a large tenant's fresh block runs past offset 400, so
# reading it out costs ~15-25s (measured: Cisco 16.5s for 336 rows, NVIDIA 24s
# for 433). The global 30s stays where it is because it was tuned for iCIMS,
# which paces at 2.5s with `max_concurrency=1` - raising ITS ceiling would let
# one iCIMS tenant eat most of a 90-second shard.
MEMBER_BUDGET_OVERRIDES: Dict[str, float] = {
    "workday": _env_float("JOB_INGEST_WORKDAY_MEMBER_BUDGET", 45.0),
    # One sitemap read plus new job pages at one a second. Kept well under the
    # 90 s shard budget so the shard's detail phase for other members still
    # runs; the reader stops at this deadline and resumes next run.
    "job_sitemap": _env_float("JOB_INGEST_JOB_SITEMAP_MEMBER_BUDGET", 50.0),
    "amazon": _env_float("JOB_INGEST_AMAZON_MEMBER_BUDGET", 45.0),
    # Google: 20 rows in 1.3 MB of HTML per page, paced a second apart. A week
    # of US postings is ~30 pages; inside 30s the first live crawl reached
    # three (56 postings) and would never have read past them.
    "google_careers": _env_float("JOB_INGEST_GOOGLE_MEMBER_BUDGET", 120.0),
    # The unified-search boards answer ten rows a page (HCL: 31 requests for
    # one week of US postings).
    "successfactors": _env_float("JOB_INGEST_SUCCESSFACTORS_MEMBER_BUDGET", 60.0),
}


def member_budget_seconds(vendor: str) -> float:
    return float(MEMBER_BUDGET_OVERRIDES.get((vendor or "").strip().lower(),
                                             MEMBER_BUDGET_SECONDS))

# Members are crawled in registry order, so a shard that runs out of budget
# always runs out on the SAME tail members - they would never be listed at all.
# That was survivable when a member cost one or two pages; with Workday paging
# to 30 it is not. Rotating the start point by a coarse clock tick makes the
# starved window move every run, so every member is reached regularly even when
# no single run can reach them all. Deterministic within a run: `now` is the
# one clock reading the whole run already shares.
MEMBER_ROTATION_SECONDS = _env_float("JOB_INGEST_MEMBER_ROTATION", 900.0)

# Inline detail fetches one member may spend (from the shard-wide `max_details`
# budget). Only ever spent on rows the LISTING left undated - see
# `_list_via_provider`.
MAX_INLINE_DETAILS_PER_MEMBER = _env_int("JOB_INGEST_INLINE_DETAILS", 20)

# Ceiling on `company_ats_endpoints` rows read per vendor when building a
# registry. The collection is designed to grow without bound; a shard must not.
MONGO_ENDPOINTS_PER_VENDOR = _env_int("JOB_INGEST_MONGO_ENDPOINTS", 20000)

# Per-host politeness. Career pages concentrate on a handful of ATS hosts
# (686 of 1309 companies are Greenhouse), so one shard can hit
# boards-api.greenhouse.io ~20 times; the limiter spaces those out.
HOST_MIN_INTERVAL = _env_float("JOB_INGEST_HOST_INTERVAL", 0.15)
HOST_JITTER = _env_float("JOB_INGEST_HOST_JITTER", 0.10)
HOST_FAILURE_THRESHOLD = _env_int("JOB_INGEST_HOST_FAILURES", 4)
RETRY_ATTEMPTS = _env_int("JOB_INGEST_RETRY_ATTEMPTS", 2)
RETRY_BASE_SECONDS = _env_float("JOB_INGEST_RETRY_BASE", 0.4)

# One process-wide brake for Workday (`VendorGate`, below). Workday puts every
# tenant on its own hostname (`<tenant>.wd5.myworkdayjobs.com`), so the
# per-host spacing above never slows the vendor as a whole: 16 shards x 6
# workers reached tens of requests a second from one IP. From 2026-11-14 the
# boards sit behind Cloudflare bot management, which answers that volume with
# 429 "Security Check" (`cf-mitigated: challenge`) - 94.6% of the new Workday
# postings of 2026-11-17 got no description and ~16,000 open postings were
# closed as unseen in two days. The gate spaces Workday requests across the
# whole process, stops for a cooldown when challenged, and only speeds back up
# after a run of clean answers.
WORKDAY_INTERVAL = _env_float("JOB_INGEST_WORKDAY_INTERVAL", 1.0)
WORKDAY_MIN_INTERVAL = _env_float("JOB_INGEST_WORKDAY_MIN_INTERVAL", 0.4)
WORKDAY_MAX_INTERVAL = _env_float("JOB_INGEST_WORKDAY_MAX_INTERVAL", 8.0)
WORKDAY_COOLDOWN_SECONDS = _env_float("JOB_INGEST_WORKDAY_COOLDOWN", 120.0)
WORKDAY_MAX_COOLDOWN_SECONDS = _env_float("JOB_INGEST_WORKDAY_MAX_COOLDOWN", 1800.0)
WORKDAY_RECOVER_AFTER = _env_int("JOB_INGEST_WORKDAY_RECOVER_AFTER", 100)

# How many shards one scheduled tick enqueues. This is the concurrency bound on
# self-invoked ingest Lambdas; there is no queue to throttle us.
MAX_SHARDS_PER_TICK = _env_int("JOB_INGEST_SHARDS_PER_TICK", 16)

# How long `run_bounded` waits for already-running tasks at teardown. Bounded
# by construction: a task clamps every request to the remaining budget, so it
# returns within roughly one request timeout of being cancelled.
TEARDOWN_DRAIN_SECONDS = _env_float("JOB_INGEST_TEARDOWN_DRAIN", 10.0)

# Requirement extraction spends Bedrock tokens, so it is OFF unless explicitly
# enabled. It is never called from a listing/detail path either way.
REQUIREMENTS_ENABLED = _env_flag("JOB_INGEST_REQUIREMENTS_ENABLED", False)
REQUIREMENTS_BATCH = _env_int("JOB_INGEST_REQUIREMENTS_BATCH", 25)

SYSTEM_ACTOR = "system@internal"


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _default_owner() -> str:
    """Lease owner id. The Lambda log stream is unique per container, so two
    warm containers racing the same shard get different owners and exactly one
    wins `acquire_lease`."""
    stream = os.environ.get("AWS_LAMBDA_LOG_STREAM_NAME")
    if not stream:
        # Off Lambda (the EC2/systemd runner, or a local run) every worker
        # would otherwise be called "local", which is unique enough for
        # `acquire_lease` but useless when reading `job_source_state` to see
        # WHICH box is holding a shard.
        import socket
        try:
            stream = f"{socket.gethostname()}:{os.getpid()}"
        except Exception:  # pragma: no cover - defensive
            stream = f"host:{os.getpid()}"
    return f"{stream[:60]}:{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# Registries -> members -> shards
# ---------------------------------------------------------------------------
# A "member" is one crawlable source unit (a Workday tenant, or a career-page
# company). `member_key` is server-derived, stable, and colon-free, because it
# is the PREFIX of every `source_job_id` we write:
#
#     source_job_id = "<member_key>:<raw_id>"
#
# That prefix is what lets a shard run decide which inventory rows it is
# responsible for closing without inventing a second shard->posting index.

_REGISTRY_LOCK = threading.Lock()
_REGISTRY_CACHE: Dict[str, List[Dict[str, Any]]] = {}
_REGISTRY_CACHED_AT: Dict[str, float] = {}

# How long a loaded registry may be reused before it is re-read from Mongo.
#
# On Lambda this was free: the container died within minutes, so "cached at
# module scope" WAS a per-invocation cache. In a long-lived process (the
# EC2/systemd runner) it is permanent, and permanent is wrong here — the
# `discover_companies` tick writes new `company_ats_endpoints` rows every 15
# minutes, and `_mongo_members` is how they become crawlable. Without a TTL a
# newly discovered board would never be crawled until someone restarted the
# process, which would silently cap the discovery->ingest pipeline the whole
# registry expansion exists to widen.
REGISTRY_TTL_SECONDS = _env_float("JOB_INGEST_REGISTRY_TTL", 600.0)

# The literals these tables USED to be, kept as the fallback the derived values
# below degrade to. Not dead code: they are the last known-good crawl, and the
# rule for every table derived from the provider registry is that a failed
# import must leave the existing sources working rather than emptying a table.
_LEGACY_TERMLESS_ATS: Tuple[str, ...] = (
    "greenhouse", "lever", "ashby", "smartrecruiters", "workable", "recruitee",
    "neogov")
_LEGACY_ATS_WITH_DETAIL: Tuple[str, ...] = ("greenhouse", "smartrecruiters",
                                            "workable")


def _ats_registry() -> Any:
    """The provider registry, or None when it cannot be imported.

    Every caller must handle None. One broken vendor module must not take job
    ingestion down, and the SSRF allowlist in particular must never widen or
    empty because an import failed.
    """
    try:
        from services.ats_providers import registry as ats_registry

        return ats_registry
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("ingest: ats_providers unavailable (%s: %s)",
                       type(exc).__name__, exc)
        return None


def _derived_tuple(attr: str, fallback: Tuple[str, ...]) -> Tuple[str, ...]:
    registry = _ats_registry()
    if registry is None:
        return fallback
    try:
        values = tuple(getattr(registry, attr)())
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("ingest: %s() failed (%s)", attr, type(exc).__name__)
        return fallback
    # An empty answer means the registry loaded no providers at all, which is a
    # broken import rather than a real "no vendors" state.
    return values or fallback


# Vendors whose LIST endpoint returns the whole board newest-first with no
# search term. Only these may join the background sweep, because ADR-003's
# early-stop rule needs that ordering. Derived from `provider.termless`: a
# vendor used to have to be added here BY HAND, and the rows, the fetcher and
# the tests could all be perfect while the crawler never visited it.
_TERMLESS_ATS: Tuple[str, ...] = _derived_tuple("termless_vendors",
                                                _LEGACY_TERMLESS_ATS)

# Which vendors expose a per-posting detail endpoint. The rest ship the body in
# the listing payload, so they need no second request at all.
_ATS_WITH_DETAIL: Tuple[str, ...] = _derived_tuple("detail_vendors",
                                                   _LEGACY_ATS_WITH_DETAIL)

# Which SOURCE (i.e. which shard set and which durable backoff row) a vendor is
# swept under. The default is career-pages ON PURPOSE: a vendor registered
# tomorrow with no entry here is swept immediately under the shared source
# rather than silently never crawled, which is the exact trap the old
# hand-maintained `_TERMLESS_ATS` comment documented.
_VENDOR_SOURCE: Dict[str, str] = {
    "workday": SOURCE_WORKDAY,
    "oracle_orc": SOURCE_ORACLE,
    "icims": SOURCE_ICIMS,
}


def source_of_vendor(vendor: Any) -> str:
    return _VENDOR_SOURCE.get(_slug(vendor, 60), SOURCE_CAREER)


def _slug(value: Any, limit: int = 120) -> str:
    raw = str(value or "").strip().lower()
    out = []
    for ch in raw:
        out.append(ch if (ch.isalnum() or ch in "-_") else "-")
    return "-".join(part for part in "".join(out).split("-") if part)[:limit]


def _load_mnc_rows() -> List[Dict[str, Any]]:
    """`MNC_CATALOG`, or [] if it cannot be imported.

    The MNCs tab has its own live-verified catalog of ~70 of the largest
    employers, and the crawler never read a single row of it. Cisco, Qualcomm,
    Toyota, Broadcom, PayPal, Visa, Mastercard, Target, Nike, Boeing, Comcast
    and the rest were reachable the whole time, through fetchers this worker
    already owns - but reachable ONLY inside a user's request on that one tab.
    The background crawl, and therefore `job_postings`, and therefore every
    feed, digest and auto-apply sweep, had no idea they existed.

    Rows whose `engine` is `aggregator` are deliberately NOT loaded. Those are
    metered JSearch look-ups (Google, Meta, Apple, IBM, Tesla, AMD, Salesforce,
    ...) and ADR-004 keeps `cost_class: paid` rows off the crawl and off the
    anonymous path. Loading them here would be a billing decision disguised as
    a catalog edit; those employers need a direct provider, not a wider net.
    Same for `uber`, which has no provider.
    """
    try:
        from services.mnc_catalog import MNC_CATALOG
        return list(MNC_CATALOG)
    except Exception as exc:  # pragma: no cover - catalog optional
        logger.warning("ingest: MNC_CATALOG unavailable (%s)", type(exc).__name__)
        return []


#: `mnc_catalog.MNC_SECTORS` -> the `industry` vocabulary the other two
#: catalogs and the feed's industry filter already speak.
_MNC_SECTOR_INDUSTRY: Dict[str, str] = {
    "big_tech": "tech",
    "semiconductors": "semiconductors",
    "enterprise_software": "tech",
    "fintech": "fintech",
    "finance_banking": "banking",
    "healthcare_pharma": "pharma",
    "consulting": "consulting",
    "retail_consumer": "ecommerce_retail",
    "automotive_aerospace": "automotive",
    "media_entertainment": "media",
}


def _mnc_industry(row: Dict[str, Any]) -> str:
    return _MNC_SECTOR_INDUSTRY.get(str(row.get("sector") or ""), "other")


def _load_workday_members() -> List[Dict[str, Any]]:
    from services.workday_tenant_catalog import WORKDAY_TENANT_CATALOG

    seen: Dict[str, Dict[str, Any]] = {}
    for row in WORKDAY_TENANT_CATALOG:
        tenant = _slug(row.get("tenant"))
        if not tenant:
            continue
        # The catalog is generated; a duplicate tenant row would otherwise make
        # "covers the registry exactly once" false.
        seen.setdefault(tenant, {
            "member_key": tenant,
            "source": SOURCE_WORKDAY,
            "vendor": "workday",
            "tenant": tenant,
            "wd_host": _slug(row.get("wd_host")) or "wd1",
            "site": str(row.get("site") or "External"),
            "display_name": str(row.get("display_name") or tenant),
            "industry": str(row.get("industry") or "other"),
        })

    # The MNC tab's Workday rows. `setdefault` means the generated catalog wins
    # on any tenant both name, so this can only ADD employers.
    for row in _load_mnc_rows():
        if str(row.get("engine") or "") != "workday":
            continue
        tenant = _slug(row.get("tenant"))
        if not tenant:
            continue
        seen.setdefault(tenant, {
            "member_key": tenant,
            "source": SOURCE_WORKDAY,
            "vendor": "workday",
            "tenant": tenant,
            "wd_host": _slug(row.get("wd_host")) or "wd1",
            "site": str(row.get("site") or "External"),
            "display_name": str(row.get("display_name") or tenant),
            "industry": _mnc_industry(row),
        })
    return list(seen.values())


#: Vendors a catalog named that the provider registry does not know. Collected
#: rather than silently skipped, and logged ONCE per process.
#:
#: This set is the bug that hid Amazon. `ENTERPRISE_CATALOG` has carried an
#: Amazon row since it was written, but no provider was registered for the
#: vendor key `amazon`, so the `ats not in _TERMLESS_ATS` guard below dropped it
#: on every crawl without a word - and a live `job_postings` query for Amazon
#: returned zero while the catalog claimed to cover it. A skip that produces no
#: signal is indistinguishable from a vendor that has no openings.
_UNKNOWN_VENDORS_LOGGED: set = set()


def _skip_unknown_vendor(ats: str, display_name: str, catalog: str) -> None:
    key = f"{catalog}:{ats}"
    if key in _UNKNOWN_VENDORS_LOGGED:
        return
    _UNKNOWN_VENDORS_LOGGED.add(key)
    logger.warning(
        "ingest: %s names ATS vendor %r (first seen on %r) which has no "
        "registered provider - every row for that vendor is being skipped. "
        "Add a provider under services/ats_providers/ or remove the rows.",
        catalog, ats, display_name)


#: A board token as the VENDOR spells it, for the URL. `_slug` turns "." into
#: "-", which is right for a member KEY and wrong for a URL: the catalog's
#: `mistral.ai`, `fathom.video`, `kraken.com`, `rivianvw.tech`, `arch.co` and
#: `magic.dev` Ashby boards were requested as `mistral-ai` & co. and 404'd on
#: every crawl (measured 2026-10-21: jobs.ashbyhq.com/mistral.ai holds 222
#: postings, /mistral-ai none). The member key is unchanged, so no posting id
#: moves; only the address the provider is handed is now the real one.
_BOARD_TOKEN_RE = re.compile(r"[^a-z0-9._-]+")


def _board_token(value: Any, limit: int = 120) -> str:
    raw = str(value or "").strip().lower()
    return _BOARD_TOKEN_RE.sub("-", raw).strip("-.")[:limit]


def _load_career_members() -> List[Dict[str, Any]]:
    from services.career_pages_catalog import CAREER_PAGES_CATALOG

    seen: Dict[str, Dict[str, Any]] = {}
    for row in CAREER_PAGES_CATALOG:
        ats = _slug(row.get("ats"))
        slug = _slug(row.get("slug"))
        # The source check is not redundant with the termless check: `_TERMLESS_ATS`
        # now covers all eleven vendors, so without it a Workday or Oracle row
        # appearing in this catalog would be crawled as a career page and land in
        # `_list_career`, which has no branch for it.
        if not ats or not slug:
            continue
        if ats not in _TERMLESS_ATS:
            _skip_unknown_vendor(ats, str(row.get("display_name") or slug),
                                 "CAREER_PAGES_CATALOG")
            continue
        if source_of_vendor(ats) != SOURCE_CAREER:
            continue
        key = f"{ats}-{slug}"
        seen.setdefault(key, {
            "member_key": key,
            "source": SOURCE_CAREER,
            "vendor": ats,
            "ats": ats,
            "slug": _board_token(row.get("slug")) or slug,
            "display_name": str(row.get("display_name") or slug),
            "industry": str(row.get("industry") or "other"),
        })

    # ENTERPRISE_CATALOG (Phenom / Eightfold / …) is a separate literal from
    # CAREER_PAGES_CATALOG. Without this loop those MNCs are interactive-only
    # even when a termless provider is registered for them.
    try:
        from services.career_pages_service import ENTERPRISE_CATALOG
    except Exception:
        ENTERPRISE_CATALOG = []
    for row in ENTERPRISE_CATALOG:
        ats = _slug(row.get("ats"))
        if ats == "orc":
            ats = "oracle_orc"
        slug = _slug(row.get("slug"))
        if not ats or not slug:
            continue
        if ats not in _TERMLESS_ATS:
            _skip_unknown_vendor(ats, str(row.get("display_name") or slug),
                                 "ENTERPRISE_CATALOG")
            continue
        if source_of_vendor(ats) != SOURCE_CAREER:
            continue
        member = _endpoint_member(
            ats, tenant=slug, site="",
            host=str(row.get("host") or "").strip().lower(),
            display_name=str(row.get("display_name") or slug),
            industry=str(row.get("industry") or "other"),
            extra=dict(row.get("extra") or {}))
        seen.setdefault(member["member_key"], member)

    # MNC_CATALOG's non-Workday rows. Qualcomm (Eightfold, 710 live US
    # openings) and Toyota (Phenom) exist ONLY here - they are in neither of
    # the other two catalogs - so without this loop the crawler cannot reach
    # them at all, no matter which flag is set.
    for row in _load_mnc_rows():
        engine = str(row.get("engine") or "")
        slug = _slug(row.get("slug"))
        name = str(row.get("display_name") or slug)
        if not slug or engine == "workday":
            continue                      # workday handled by its own loader
        if engine in ("aggregator", "uber"):
            continue                      # metered / no provider; see _load_mnc_rows
        if engine == "career_pages":
            ats = _slug(row.get("ats"))
        elif engine == "orc":
            ats = "oracle_orc"
        else:                             # "enterprise": phenom / eightfold / amazon
            ats = _slug(row.get("fetcher"))
        if not ats:
            continue
        if ats not in _TERMLESS_ATS:
            _skip_unknown_vendor(ats, name, "MNC_CATALOG")
            continue
        if source_of_vendor(ats) != SOURCE_CAREER:
            continue
        if engine == "career_pages":
            from services.mnc_catalog import board_slug
            board = board_slug(row)
            slug = _slug(board)
            seen.setdefault(f"{ats}-{slug}", {
                "member_key": f"{ats}-{slug}",
                "source": SOURCE_CAREER,
                "vendor": ats,
                "ats": ats,
                "slug": _board_token(board) or slug,
                "display_name": name,
                "industry": _mnc_industry(row),
            })
            continue
        member = _endpoint_member(
            ats, tenant=slug, site="",
            host=str(row.get("host") or "").strip().lower(),
            display_name=name,
            industry=_mnc_industry(row),
            extra=dict(row.get("extra") or {}))
        seen.setdefault(member["member_key"], member)
    return list(seen.values())


# Bootstrap endpoints for the two new sources.
#
# There is no Python catalog for Oracle or iCIMS and there is not meant to be
# one: under ADR-004 the registry is `company_ats_endpoints` in Mongo, filled by
# discovery. These are the ONLY endpoints with a recorded live verification
# (ADR-004 §3.1 for the two ORC pods and their reported `TotalJobsCount`;
# `scripts/probe_new_ats.py` for the iCIMS portal it pulled 50 postings from),
# and they exist so each new source is crawlable, and observably so, before
# discovery has run. `member_key` is minted exactly as `Endpoint.member_key`
# does, so a seed and its later Mongo row are the same member rather than two.
#
# Deliberately NOT seeded: Taleo. Every zone needs an opaque portal id that is
# not derivable and that we do not have for `tetratech`, and the provider
# reports that as a configuration gap rather than pretending the employer has no
# openings. A seed here would be a member that can only ever return zero.
_SEED_ENDPOINTS: Tuple[Dict[str, Any], ...] = (
    # Snap publishes a complete list on /jobs. Its sitemap links redirect to /404.
    {"vendor": "job_sitemap", "tenant": "snapchat", "host": "careers.snap.com",
     "display_name": "Snap Inc.", "industry": "tech", "extra": {"requisition_ids": True}},
    # Employer-owned boards with custom paths or identifiers. See
    # docs/coverage/workday-employer-recovery-2026-12.md for sample evidence.
    {"vendor": "job_sitemap", "tenant": "huntington", "host": "huntington-careers.com",
     "display_name": "Huntington National Bank", "industry": "banking",
     "extra": {"requisition_ids": True, "job_path": r"^/search/jobdetails/[^/]+/[^/]+/?$",
               "sitemaps": ["https://huntington-careers.com/jobs-site.xml"]}},
    {"vendor": "job_sitemap", "tenant": "asml", "host": "www.asml.com",
     "display_name": "ASML", "industry": "tech",
     "extra": {"requisition_ids": True, "job_path": r"^/en/careers/find-your-job/[^/]+-j\d+/?$",
               "sitemaps": ["https://www.asml.com/en/job_posting-sitemap.xml"]}},
    {"vendor": "job_sitemap", "tenant": "parsons", "host": "jobs.parsons.com",
     "display_name": "Parsons", "industry": "consulting",
     "extra": {"requisition_ids": True, "job_path": r"^/jobs/[^/]+-r-\d+(?:-|$)"}},
    {"vendor": "job_sitemap", "tenant": "erickson", "host": "www.ericksonseniorlivingcareers.com",
     "display_name": "Erickson Senior Living", "industry": "healthtech",
     "extra": {"requisition_ids": True, "job_path": r"^/job/\d+/[^/]+/?$",
               "sitemaps": ["https://www.ericksonseniorlivingcareers.com/sitemap.xml"]}},
    {"vendor": "job_sitemap", "tenant": "ineos", "host": "careers.ineos.com",
     "display_name": "INEOS", "industry": "energy",
     "extra": {"requisition_ids": True, "job_path": r"^/jobs/\d+/details$"}},
    # Jobs linked on a single page. These reads are always partial.
    {"vendor": "job_sitemap", "tenant": "regeneron", "host": "careers.regeneron.com",
     "display_name": "Regeneron", "industry": "pharma",
     "extra": {"requisition_ids": True, "featured_board": "regeneron.wd1.myworkdayjobs.com/en-US/Careers"}},
    {"vendor": "job_sitemap", "tenant": "vanguard", "host": "www.vanguardjobs.com",
     "display_name": "Vanguard", "industry": "banking",
     "extra": {"requisition_ids": True, "featured_board": "vanguard.wd5.myworkdayjobs.com/vanguard_external"}},
    {"vendor": "job_sitemap", "tenant": "remitly", "host": "careers.remitly.com",
     "display_name": "Remitly", "industry": "fintech",
     "extra": {"requisition_ids": True, "featured_board": "remitly.wd5.myworkdayjobs.com/Remitly_Careers"}},
    {"vendor": "job_sitemap", "tenant": "ccf", "host": "jobs.clevelandclinic.org",
     "display_name": "Cleveland Clinic", "industry": "healthtech",
     "extra": {"requisition_ids": True, "featured_board": "ccf.wd1.myworkdayjobs.com/ClevelandClinicCareers"}},
    {"vendor": "job_sitemap", "tenant": "aksteel", "host": "careers.clevelandcliffs.com",
     "display_name": "Cleveland-Cliffs", "industry": "manufacturing_automotive",
     "extra": {"requisition_ids": True, "featured_board": "aksteel.wd1.myworkdayjobs.com/careers"}},
    {"vendor": "job_sitemap", "tenant": "dxctechnology", "host": "careers.dxc.com",
     "display_name": "DXC Technology", "industry": "tech",
     "extra": {"requisition_ids": True, "featured_board": "dxctechnology.wd1.myworkdayjobs.com/DXCJobs"}},
    # BEGIN board research 2026-11
    {'vendor': 'oracle_orc',
     'tenant': 'fa-ewmy-saasfaprod1',
     'site': 'CX_1',
     'host': 'fa-ewmy-saasfaprod1.fa.ocs.oraclecloud.com',
     'extra': {},
     'display_name': 'Verisk',
     'industry': 'tech'},
    {'vendor': 'successfactors',
     'tenant': 'jobs.supermicro.com',
     'host': 'jobs.supermicro.com',
     'extra': {},
     'display_name': 'Supermicro',
     'industry': 'tech'},
    {'vendor': 'successfactors',
     'tenant': 'kiewitcareers.kiewit.com',
     'host': 'kiewitcareers.kiewit.com',
     'extra': {},
     'display_name': 'Kiewit',
     'industry': 'engineering'},
    {'vendor': 'successfactors',
     'tenant': 'ro.careers.tsmc.com',
     'host': 'ro.careers.tsmc.com',
     'extra': {},
     'display_name': 'TSMC',
     'industry': 'tech'},
    {'vendor': 'successfactors',
     'tenant': 'jobs.teradyne.com',
     'host': 'jobs.teradyne.com',
     'extra': {},
     'display_name': 'Teradyne',
     'industry': 'tech'},
    {'vendor': 'successfactors',
     'tenant': 'careers.nrgenergy.com',
     'host': 'careers.nrgenergy.com',
     'extra': {'search_path': '/nrg/search/'},
     'display_name': 'NRG Energy',
     'industry': 'energy'},
    {'vendor': 'phenom',
     'tenant': 'bcg',
     'host': 'careers.bcg.com',
     'display_name': 'Boston Consulting Group',
     'industry': 'consulting'},
    # --- Workday employers' own career sites (2026-11-17) -------------------
    # Cloudflare now challenges Workday from the box, so these employers' jobs
    # stopped arriving. Each site below is linked from the employer's OWN
    # homepage (the ownership chain) and serves the same requisitions as its
    # Workday board. `tenant` is deliberately the employer's WORKDAY tenant and
    # `requisition_ids` makes the posting id the Workday requisition number, so
    # the feed's (tenant, requisition) key shows one card per job when both
    # sources answer. (ENTERPRISE_CATALOG still leaves such fronts out of the
    # interactive path; this is the background crawl.)
    {'vendor': 'phenom', 'tenant': 'tjx', 'host': 'jobs.tjx.com',
     'extra': {'requisition_ids': True},
     'display_name': 'TJX Companies', 'industry': 'ecommerce_retail'},
    {'vendor': 'phenom', 'tenant': 'globalhr', 'host': 'careers.rtx.com',
     'extra': {'requisition_ids': True},
     'display_name': 'RTX', 'industry': 'manufacturing_automotive'},
    {'vendor': 'phenom', 'tenant': 'cvshealth', 'host': 'jobs.cvshealth.com',
     'extra': {'requisition_ids': True},
     'display_name': 'CVS Health', 'industry': 'ecommerce_retail'},
    {'vendor': 'phenom', 'tenant': 'davita', 'host': 'careers.davita.com',
     'extra': {'requisition_ids': True},
     'display_name': 'DaVita', 'industry': 'healthtech'},
    {'vendor': 'phenom', 'tenant': 'thermofisher', 'host': 'jobs.thermofisher.com',
     'extra': {'requisition_ids': True},
     'display_name': 'Thermo Fisher Scientific', 'industry': 'pharma'},
    # Second batch (2026-11-18). Ownership: careers.dollartree.com is under
    # dollartree.com; abbott.com/careers.html links www.jobs.abbott;
    # trinity-health.org/join-our-team links jobs.trinity-health.org. Each
    # listing's reqId is the Workday requisition number (checked live).
    {'vendor': 'phenom', 'tenant': 'dollartree', 'host': 'careers.dollartree.com',
     'extra': {'requisition_ids': True},
     'display_name': 'Dollar Tree', 'industry': 'ecommerce_retail'},
    {'vendor': 'phenom', 'tenant': 'trinityhealth', 'host': 'jobs.trinity-health.org',
     'extra': {'requisition_ids': True},
     'display_name': 'Trinity Health', 'industry': 'healthtech'},
    {'vendor': 'phenom', 'tenant': 'abbott', 'host': 'www.jobs.abbott',
     'extra': {'requisition_ids': True},
     'display_name': 'Abbott', 'industry': 'pharma'},
    {'vendor': 'eightfold', 'tenant': 'ngc', 'host': 'jobs.northropgrumman.com',
     'extra': {'domain': 'ngc.com', 'variant': 'pcsx', 'requisition_ids': True},
     'display_name': 'Northrop Grumman', 'industry': 'manufacturing_automotive'},
    {'vendor': 'careers_page',
     'tenant': 'pydantic.dev',
     'host': 'pydantic.dev',
     'extra': {'listing_url': 'https://pydantic.dev/about#join-the-team'},
     'display_name': 'Pydantic',
     'industry': 'tech'},
    {'vendor': 'careers_page',
     'tenant': 'careers.procore.com',
     'host': 'careers.procore.com',
     'extra': {'listing_url': 'https://careers.procore.com/jobs/search'},
     'display_name': 'Procore',
     'industry': 'tech'},
    {'vendor': 'careers_page',
     'tenant': 'careers.etsy.com',
     'host': 'careers.etsy.com',
     'extra': {'listing_url': 'https://careers.etsy.com/jobs/search'},
     'display_name': 'Etsy',
     'industry': 'tech'},
    {'vendor': 'careers_page',
     'tenant': 'kpmguscareers.com',
     'host': 'kpmguscareers.com',
     'extra': {'listing_url': 'https://www.kpmguscareers.com/job-search/',
               'pagination_param': 'spage'},
     'display_name': 'KPMG US',
     'industry': 'consulting'},
    {'vendor': 'careers_page',
     'tenant': 'deel.com',
     'host': 'deel.com',
     'extra': {'listing_url': 'https://www.deel.com/careers/'},
     'display_name': 'Deel',
     'industry': 'tech'},
    {'vendor': 'careers_page',
     'tenant': 'shopify.com',
     'host': 'shopify.com',
     'extra': {'listing_url': 'https://www.shopify.com/careers'},
     'display_name': 'Shopify',
     'industry': 'tech'},
    {'vendor': 'successfactors',
     'tenant': 'careers.ey.com',
     'host': 'careers.ey.com',
     'extra': {'search_path': '/ey/search/'},
     'display_name': 'EY',
     'industry': 'consulting'},
    {'vendor': 'rippling', 'tenant': 'thoughtspot', 'display_name': 'ThoughtSpot', 'industry': 'tech'},
    {'vendor': 'custom_mottmac',
     'tenant': 'mottmac',
     'host': 'www.mottmac.com',
     'display_name': 'Mott MacDonald',
     'industry': 'engineering'},
    {'vendor': 'avature',
     'tenant': 'careers.twosigma.com',
     'host': 'careers.twosigma.com',
     'site': 'careers',
     'extra': {'listing_route': 'OpenRoles'},
     'display_name': 'Two Sigma',
     'industry': 'fintech'},
    {'vendor': 'avature',
     'tenant': 'jobs.ea.com',
     'host': 'jobs.ea.com',
     'site': 'en_US/careers',
     'extra': {},
     'display_name': 'Electronic Arts',
     'industry': 'tech'},
    {'vendor': 'avature',
     'tenant': 'apply.deloitte.com',
     'host': 'apply.deloitte.com',
     'site': 'en_US/careers?3_5_3=477%2C478%2C480&sort=relevancy',
     'extra': {},
     'display_name': 'Deloitte',
     'industry': 'consulting'},
    {'vendor': 'avature',
     'tenant': 'apply.deloitte.com',
     'host': 'apply.deloitte.com',
     'site': 'en_US/careers?3_5_3=479&sort=relevancy',
     'extra': {},
     'display_name': 'Deloitte',
     'industry': 'consulting'},
    {'vendor': 'custom_enphase',
     'tenant': 'enphase',
     'display_name': 'Enphase Energy',
     'industry': 'energy'},
    {'vendor': 'careers_page',
     'tenant': 'oxide.computer',
     'host': 'oxide.computer',
     'extra': {'listing_url': 'https://oxide.computer/careers'},
     'display_name': 'Oxide Computer',
     'industry': 'tech'},
    # END board research 2026-11
    # TalentBrew public HTML, employer-linked and provider-validated 2026-11-05.
    # Each exposes 15 readable rows; forbidden Ajax pagination remains truncated.
    {"vendor": "radancy_talentbrew", "tenant": "44408", "site": "",
     "host": "careers.synopsys.com", "display_name": "Synopsys", "industry": "tech"},
    {"vendor": "radancy_talentbrew", "tenant": "4673", "site": "",
     "host": "jobs.spectrum.com", "display_name": "Charter Communications", "industry": "telecom"},
    {"vendor": "radancy_talentbrew", "tenant": "34088", "site": "optum",
     "host": "careers.unitedhealthgroup.com", "display_name": "Optum", "industry": "healthcare"},
    {"vendor": "radancy_talentbrew", "tenant": "29673", "site": "",
     "host": "jobs.pge.com", "display_name": "PG&E", "industry": "energy"},
    {"vendor": "radancy_talentbrew", "tenant": "47438", "site": "",
     "host": "careers.solutionhealth.org", "display_name": "SolutionHealth", "industry": "healthcare"},
    # stantec.com/en/careers -> stantec.jobs; public NLX API, US scope.
    # The API lists location variants; the reader merges each exact reqid.
    {"vendor": "directemployers_nlx", "tenant": "stantec", "site": "usa",
     "host": "stantec.jobs", "display_name": "Stantec",
     "industry": "electrical_power"},
    # Workday employers' own `.jobs` microsites, read from the same public
    # NLX API (directemployers_nlx.BOARDS says how each was verified).
    {"vendor": "directemployers_nlx", "tenant": "ryder", "site": "usa",
     "host": "jobs.ryder.com", "display_name": "Ryder",
     "industry": "manufacturing_automotive"},
    {"vendor": "directemployers_nlx", "tenant": "burlington", "site": "usa",
     "host": "burlingtonstores.jobs", "display_name": "Burlington Stores",
     "industry": "ecommerce_retail"},
    {"vendor": "directemployers_nlx", "tenant": "flowserve", "site": "usa",
     "host": "careers.flowserve.com", "display_name": "Flowserve",
     "industry": "manufacturing_automotive"},
    {"vendor": "directemployers_nlx", "tenant": "bf", "site": "usa",
     "host": "careers.brown-forman.com", "display_name": "Brown-Forman",
     "industry": "ecommerce_retail"},
    {"vendor": "directemployers_nlx", "tenant": "oneok", "site": "usa",
     "host": "veterans.oneok.com", "display_name": "ONEOK",
     "industry": "energy"},
    {"vendor": "oracle_orc", "tenant": "jpmc", "site": "CX_1",
     "host": "jpmc.fa.oraclecloud.com", "display_name": "JPMorgan Chase",
     "industry": "banking"},
    {"vendor": "oracle_orc", "tenant": "eeho", "site": "CX_1",
     "host": "eeho.fa.us2.oraclecloud.com", "display_name": "Oracle",
     "industry": "tech"},
    # Probed live 2026-10-07: 866 open requisitions. Ford filed 627 H-1B
    # approvals in FY2026 and its only source on file was an unproven candidate.
    {"vendor": "oracle_orc", "tenant": "efds", "site": "CX_1",
     "host": "efds.fa.em5.oraclecloud.com", "display_name": "Ford Motor Company",
     "industry": "manufacturing_automotive"},
    # Dell: 425 H-1B approvals in FY2026, no proven board on file. Its pod
    # answers on a first-party host (allowlisted by name in oracle_orc).
    {"vendor": "oracle_orc", "tenant": "dell", "site": "CX_1001",
     "host": "enterpriseplatform.dell.com", "display_name": "Dell Technologies",
     "industry": "tech"},
    # Rivian: 325 approvals; its iCIMS source went dead when it migrated.
    {"vendor": "radancy", "tenant": "rivian", "site": "",
     "host": "careers.rivian.com", "display_name": "Rivian",
     "industry": "manufacturing_automotive"},
    # Atlassian's own listings endpoint (a config board; see
    # `official_career_registry.CUSTOM_BOARD_ADAPTERS`). Tenant == the row key,
    # exactly as `ConfigBoardProvider.default_endpoint` mints it.
    {"vendor": "custom_atlassian", "tenant": "atlassian", "site": "",
     "host": "www.atlassian.com", "display_name": "Atlassian",
     "industry": "tech"},
    {"vendor": "custom_ibm", "tenant": "ibm", "site": "",
     "host": "www-api.ibm.com", "display_name": "IBM", "industry": "tech"},
    {"vendor": "custom_tiktok", "tenant": "tiktok", "site": "",
     "host": "api.lifeattiktok.com", "display_name": "TikTok",
     "industry": "tech"},
    # Capgemini (1,612 H-1B approvals in FY2026). The source on file was its
    # RCM tenant, which no anonymous client can list; the RMK career site is
    # the readable half and is where the postings are.
    {"vendor": "successfactors", "tenant": "capgemini", "site": "",
     "host": "careers.capgemini.com", "display_name": "Capgemini",
     "industry": "tech"},
    # Wipro (1,192 H-1B approvals) and HCL (1,525). Both boards are large
    # and mostly outside the US, so each is walked through its own country
    # filter: 535 and 1,075 US postings on 2026-10-07.
    {"vendor": "successfactors", "tenant": "wipro", "site": "",
     "host": "careers.wipro.com", "display_name": "Wipro", "industry": "tech",
     "extra": {"unified": True, "location": "United States"}},
    {"vendor": "successfactors", "tenant": "hcltech", "site": "",
     "host": "careers.hcltech.com", "display_name": "HCLTech", "industry": "tech",
     "extra": {"unified": True,
               "facet_filters": {"custCountryRegion": ["United States"]}}},
    # Google and Goldman Sachs run their own stacks; see
    # `ats_providers.direct_boards` for what was probed and how each is read.
    {"vendor": "google_careers", "tenant": "google", "site": "",
     "host": "www.google.com", "display_name": "Google", "industry": "tech"},
    {"vendor": "goldman_sachs", "tenant": "goldmansachs", "site": "",
     "host": "api-higher.gs.com", "display_name": "Goldman Sachs",
     "industry": "banking"},
    # iCIMS seeds. Each was verified on 2026-08-18 to return real postings
    # through `IcimsProvider.list_jobs`, not merely to answer 200 - `*.icims.com`
    # is wildcard DNS, so "the host resolves" and even "the host serves HTML"
    # prove nothing about whether a tenant exists.
    #
    # The previous seed here was `us-careers-rivian`, and it is instructive:
    # Rivian has MIGRATED off iCIMS. That host still answers 200, with a
    # 143-byte body whose only content is `window.top.location.href =
    # 'https://careers.rivian.com/jobs'`. So the one seed the whole iCIMS source
    # had could never yield a posting, and the source would have measured as
    # "deployed and returning zero" rather than as "misconfigured".
    #
    # `careers-emory` is deliberately NOT here either: it is a landing page that
    # iframes the real board. `staff-emory` is where Emory's jobs are. A portal
    # that renders is not the same thing as a portal that hires.
    {"vendor": "icims", "tenant": "staff-emory", "site": "",
     "host": "staff-emory.icims.com", "display_name": "Emory University",
     "industry": "education"},
    {"vendor": "icims", "tenant": "careers-fremontbank", "site": "",
     "host": "careers-fremontbank.icims.com", "display_name": "Fremont Bank",
     "industry": "banking"},
    {"vendor": "icims", "tenant": "careers-fresenius-kabi", "site": "",
     "host": "careers-fresenius-kabi.icims.com",
     "display_name": "Fresenius Kabi", "industry": "pharma"},
    # Taleo, now that it is configurable. ADR-004 §3.3 declined to seed it
    # because "every zone needs an opaque portal id that is not derivable and
    # that we do not have"; `TaleoProvider._discover_portal` now reads that id
    # off the zone's own career-section page, so a bare zone is enough.
    {"vendor": "taleo", "tenant": "aarcorp", "site": "",
     "host": "aarcorp.taleo.net", "display_name": "AAR Corp",
     "industry": "aerospace"},
    {"vendor": "taleo", "tenant": "baesystems", "site": "",
     "host": "baesystems.taleo.net", "display_name": "BAE Systems",
     "industry": "aerospace"},
    # Vendors added on 2026-08-18 that have NO Python catalog and no discovered
    # endpoints yet. Without a seed each is a registered provider with zero
    # members - the exact "ships a source that returns nothing" failure the
    # provider registry was built to make impossible, reached by a different
    # route: the registration is complete, there is simply nothing to crawl.
    #
    # These are a BOOTSTRAP, not a catalog. Every one was listed successfully
    # through its provider on 2026-08-18 (`scripts/live_provider_check.py`), and
    # `employer_coverage.py discover-tenants` is what grows the set from here.
    #
    # UKG and Paylocity boards are identified by opaque ids that cannot be
    # derived from a company name, so these came from real URLs in the Common
    # Crawl index rather than from guessing.
    {"vendor": "jobvite", "tenant": "actionet", "site": "",
     "host": "", "display_name": "ActioNet", "industry": "tech"},
    {"vendor": "jobvite", "tenant": "venterra", "site": "",
     "host": "", "display_name": "Venterra Realty", "industry": "real_estate"},
    {"vendor": "bamboohr", "tenant": "24slg", "site": "",
     "host": "24slg.bamboohr.com", "display_name": "24SLG", "industry": "other"},
    {"vendor": "ukg", "tenant": "AAM1000AAM",
     "site": "c5a88c41-a6d1-4e5d-bf94-4d0432a0df30",
     "host": "recruiting.ultipro.com", "display_name": "AAM",
     "industry": "real_estate"},
    {"vendor": "paylocity", "tenant": "002dce18-ff77-4ac9-90f8-6a928b1044ef",
     "site": "", "host": "recruiting.paylocity.com",
     "display_name": "Your Home Improvement Company", "industry": "other"},
    {"vendor": "rippling", "tenant": "rippling", "site": "",
     "host": "ats.rippling.com", "display_name": "Rippling",
     "industry": "tech"},
    # Cornerstone site ids are not derivable and are not always 1: Arizona
    # serves 324 requisitions on site 4 and zero on site 1.
    {"vendor": "cornerstone", "tenant": "arizona", "site": "4",
     "host": "arizona.csod.com", "display_name": "University of Arizona",
     "industry": "education"},
    {"vendor": "cornerstone", "tenant": "alamo", "site": "1",
     "host": "alamo.csod.com", "display_name": "Alamo Colleges",
     "industry": "education"},
    {"vendor": "jazzhr", "tenant": "aamco", "site": "",
     "host": "aamco.applytojob.com", "display_name": "AAMCO",
     "industry": "automotive"},

    # Large employers found by running `PortalDiscovery.discover` against their
    # own domains on 2026-08-27, then re-validated one by one through the
    # provider (`AtsProvider.validate`) rather than trusted from the crawl.
    # Job counts are what that validation actually returned:
    #
    #   Texas Instruments   601   Honeywell  1,347
    #   Hilton            4,468   PepsiCo       50 (one page; iCIMS pages at 50)
    #
    # All four were `pending`/`deferred` in the company registry the whole time
    # and none had ever produced a posting, because the discovery queue was
    # stalled (see `company_registry_service.enqueue_discovery`). Seeding them
    # here is not a substitute for that fix; it is how the four largest names
    # the stall was hiding start producing inventory on the next tick rather
    # than after the backlog drains.
    {"vendor": "oracle_orc", "tenant": "edbz", "site": "CX_1",
     "host": "edbz.fa.us2.oraclecloud.com", "display_name": "Texas Instruments",
     "industry": "semiconductors"},
    {"vendor": "oracle_orc", "tenant": "ibqbjb", "site": "CX_1",
     "host": "ibqbjb.fa.ocs.oraclecloud.com", "display_name": "Honeywell",
     "industry": "manufacturing"},
    {"vendor": "oracle_orc", "tenant": "efet", "site": "CX_1",
     "host": "efet.fa.us2.oraclecloud.com", "display_name": "Hilton",
     "industry": "hospitality"},
    {"vendor": "icims", "tenant": "uscareers-pepsico", "site": "",
     "host": "uscareers-pepsico.icims.com", "display_name": "PepsiCo",
     "industry": "ecommerce_retail"},

    # Direct-employer onboarding, 2026-10-21. Every row below is the exact
    # endpoint an employer's OWN career page links (or its employer-hosted
    # config names), validated live through its provider the same day; the
    # record and counts are in docs/audit/direct-employer-onboarding.md and
    # `scripts/onboard_researched_companies.py` re-checks that each one is
    # still served by these tables. Seeds rather than a catalog because these
    # vendors have no Python catalog (ADR-004: their registry is
    # `company_ats_endpoints`, which the owner fills with `--apply`).
    #
    # Cognite's board is in Greenhouse's EU region: `site` carries the region,
    # and `list_member` routes a regional member through the provider, never
    # the US board API.
    {"vendor": "greenhouse", "tenant": "cognite", "site": "eu", "host": "",
     "display_name": "Cognite", "industry": "tech"},
    # Oracle Recruiting Cloud: exact pod host + site from the official link.
    # DTCC's link carries a category facet; the source is the whole site.
    {"vendor": "oracle_orc", "tenant": "fa-exty-saasfaprod1", "site": "CX_1",
     "host": "fa-exty-saasfaprod1.fa.ocs.oraclecloud.com",
     "display_name": "Howmet Aerospace", "industry": "aerospace_defense"},
    {"vendor": "oracle_orc", "tenant": "ebxr", "site": "CX_1",
     "host": "ebxr.fa.us2.oraclecloud.com",
     "display_name": "The Depository Trust & Clearing Corporation (DTCC)",
     "industry": "fintech"},
    {"vendor": "oracle_orc", "tenant": "fa-epcb-saasfaprod1", "site": "CX",
     "host": "fa-epcb-saasfaprod1.fa.ocs.oraclecloud.com",
     "display_name": "Verint", "industry": "tech"},
    # iCIMS tenants linked from the employers' own careers pages.
    {"vendor": "icims", "tenant": "globalcareers-appliedsystems", "site": "",
     "host": "globalcareers-appliedsystems.icims.com",
     "display_name": "Applied Systems", "industry": "tech"},
    {"vendor": "icims", "tenant": "careers-delta-americas", "site": "",
     "host": "careers-delta-americas.icims.com",
     "display_name": "Delta Electronics Americas",
     "industry": "manufacturing_automotive"},
    # iCIMS Jibe front ends: the public /api/jobs contract `radancy` reads.
    {"vendor": "radancy", "tenant": "echostar", "site": "",
     "host": "jobs.echostar.com", "display_name": "EchoStar",
     "industry": "telecom"},
    {"vendor": "radancy", "tenant": "firstcitizens", "site": "",
     "host": "jobs.firstcitizens.com", "display_name": "First Citizens Bank",
     "industry": "banking"},
    {"vendor": "radancy", "tenant": "ice", "site": "",
     "host": "careers.ice.com", "display_name": "Intercontinental Exchange (ICE)",
     "industry": "fintech"},
    # Phenom front ends (US).
    {"vendor": "phenom", "tenant": "acrisure", "site": "",
     "host": "careers.acrisure.com", "display_name": "Acrisure",
     "industry": "insurance"},
    {"vendor": "phenom", "tenant": "baesystems", "site": "",
     "host": "jobs.baesystems.com", "display_name": "BAE Systems, Inc.",
     "industry": "aerospace_defense"},
    # SAP SuccessFactors RMK sites on the employers' own hosts.
    {"vendor": "successfactors", "tenant": "celestica", "site": "",
     "host": "careers.celestica.com", "display_name": "Celestica",
     "industry": "manufacturing_automotive"},
    {"vendor": "successfactors", "tenant": "nomura", "site": "",
     "host": "careers.nomura.com", "display_name": "Nomura",
     "industry": "banking"},
    {"vendor": "successfactors", "tenant": "psegliny", "site": "",
     "host": "jobs.psegliny.com", "display_name": "PSEG Long Island",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "schaeffler", "site": "",
     "host": "jobs.schaeffler.com", "display_name": "Schaeffler",
     "industry": "manufacturing_automotive"},
    {"vendor": "successfactors", "tenant": "lubrizol", "site": "",
     "host": "jobs.lubrizol.com", "display_name": "The Lubrizol Corporation",
     "industry": "manufacturing_automotive"},
    {"vendor": "successfactors", "tenant": "venturafoods", "site": "",
     "host": "jobs.venturafoods.com", "display_name": "Ventura Foods",
     "industry": "other"},
    # UKG boards: customer code + JobBoard GUID from the official link (or its
    # redirect). Roper's shared board (SoftWriters) is deliberately absent:
    # the provider cannot filter it to the hiring entity.
    {"vendor": "ukg", "tenant": "SCH1012SHRZ",
     "site": "813f24f9-0154-46d6-bbb4-966dd708b1ff",
     "host": "recruiting.ultipro.com", "display_name": "Schurz Communications",
     "industry": "media"},
    {"vendor": "ukg", "tenant": "TRO1001TROO",
     "site": "2b13054b-60bb-410d-9136-e52c1c7d9720",
     "host": "recruiting2.ultipro.com", "display_name": "Troon",
     "industry": "hospitality"},
    {"vendor": "jobvite", "tenant": "uplight", "site": "", "host": "",
     "display_name": "Uplight", "industry": "energy"},
    {"vendor": "jazzhr", "tenant": "productiveplayhouse", "site": "",
     "host": "productiveplayhouse.applytojob.com",
     "display_name": "Productive Playhouse", "industry": "tech"},
    {"vendor": "adp_wfn", "tenant": "5a22940c-3629-44d9-813a-0ccee8ac9aac",
     "site": "19000101_000001", "host": "workforcenow.adp.com",
     "display_name": "Texas Windstorm Insurance Association",
     "industry": "insurance"},

    # Owner priority list (software / AI / data / cloud / electrical-power),
    # 2026-10-21: the employers in it that no crawl table carried, each read
    # from the board its own careers page links. Power utilities first: the
    # feed-fidelity audit measured them as the gap for electrical users.
    {"vendor": "successfactors", "tenant": "dominionenergy", "site": "",
     "host": "careers.dominionenergy.com", "display_name": "Dominion Energy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "entergy", "site": "",
     "host": "jobs.entergy.com", "display_name": "Entergy", "industry": "energy"},
    {"vendor": "successfactors", "tenant": "dteenergy", "site": "",
     "host": "careers.dteenergy.com", "display_name": "DTE Energy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "consumersenergy", "site": "",
     "host": "careers.consumersenergy.com", "display_name": "Consumers Energy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "nexteraenergy", "site": "",
     "host": "jobs.nexteraenergy.com", "display_name": "NextEra Energy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "pseg", "site": "",
     "host": "jobs.pseg.com", "display_name": "PSEG", "industry": "energy"},
    {"vendor": "successfactors", "tenant": "hubbell", "site": "",
     "host": "careers.hubbell.com", "display_name": "Hubbell",
     "industry": "manufacturing_automotive"},
    {"vendor": "successfactors", "tenant": "bv", "site": "",
     "host": "careers.bv.com", "display_name": "Black & Veatch",
     "industry": "energy"},
    {"vendor": "oracle_orc", "tenant": "ejcu", "site": "CX_1033",
     "host": "ejcu.fa.us6.oraclecloud.com", "display_name": "Con Edison",
     "industry": "energy"},
    {"vendor": "radancy", "tenant": "exeloncorp", "site": "",
     "host": "jobs.exeloncorp.com", "display_name": "Exelon", "industry": "energy"},
    {"vendor": "phenom", "tenant": "abb", "site": "", "host": "careers.abb",
     "display_name": "ABB", "industry": "manufacturing_automotive"},
    {"vendor": "icims", "tenant": "allcareers-quanta", "site": "",
     "host": "allcareers-quanta.icims.com", "display_name": "Quanta Services",
     "industry": "energy"},
    {"vendor": "icims", "tenant": "careers-sargentlundy", "site": "",
     "host": "careers-sargentlundy.icims.com", "display_name": "Sargent & Lundy",
     "industry": "energy"},
    {"vendor": "phenom", "tenant": "snowflake", "site": "",
     "host": "careers.snowflake.com", "display_name": "Snowflake",
     "industry": "tech"},
    # NetApp moved its board to SAP SuccessFactors (jobs.netapp.com, linked
    # from careers.netapp.com - 296 openings on 2026-10-23). The old Eightfold
    # tenant's v2 API still LISTS a frozen set of jobs whose pages all read
    # "The job you are looking for may have closed", and its pcsx search
    # returns nothing - so reading it served closed jobs as open.
    {"vendor": "successfactors", "tenant": "netapp", "site": "",
     "host": "jobs.netapp.com", "display_name": "NetApp", "industry": "tech"},
    # Power, second pass: utilities, grid equipment, A/E power-design and EE
    # manufacturers, each from the board its own careers page links.
    {"vendor": "oracle_orc", "tenant": "fa-etjd-saasfaprod1", "site": "CX_1",
     "host": "fa-etjd-saasfaprod1.fa.ocs.oraclecloud.com", "display_name": "FirstEnergy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "pacificorp", "site": "",
     "host": "careers.pacificorp.com", "display_name": "PacifiCorp",
     "industry": "energy"},
    {"vendor": "radancy", "tenant": "pplweb", "site": "",
     "host": "careers.pplweb.com", "display_name": "PPL",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "wecenergygroup", "site": "",
     "host": "careers.wecenergygroup.com", "display_name": "WEC Energy Group",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "aps", "site": "",
     "host": "careers.aps.com", "display_name": "Arizona Public Service",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "centerpointenergy", "site": "",
     "host": "careers.centerpointenergy.com", "display_name": "CenterPoint Energy",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "pse", "site": "",
     "host": "jobs.pse.com", "display_name": "Puget Sound Energy",
     "industry": "energy"},
    {"vendor": "radancy", "tenant": "constellationenergy", "site": "",
     "host": "jobs.constellationenergy.com", "display_name": "Constellation Energy",
     "industry": "energy"},
    {"vendor": "oracle_orc", "tenant": "ejia", "site": "CX_1001",
     "host": "ejia.fa.us6.oraclecloud.com", "display_name": "S&C Electric",
     "industry": "energy"},
    {"vendor": "ukg", "tenant": "ULT1008ULTE", "site": "71bc1da6-c7b0-4b37-9f7b-076d7d68c57b",
     "host": "recruiting2.ultipro.com", "display_name": "Ulteig",
     "industry": "energy"},
    {"vendor": "taleo", "tenant": "hdr", "site": "",
     "host": "hdr.taleo.net", "display_name": "HDR",
     "industry": "energy"},
    {"vendor": "phenom", "tenant": "bechtel", "site": "",
     "host": "jobs.bechtel.com", "display_name": "Bechtel",
     "industry": "energy"},
    {"vendor": "oracle_orc", "tenant": "hdjq", "site": "CX_1",
     "host": "hdjq.fa.us2.oraclecloud.com", "display_name": "Emerson",
     "industry": "manufacturing_automotive"},
    {"vendor": "oracle_orc", "tenant": "egup", "site": "CX",
     "host": "egup.fa.us2.oraclecloud.com", "display_name": "Vertiv",
     "industry": "manufacturing_automotive"},
    {"vendor": "oracle_orc", "tenant": "fa-esbv-saasfaprod1", "site": "CX_1",
     "host": "fa-esbv-saasfaprod1.fa.ocs.oraclecloud.com", "display_name": "First Solar",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "landisgyr", "site": "",
     "host": "careers.landisgyr.com", "display_name": "Landis+Gyr",
     "industry": "energy"},
    {"vendor": "successfactors", "tenant": "southwire", "site": "",
     "host": "careers.southwire.com", "display_name": "Southwire",
     "industry": "manufacturing_automotive"},
    {"vendor": "successfactors", "tenant": "westinghousenuclear", "site": "",
     "host": "careers.westinghousenuclear.com", "display_name": "Westinghouse Electric",
     "industry": "energy"},
    # Direct-employer sources on shared providers added 2026-10-21
    # (`docs/audit/jobright-2026-10-21`, rules 9-10). Each employer's OWN
    # careers page embeds or links the exact endpoint below, and each was
    # listed live through its provider before being added here; the counts are
    # what that run returned, not a promise about today.
    #
    # Paycor Recruiting: the exact clientId from the employer's embed.
    # RevSpring's aggregate lists two business units, "RevSpring Inc" (58) and
    # "Apex Revenue Technologies" (18) - Apex combined into RevSpring in 2018
    # and its brand was folded in 2019, so both are RevSpring's own roles and
    # each row keeps its unit. Spring Arbor's embed carries `test=testing`,
    # which the embed script never forwards (38 postings either way).
    {"vendor": "paycor", "tenant": "8a7883d0798f66af0179905b7890010b",
     "site": "aggregate", "host": "recruitingbypaycor.com",
     "display_name": "RevSpring", "industry": "tech"},
    {"vendor": "paycor", "tenant": "8a7883c66ee9a5cc016ef0ea2d5b06cb",
     "site": "", "host": "recruitingbypaycor.com",
     "display_name": "Spring Arbor University", "industry": "education"},
    # BreezyHR: destroai.com/careers links destro-ai.breezy.hr/. The research
    # matrix recorded one role; the board held 13 (two same-title roles in
    # different cities are different requisitions).
    {"vendor": "breezy", "tenant": "destro-ai", "site": "",
     "host": "destro-ai.breezy.hr", "display_name": "Destro AI",
     "industry": "tech"},
    # Paycom: lincolninst.edu careers links the exact clientkey below. 7 of a
    # reported 7; the listing date is relative ("2 days ago") and the detail's
    # JSON-LD date replaces it. Center for Geospatial Solutions roles are a
    # Lincoln Institute program, on the Institute's own board.
    {"vendor": "paycom", "tenant": "AC25DFC6E5002C200B92C92109B3F768",
     "site": "", "host": "www.paycomonline.net",
     "display_name": "Lincoln Institute of Land Policy", "industry": "other"},
    # AppOne / Paychex Recruiting: universalbackground.com links the exact
    # ServerVar; its search page's own "browse all by category" link (client
    # 18117) lists every requisition. 10 parsed, 10 distinct ids.
    {"vendor": "appone", "tenant": "universalbackgroundscreening.appone.com",
     "site": "", "host": "www2.appone.com",
     "display_name": "Universal Background Screening", "industry": "other"},
    # Own careers pages (`careers_page`), read live through the extended
    # own-site reader on 2026-10-22. Counts are what that run returned.
    # MATS Research migrated to an official Rippling embed (data-job-board-id),
    # observed 2026-11-05: 19 location rows, 10 IDs, 9 staff requisitions + 1 EOI.
    {"vendor": "rippling", "tenant": "mats-research", "site": "",
     "host": "", "display_name": "MATS Research", "industry": "other"},
    # Orange Logic: 8 (two invisible leftover links excluded; one of them 404s).
    {"vendor": "careers_page", "tenant": "orangelogic.com", "site": "",
     "host": "orangelogic.com", "display_name": "Orange Logic", "industry": "tech",
     "extra": {"listing_url": "https://www.orangelogic.com/about/careers"}},
    # Rugged Science: 4 ('Learn more' cards titled from the card heading).
    {"vendor": "careers_page", "tenant": "ruggedscience.com", "site": "",
     "host": "ruggedscience.com", "display_name": "Rugged Science", "industry": "manufacturing",
     "extra": {"listing_url": "https://ruggedscience.com/careers/"}},
    # Nous Research: 13 (apply by email: manual handoff, never sent).
    {"vendor": "careers_page", "tenant": "nousresearch.com", "site": "",
     "host": "nousresearch.com", "display_name": "Nous Research", "industry": "tech",
     "extra": {"listing_url": "https://nousresearch.com/careers"}},
    # GMI Cloud: 8 (LinkedIn apply links: discovery only, manual handoff).
    {"vendor": "careers_page", "tenant": "gmicloud.ai", "site": "",
     "host": "gmicloud.ai", "display_name": "GMI Cloud", "industry": "tech",
     "extra": {"listing_url": "https://www.gmicloud.ai/en/company/career"}},
    # Attune: 4 (LinkedIn apply links: discovery only, manual handoff).
    {"vendor": "careers_page", "tenant": "attune.ai", "site": "",
     "host": "attune.ai", "display_name": "Attune", "industry": "tech",
     "extra": {"listing_url": "https://www.attune.ai/company"}},
    # Upwind Security: the Comeet WordPress plugin renders all positions on
    # upwind.io itself (/careers/co/<loc>/<uid>/<slug>/all); 94 of 94, id =
    # Comeet position uid. No Comeet API token was needed or guessed.
    {"vendor": "careers_page", "tenant": "upwind.io", "site": "",
     "host": "upwind.io", "display_name": "Upwind Security", "industry": "tech",
     "extra": {"listing_url": "https://www.upwind.io/careers"}},
    # Avature, server-rendered SearchJobs/JobDetail. Frequentis: 64 of 64
    # reported. Flint Hills Resources: the SHARED Koch board through the exact
    # FHR-filtered link fhr.com's careers page (now kochinc.com) prints, 31 of
    # 31, each row also required to name "Flint Hills Resources" - never all
    # of Koch attributed to FHR.
    {"vendor": "avature", "tenant": "jobs.frequentis.com", "site": "careers",
     "host": "jobs.frequentis.com", "display_name": "Frequentis",
     "industry": "tech"},
    {"vendor": "avature", "tenant": "koch.avature.net",
     "site": "en_US/careers?732=6297&tags=rm.kcm.web.kcm-004",
     "host": "koch.avature.net", "display_name": "Flint Hills Resources",
     "industry": "other", "extra": {"entity_name": "Flint Hills Resources"}},
    # Official careers links rechecked 2026-11-05; exact template route is data.
    # Siemens: 516 in a 150s partial read (truncated); Energy: all 1,905.
    {"vendor": "avature", "tenant": "jobs.siemens.com",
     "site": "en_US/externaljobs", "host": "jobs.siemens.com",
     "display_name": "Siemens", "industry": "manufacturing_automotive"},
    {"vendor": "avature", "tenant": "jobs.siemens-energy.com",
     "site": "en_US/jobs", "host": "jobs.siemens-energy.com",
     "display_name": "Siemens Energy", "industry": "energy",
     "extra": {"listing_route": "Jobs"}},
    # iCIMS Jibe: echostar.com/careers -> jobs.echostar.com/jobs, whose page
    # declares canonical dish.jibeapply.com. 656 of 656, all dated; apply
    # links go to the iCIMS tenant attract-careers1-echostar.
    {"vendor": "jibe", "tenant": "dish", "site": "",
     "host": "dish.jibeapply.com", "display_name": "EchoStar",
     "industry": "telecom"},
)


def _member_key_for(vendor: str, tenant: str, site: str = "") -> str:
    """`Endpoint.member_key`, recomputed here rather than imported.

    Must stay byte-identical to `ats_providers.base.Endpoint.member_key`: under
    ADR-003 this is the PREFIX of every `source_job_id` a board writes, so a
    divergence would fork one employer's inventory into two.
    """
    base = f"{vendor}-{tenant}"
    if site:
        base = f"{base}-{site}"
    return _slug(base, 140)


# These hand-verified career sites use final URLs. Never follow a handoff
# to Workday or a different board. Generated sitemap seeds retain their policy.
_DIRECT_CAREER_HOSTS = frozenset(
    row["host"] for row in _SEED_ENDPOINTS if row["vendor"] == "job_sitemap"
)


def _endpoint_member(vendor: str, *, tenant: str, site: str = "", host: str = "",
                     display_name: str = "", industry: str = "",
                     extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One crawlable member, in the shape every listing path here expects.

    Carries the legacy per-source field names (`tenant`/`wd_host`/`site` for
    Workday, `ats`/`slug` for career pages) alongside the vendor-neutral ones, so
    `_list_workday` and `_list_career` keep working on a member that came out of
    Mongo rather than out of a catalog.
    """
    extra = dict(extra or {})
    member: Dict[str, Any] = {
        "member_key": _member_key_for(vendor, tenant, site),
        "source": source_of_vendor(vendor),
        "vendor": vendor,
        "ats": vendor,
        "tenant": tenant,
        "slug": tenant,
        "site": site,
        "host": host,
        "display_name": display_name or tenant,
        "industry": industry or "other",
        "extra": extra,
    }
    if vendor == "workday":
        member["wd_host"] = _slug(extra.get("wd_host")) or "wd1"
        member["site"] = site or "External"
    return member


def _workday_own_site_rows() -> Tuple[Dict[str, Any], ...]:
    """Workday employers' own careers sites (`workday_own_site_catalog`), or ()
    if that generated module cannot be imported: a bad regeneration must not
    take the other seeds down with it."""
    try:
        from services.workday_own_site_catalog import WORKDAY_OWN_SITES
        return tuple(WORKDAY_OWN_SITES)
    except Exception as exc:  # pragma: no cover - defensive
        logger.warning("ingest: workday_own_site_catalog unavailable (%s)",
                       type(exc).__name__)
        return ()


def _load_seed_members(source: str) -> List[Dict[str, Any]]:
    return [_endpoint_member(row["vendor"], tenant=row["tenant"],
                             site=row.get("site") or "",
                             host=row.get("host") or "",
                             display_name=row.get("display_name") or "",
                             industry=row.get("industry") or "",
                             extra=row.get("extra") or None)
            for row in _SEED_ENDPOINTS + _workday_own_site_rows()
            if source_of_vendor(row["vendor"]) == source
            and row["vendor"] in _TERMLESS_ATS]


def _mongo_members(source: str) -> List[Dict[str, Any]]:
    """Members from `company_ats_endpoints`, or [] if that is unreachable.

    ADR-004 §4.4: `registry_members` reads the UNION of catalog and Mongo, so
    nothing regresses while the collection is empty or the cluster is down. This
    therefore never raises and never blocks - a crawl that cannot read the new
    registry must still crawl the old one.

    Queried per vendor so the `(vendor, status)` index does the work instead of a
    collection scan, and capped per vendor because that collection is designed to
    grow without bound while a shard is not.
    """
    vendors = [v for v in _TERMLESS_ATS if source_of_vendor(v) == source]
    if not vendors:
        return []
    try:
        from services import company_registry_service as company_registry
    except Exception as exc:
        logger.warning("ingest: company registry unavailable (%s)",
                       type(exc).__name__)
        return []

    out: List[Dict[str, Any]] = []
    for vendor in vendors:
        try:
            docs = list(company_registry.iter_endpoints(
                vendor=vendor, limit=MONGO_ENDPOINTS_PER_VENDOR))
        except Exception as exc:
            logger.warning("ingest: endpoint read failed for %s (%s)",
                           vendor, type(exc).__name__)
            continue
        for doc in docs:
            tenant = str(doc.get("tenant") or "").strip()
            if not tenant:
                continue
            out.append(_endpoint_member(
                vendor, tenant=tenant,
                site=str(doc.get("site") or "").strip(),
                host=str(doc.get("host") or "").strip().lower(),
                display_name=str(doc.get("display_name") or "").strip(),
                industry=str(doc.get("industry") or "").strip(),
                extra=doc.get("extra") or {}))
    return out


def _vendor_of(member: Dict[str, Any]) -> str:
    """The provider key for a member, whatever field it arrived under.

    Legacy Workday members name no vendor at all and legacy career members name
    it `ats`, so this is the one place that reconciles the three spellings.
    """
    return _slug(member.get("vendor")
                 or member.get("ats")
                 or ("workday" if member.get("source") == SOURCE_WORKDAY
                     else ""), 60)


def _identity_of(member: Dict[str, Any]) -> Tuple[str, str, str]:
    """(vendor, tenant, site), lowercased - the board's real identity.

    Deduping on `member_key` alone is not enough. The legacy Workday catalog
    keys a member on the bare tenant while `Endpoint.member_key` keys it on
    `workday-<tenant>-<site>`, so once `seed_from_catalogs` has run, the same
    board arrives twice under two different keys - and two keys means two
    `source_job_id` prefixes, i.e. every Workday posting duplicated.
    """
    tenant = str(member.get("tenant") or member.get("slug") or "").strip().lower()
    return (_vendor_of(member), tenant,
            str(member.get("site") or "").strip().lower())


def _load_members(source: str) -> List[Dict[str, Any]]:
    """Catalog members first, then anything Mongo adds that is genuinely new.

    Catalog order is preserved and catalog rows win every collision, so turning
    the new registry on cannot move or restate an existing member.
    """
    if source == SOURCE_WORKDAY:
        members = _load_workday_members()
    elif source == SOURCE_CAREER:
        members = _load_career_members()
    else:
        members = _load_seed_members(source)

    # Seeds for a source that ALSO has a catalog (Taleo rides on career-pages)
    # would otherwise be defined and never loaded: the branch above returns the
    # catalog and stops. `_SEED_ENDPOINTS` is the only bootstrap a vendor with
    # no catalog has, so dropping it silently ships a vendor that returns zero -
    # which is precisely what this module's own `_TERMLESS_ATS` comment warns
    # about. Deduped by the member_key/identity pass below.
    if source in (SOURCE_WORKDAY, SOURCE_CAREER):
        members = members + _load_seed_members(source)

    keys: Set[str] = {m["member_key"] for m in members}
    identities: Set[Tuple[str, str, str]] = {_identity_of(m) for m in members}
    for member in _mongo_members(source):
        identity = _identity_of(member)
        if member["member_key"] in keys or identity in identities:
            continue
        keys.add(member["member_key"])
        identities.add(identity)
        members.append(member)
    return members


def registry_members(source: str) -> List[Dict[str, Any]]:
    """Every crawlable member of a source registry, deduped by member_key.

    Cached at module scope after first use. The catalogs are large literal
    lists, so they are imported lazily (inside the loader) to keep this module
    out of the cold-start import graph of anything that merely references a
    constant here.
    """
    src = normalize_source(source)
    now = time.monotonic()
    with _REGISTRY_LOCK:
        cached = _REGISTRY_CACHE.get(src)
        if cached is not None:
            age = now - _REGISTRY_CACHED_AT.get(src, 0.0)
            if REGISTRY_TTL_SECONDS <= 0 or age < REGISTRY_TTL_SECONDS:
                return cached
    members = _load_members(src)
    with _REGISTRY_LOCK:
        _REGISTRY_CACHE[src] = members
        _REGISTRY_CACHED_AT[src] = now
    return members


def reset_registry_cache() -> None:
    """Test hook: drop the cached registries (they are otherwise process-wide)."""
    with _REGISTRY_LOCK:
        _REGISTRY_CACHE.clear()
        _REGISTRY_CACHED_AT.clear()


def normalize_source(source: Any) -> str:
    src = _slug(source, 60)
    if src not in SOURCES:
        raise ValueError(f"unknown ingestion source: {source!r}")
    return src


def shard_count(source: str) -> int:
    return max(1, int(SHARD_COUNTS.get(normalize_source(source), 1)))


def shard_name(index: int) -> str:
    return f"s{int(index):03d}"


def all_shards(source: str) -> List[str]:
    return [shard_name(i) for i in range(shard_count(source))]


def _bucket(member_key: str, count: int) -> int:
    """Stable hash bucket.

    Deliberately NOT `index % count`: the catalogs are regenerated by a script,
    and inserting one row in the middle of a list-index partition would move
    almost every member to a different shard, invalidating every watermark and
    forcing a full re-crawl. blake2b of the member key is stable across
    processes and Python versions (unlike `hash()`, which is salted per process
    for str).
    """
    digest = hashlib.blake2b(member_key.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "big") % max(1, int(count))


def shard_of(source: str, member_key: str) -> str:
    return shard_name(_bucket(str(member_key or ""), shard_count(source)))


def normalize_shard(source: str, shard: Any) -> str:
    """Validate a shard id against the COMPUTED shard set.

    The shard arrives in a job payload, and a job payload is not a trusted
    channel, so it is checked against a server-generated set rather than merely
    sanitized. Nothing else in a payload is ever used to build a URL.
    """
    src = normalize_source(source)
    candidate = _slug(shard, 16)
    if candidate not in set(all_shards(src)):
        raise ValueError(f"unknown shard {shard!r} for source {src}")
    return candidate


def shard_members(source: str, shard: str) -> List[Dict[str, Any]]:
    src = normalize_source(source)
    target = normalize_shard(src, shard)
    count = shard_count(src)
    return [m for m in registry_members(src)
            if shard_name(_bucket(m["member_key"], count)) == target]


def registry_stats() -> Dict[str, Any]:
    """Operator view: registry size, shard count, and the largest shard (the
    thing that actually bounds a retry)."""
    out: Dict[str, Any] = {}
    for src in SOURCES:
        members = registry_members(src)
        count = shard_count(src)
        sizes: Dict[str, int] = defaultdict(int)
        for m in members:
            sizes[shard_name(_bucket(m["member_key"], count))] += 1
        out[src] = {
            "members": len(members),
            "shards": count,
            "max_shard_size": max(sizes.values()) if sizes else 0,
            "min_shard_size": min(sizes.values()) if sizes else 0,
            "empty_shards": count - len(sizes),
        }
    return out


# ---------------------------------------------------------------------------
# Outbound safety: server-built URLs, host allowlist, SSRF guard
# ---------------------------------------------------------------------------

# The literal, known-good lists. These are the FALLBACK, and the reason the
# derived tables below are built with `|` rather than `=`: this is the SSRF
# boundary, so a failed provider import must leave it at the old list, never at
# "empty" (which silently stops the live crawl) and never at "allow all".
_LEGACY_HOST_ALLOW: Dict[str, Tuple[str, ...]] = {
    SOURCE_WORKDAY: (".myworkdayjobs.com",),
    SOURCE_CAREER: (
        "boards-api.greenhouse.io",
        "api.lever.co",
        "api.ashbyhq.com",
        "api.smartrecruiters.com",
        "apply.workable.com",
        ".recruitee.com",
        "www.governmentjobs.com",
    ),
}


# Hosts the LIVENESS PROBE may touch. Deliberately a second list rather than an
# addition to `_HOST_ALLOW`: those are the machine-readable list APIs the crawl
# reads, these are the PUBLIC apply pages a candidate would click, and they are
# different hosts (`boards-api.greenhouse.io` vs `boards.greenhouse.io`).
# Widening the crawl list to cover probing would grow the fetch surface for no
# reason, so the two capabilities stay separately allowlisted.
_LEGACY_PROBE_HOST_ALLOW: Dict[str, Tuple[str, ...]] = {
    SOURCE_WORKDAY: (".myworkdayjobs.com",),
    SOURCE_CAREER: (
        "boards.greenhouse.io",
        "job-boards.greenhouse.io",
        "jobs.lever.co",
        "jobs.ashbyhq.com",
        "jobs.smartrecruiters.com",
        "careers.smartrecruiters.com",
        "apply.workable.com",
        ".recruitee.com",
        "www.governmentjobs.com",
    ),
}


def _derived_host_allow(legacy: Dict[str, Tuple[str, ...]],
                        attr: str) -> Dict[str, Tuple[str, ...]]:
    """Legacy hosts for each source, plus every host the providers declare.

    The added set is vendor-wide rather than per-source because a source is no
    longer a fixed vendor list: once members come from `company_ats_endpoints`,
    any provider's endpoint can turn up in the career-pages sweep (that is how
    Taleo is covered). Narrowing this back to per-vendor would be strictly
    tighter and is the obvious next refinement; it needs the guard to be handed
    the member's vendor everywhere, not just on the provider path.

    Every source gets a key, including the new ones, so `_allowed_by` never has
    to distinguish "no entry" from "empty entry".
    """
    registry = _ats_registry()
    added: Tuple[str, ...] = ()
    if registry is not None:
        try:
            added = tuple(getattr(registry, attr)())
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("ingest: %s() failed (%s)", attr, type(exc).__name__)
    return {src: tuple(sorted(set(legacy.get(src, ())) | set(added)))
            for src in SOURCES}


_HOST_ALLOW: Dict[str, Tuple[str, ...]] = _derived_host_allow(
    _LEGACY_HOST_ALLOW, "api_hosts")
_PROBE_HOST_ALLOW: Dict[str, Tuple[str, ...]] = _derived_host_allow(
    _LEGACY_PROBE_HOST_ALLOW, "portal_hosts")


def _allowed_by(table: Dict[str, Tuple[str, ...]], source: str, url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    if (parsed.scheme or "").lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for allowed in table.get(source, ()):
        if allowed.startswith("."):
            if host.endswith(allowed):
                return True
        elif host == allowed:
            return True
    return False


def probe_host_allowed(source: str, url: str) -> bool:
    return _allowed_by(_PROBE_HOST_ALLOW, source, url)


def assert_probe_url(source: str, url: str) -> str:
    """Probe-side twin of `assert_outbound_url`, same fail-closed posture.

    The canonical_url is the one URL in this module that came from a THIRD PARTY
    rather than being built from the server-side registry, so the SSRF guard
    here is load-bearing rather than defence in depth.
    """
    if not probe_host_allowed(source, url):
        raise ValueError("probe host not allowed for this source")
    from services.jd_fetcher import url_is_safe

    ok, reason = url_is_safe(url)
    if not ok:
        raise ValueError(f"probe url blocked: {reason}")
    return url


def host_allowed(source: str, url: str) -> bool:
    """Defence in depth. Every URL this module fetches is BUILT from the
    server-side registry, so this can only fail if a future edit starts taking
    a host from data. It is checked anyway, because that is exactly the kind of
    edit that turns a crawler into an SSRF primitive."""
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    if (parsed.scheme or "").lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    if not host:
        return False
    for allowed in _HOST_ALLOW.get(source, ()):
        if allowed.startswith("."):
            if host.endswith(allowed):
                return True
        elif host == allowed:
            return True
    return False


def assert_outbound_url(source: str, url: str) -> str:
    """Host allowlist + the shared SSRF guard (public-IP-only resolution).

    Fails CLOSED: a DNS failure or a name that resolves into private space is
    refused rather than fetched.
    """
    if not host_allowed(source, url):
        raise ValueError("outbound host not allowed for this source")
    from services.jd_fetcher import url_is_safe

    ok, reason = url_is_safe(url)
    if not ok:
        raise ValueError(f"outbound url blocked: {reason}")
    return url


def _own_site_host(member: Dict[str, Any]) -> str:
    """The one host a `careers_page` member may fetch, or "" for every other
    vendor."""
    # `job_sitemap` (an employer's branded careers site read from its sitemap)
    # is pinned the same way: its host is the employer's, never a vendor's.
    if _vendor_of(member) not in ("careers_page", "job_sitemap"):
        return ""
    host = str(member.get("host") or member.get("tenant") or "").strip().lower()
    host = host[4:] if host.startswith("www.") else host
    return host if re.match(r"^[a-z0-9][a-z0-9.-]{2,120}\.[a-z]{2,24}$", host) else ""


def assert_own_site_url(own_host: str, url: str) -> str:
    """HTTPS, on the member's own host (or a subdomain of it), and public."""
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    if parsed.scheme != "https" or not own_host or not (
            host == own_host or host.endswith(f".{own_host}")):
        raise ValueError("outbound host is not this employer's own site")
    from services.jd_fetcher import url_is_safe

    ok, reason = url_is_safe(url)
    if not ok:
        raise ValueError(f"outbound url blocked: {reason}")
    return url


# ---------------------------------------------------------------------------
# Vendor-wide brake (Workday)
# ---------------------------------------------------------------------------

class VendorGate:
    """Process-wide spacing and challenge cooldown for ONE vendor.

    Unlike `HostPolicy` this is shared by every shard in the process, because
    the vendor's bot wall counts requests per source IP, not per run or per
    hostname. Three rules:

    * spacing - one request per `interval` seconds across all threads. A
      caller that cannot get a slot before its deadline is refused WITHOUT
      booking one, so a refusal never pushes later callers back;
    * challenge - a 429 or a Cloudflare challenge doubles the interval (up to
      `max_interval`) and closes the gate for a cooldown that doubles with each
      consecutive challenge (up to `max_cooldown`);
    * recovery - after `recover_after` clean answers in a row the interval
      shrinks by 15%, never below `min_interval`, and the strike count resets.

    A refused or challenged request says nothing about the posting, so callers
    record it per thread (`refusals()`) and the detail stage treats it as a cut,
    never as a miss.
    """

    def __init__(self, name: str, *, interval: float, min_interval: float,
                 max_interval: float, cooldown: float, max_cooldown: float,
                 recover_after: int, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep):
        self.name = name
        self._lock = threading.Lock()
        self._clock, self._sleep = clock, sleep
        self._min = max(0.0, float(min_interval))
        self._max = max(self._min, float(max_interval))
        self.interval = min(self._max, max(self._min, float(interval)))
        self._cooldown = max(1.0, float(cooldown))
        self._max_cooldown = max(self._cooldown, float(max_cooldown))
        self._recover_after = max(1, int(recover_after))
        self._next_at = 0.0
        self.closed_until = 0.0
        self.strikes = 0
        self._clean = 0
        self.challenges = 0
        self._refusals = threading.local()

    def acquire(self, *, deadline: float, stop: Optional[threading.Event] = None) -> bool:
        with self._lock:
            now = self._clock()
            if now < self.closed_until:
                return False
            slot = max(now, self._next_at)
            if slot > now and slot >= deadline:
                return False
            self._next_at = slot + self.interval
        wait = slot - self._clock()
        while wait > 0:
            if stop is not None and stop.is_set():
                return False
            self._sleep(min(wait, 0.5))
            wait = slot - self._clock()
        return True

    def note_ok(self) -> None:
        with self._lock:
            self._clean += 1
            if self._clean >= self._recover_after:
                self._clean = 0
                self.strikes = 0
                self.interval = max(self._min, self.interval * 0.85)

    def note_challenge(self) -> None:
        with self._lock:
            now = self._clock()
            self.challenges += 1
            self._clean = 0
            if now < self.closed_until:
                return  # already cooling down: one challenge wave, one strike
            self.strikes += 1
            self.interval = min(self._max, max(self.interval, self._min) * 2)
            pause = min(self._max_cooldown, self._cooldown * (2 ** (self.strikes - 1)))
            self.closed_until = now + pause
            self._next_at = max(self._next_at, self.closed_until)
        logger.warning("ingest %s: challenged, pausing %.0fs, interval now %.2fs (strike %d)",
                       self.name, pause, self.interval, self.strikes)

    def note_refused(self) -> None:
        self._refusals.count = getattr(self._refusals, "count", 0) + 1

    def refusals(self) -> int:
        """Requests this gate refused or saw challenged, on the calling thread."""
        return getattr(self._refusals, "count", 0)


WORKDAY_GATE = VendorGate(
    "workday", interval=WORKDAY_INTERVAL, min_interval=WORKDAY_MIN_INTERVAL,
    max_interval=WORKDAY_MAX_INTERVAL, cooldown=WORKDAY_COOLDOWN_SECONDS,
    max_cooldown=WORKDAY_MAX_COOLDOWN_SECONDS, recover_after=WORKDAY_RECOVER_AFTER)


def reset_workday_gate() -> VendorGate:
    """A fresh gate (and cookie jars) from the module settings (tests; a
    process restart does the same in production)."""
    global WORKDAY_GATE
    WORKDAY_COOKIES.clear()
    WORKDAY_ROBOTS.clear()
    WORKDAY_GATE = VendorGate(
        "workday", interval=WORKDAY_INTERVAL, min_interval=WORKDAY_MIN_INTERVAL,
        max_interval=WORKDAY_MAX_INTERVAL, cooldown=WORKDAY_COOLDOWN_SECONDS,
        max_cooldown=WORKDAY_MAX_COOLDOWN_SECONDS, recover_after=WORKDAY_RECOVER_AFTER)
    return WORKDAY_GATE


class HostCookies:
    """One cookie jar per host, shared by every thread of the process.

    Cloudflare's bot management sets `__cf_bm` (and similar) on its first
    answer and expects a well-behaved client to send it back. `requests.post`
    without a session drops every cookie, so each request arrived as a brand
    new visitor. Keeping the jar is ordinary HTTP client behaviour: we send
    back exactly what the site set, nothing forged. `http.cookiejar` takes its
    own lock, and expired cookies are not sent."""

    MAX_HOSTS = 5000

    def __init__(self):
        self._lock = threading.Lock()
        self._jars: Dict[str, Any] = {}

    def jar(self, host: str):
        from requests.cookies import RequestsCookieJar

        with self._lock:
            jar = self._jars.get(host)
            if jar is None:
                if len(self._jars) >= self.MAX_HOSTS:
                    self._jars.clear()
                jar = self._jars[host] = RequestsCookieJar()
            return jar

    def remember(self, host: str, resp: Any) -> None:
        cookies = getattr(resp, "cookies", None)
        if not cookies:
            return
        try:
            self.jar(host).update(cookies)
        except Exception:
            pass

    def clear(self) -> None:
        with self._lock:
            self._jars.clear()


WORKDAY_COOKIES = HostCookies()


class RobotsCache:
    """Each host's robots.txt, fetched once a day and asked before every
    request to that host (Workday, behind its bot wall, since 2026-11-17).

    Our public crawler page says the crawler obeys robots.txt, and Cloudflare's
    Verified Bots programme requires it, so it must be TRUE for every request,
    not only when a careers source is first verified. Workday's robots.txt
    allows `/<site>/` and does not mention `/wday/cxs/`, so today this costs one
    request per tenant a day and refuses nothing - until an employer changes it.

    Answers, the usual way crawlers read them: a 200 is parsed; 404/410 and
    other 4xx mean "no rules"; a 429, a challenge, a 5xx or a network error mean
    "cannot tell yet", and the request is NOT sent (asked again in 10 minutes).
    Off when JOB_INGEST_WORKDAY_ROBOTS=0 (the test suite)."""

    TTL_SECONDS = 24 * 3600
    RETRY_SECONDS = 600
    AGENT = web_bot_auth.BOT_TOKEN

    def __init__(self, clock: Callable[[], float] = time.time):
        self._lock = threading.Lock()
        self._host_locks: Dict[str, threading.Lock] = {}
        self._entries: Dict[str, Tuple[Any, float]] = {}   # host -> (parser|"allow"|None, until)
        self._clock = clock

    @staticmethod
    def enabled() -> bool:
        return str(os.getenv("JOB_INGEST_WORKDAY_ROBOTS", "1")).strip() != "0"

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def allows(self, url: str, *, gate: Optional["VendorGate"], deadline: float,
               stop: Optional[threading.Event] = None) -> bool:
        if not self.enabled():
            return True
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not host:
            return False
        rules = self._rules(host, gate=gate, deadline=deadline, stop=stop)
        if rules is None:
            return False
        if rules == "allow":
            return True
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        return web_bot_auth.robots_allows(rules, path)

    def _rules(self, host: str, *, gate, deadline, stop):
        now = self._clock()
        with self._lock:
            hit = self._entries.get(host)
            if hit and hit[1] > now:
                return hit[0]
            host_lock = self._host_locks.setdefault(host, threading.Lock())
        with host_lock:                         # one fetch per host at a time
            with self._lock:
                hit = self._entries.get(host)
                if hit and hit[1] > self._clock():
                    return hit[0]
            rules, ttl = self._fetch(host, gate=gate, deadline=deadline, stop=stop)
            with self._lock:
                self._entries[host] = (rules, self._clock() + ttl)
            return rules

    def _fetch(self, host: str, *, gate, deadline, stop):
        import requests
        from urllib.robotparser import RobotFileParser

        if gate is not None and not gate.acquire(deadline=deadline, stop=stop):
            return None, 0.0                    # no slot: ask again next request
        url = f"https://{host}/robots.txt"
        headers = web_bot_auth.bot_headers(url, {"Accept": "text/plain,*/*"})
        try:
            resp = requests.get(url, headers=headers, timeout=10,
                                cookies=WORKDAY_COOKIES.jar(host))
        except Exception:
            return None, self.RETRY_SECONDS
        WORKDAY_COOKIES.remember(host, resp)
        if _is_challenge(resp):
            if gate is not None:
                gate.note_challenge()
            return None, self.RETRY_SECONDS
        code = getattr(resp, "status_code", 0)
        if code == 200:
            if gate is not None:
                gate.note_ok()
            parser = RobotFileParser()
            parser.parse(str(getattr(resp, "text", "") or "").splitlines())
            return parser, self.TTL_SECONDS
        if 400 <= code < 500:
            return "allow", self.TTL_SECONDS
        return None, self.RETRY_SECONDS


WORKDAY_ROBOTS = RobotsCache()


def _vendor_gate_for(host: str) -> Optional[VendorGate]:
    return WORKDAY_GATE if str(host or "").endswith(".myworkdayjobs.com") else None


def _web_bot_auth_headers(url: str) -> Dict[str, str]:
    """Signature headers for `url`, or nothing (off, unconfigured, or the
    signer failed - a request is never blocked on its signature)."""
    try:
        return web_bot_auth.sign_request_headers(url) if web_bot_auth.should_sign(url) else {}
    except Exception as exc:
        logger.warning("ingest: web bot auth signing failed (%s)", type(exc).__name__)
        return {}


def _is_challenge(resp: Any) -> bool:
    """A bot wall's answer: 429, or any status Cloudflare marks as mitigated."""
    if getattr(resp, "status_code", None) == 429:
        return True
    headers = getattr(resp, "headers", None) or {}
    try:
        return bool(headers.get("cf-mitigated"))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# Per-host rate limiting + circuit breaking
# ---------------------------------------------------------------------------

class HostPolicy:
    """Per-host spacing and a per-host circuit breaker, scoped to ONE run.

    Deliberately in-process and per-run rather than in Mongo: a shard is a
    single Lambda invocation, so a run-scoped breaker is the whole blast radius,
    and a shared breaker would need a write per request. Cross-run failure
    memory is `job_source_state.next_attempt_at` (`inv.record_failure`), which
    is the durable half of the same idea.
    """

    def __init__(self, *, min_interval: float = HOST_MIN_INTERVAL,
                 jitter: float = HOST_JITTER,
                 failure_threshold: int = HOST_FAILURE_THRESHOLD):
        self._lock = threading.Lock()
        self._next_at: Dict[str, float] = {}
        self._failures: Dict[str, int] = defaultdict(int)
        self._min_interval = max(0.0, float(min_interval))
        self._jitter = max(0.0, float(jitter))
        self._threshold = max(1, int(failure_threshold))
        self.tripped: set = set()

    @staticmethod
    def host_of(url: str) -> str:
        try:
            return (urlparse(str(url or "")).hostname or "").lower()
        except Exception:
            return ""

    def is_open(self, host: str) -> bool:
        with self._lock:
            return host in self.tripped

    def acquire(self, host: str, *, deadline: float,
                stop: Optional[threading.Event] = None) -> bool:
        """Reserve the next slot for `host`. False means "do not call this host"
        (circuit open, out of budget, or asked to stop)."""
        if not host:
            return False
        now = time.monotonic()
        with self._lock:
            if host in self.tripped:
                return False
            earliest = max(now, self._next_at.get(host, 0.0))
            # Jitter prevents 20 Greenhouse companies in one shard from
            # marching in lockstep and looking like a burst.
            wait_until = earliest + self._min_interval
            if self._jitter:
                wait_until += random.uniform(0.0, self._jitter)
            self._next_at[host] = wait_until
        delay = earliest - now
        if delay <= 0:
            return True
        if earliest >= deadline:
            return False
        end = time.monotonic() + delay
        while time.monotonic() < end:
            if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
                return False
            # Clamped: `end` can pass between the check above and this read,
            # and a negative sleep raises ValueError and fails the member.
            time.sleep(min(0.05, max(0.0, end - time.monotonic())))
        return True

    def note_success(self, host: str) -> None:
        with self._lock:
            self._failures.pop(host, None)

    def note_failure(self, host: str) -> bool:
        """Returns True when this failure tripped the breaker."""
        with self._lock:
            self._failures[host] += 1
            if self._failures[host] >= self._threshold and host not in self.tripped:
                self.tripped.add(host)
                return True
        return False


def http_get_json(source: str, url: str, policy: HostPolicy, *,
                  deadline: float, stop: Optional[threading.Event] = None,
                  timeout: float = REQUEST_TIMEOUT,
                  method: str = "GET",
                  json_body: Optional[Dict[str, Any]] = None,
                  extra_headers: Optional[Dict[str, str]] = None) -> Optional[Any]:
    """One guarded outbound request with jittered retry.

    Returns the decoded JSON, or None for "give up on this URL" (blocked host,
    circuit open, out of budget, exhausted retries). Never raises for a network
    condition: a partial shard beats a failed shard, and the shard-level failure
    signal is recorded separately.
    """
    import requests

    assert_outbound_url(source, url)
    host = HostPolicy.host_of(url)
    gate = _vendor_gate_for(host)
    attempts = max(1, int(RETRY_ATTEMPTS))
    for attempt in range(attempts):
        if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
            return None
        if gate is not None and not WORKDAY_ROBOTS.allows(url, gate=gate, deadline=deadline,
                                                          stop=stop):
            # robots.txt disallows it, or could not be read yet: not sent, and
            # (like a gate refusal) never a miss against the posting.
            gate.note_refused()
            return None
        if gate is not None and not gate.acquire(deadline=deadline, stop=stop):
            gate.note_refused()
            return None
        if not policy.acquire(host, deadline=deadline, stop=stop):
            return None
        # Clamp the socket timeout to the REMAINING budget. This is what stops a
        # task from outliving the run and thawing into the next invocation on a
        # warm container.
        remaining = deadline - time.monotonic()
        if remaining <= 0.5:
            return None
        eff_timeout = max(0.5, min(float(timeout), remaining))
        # Every request names the crawler and, once Web Bot Auth is on, is
        # signed, whatever the host: Cloudflare's review asked for "every
        # request", not the ones behind a wall we know about.
        headers = dict(_HTTP_HEADERS, **(extra_headers or {}))
        headers.update(_web_bot_auth_headers(url))
        send: Dict[str, Any] = {"headers": headers, "timeout": eff_timeout}
        if gate is not None:
            # Behind a bot wall: send back the cookies the site set.
            send["cookies"] = WORKDAY_COOKIES.jar(host)
        try:
            if method == "POST":
                resp = requests.post(url, json=json_body or {}, **send)
            else:
                resp = requests.get(url, **send)
        except Exception as exc:  # requests.RequestException and friends
            policy.note_failure(host)
            logger.debug("ingest %s: network error on %s (%s)", source, host,
                         type(exc).__name__)
        else:
            _note_http_status(resp.status_code)
            if gate is not None:
                WORKDAY_COOKIES.remember(host, resp)
            if gate is not None and _is_challenge(resp):
                # Never retry into a bot wall: every retry deepens it.
                gate.note_challenge()
                gate.note_refused()
                return None
            if resp.status_code == 200:
                if gate is not None:
                    gate.note_ok()
                policy.note_success(host)
                try:
                    return resp.json()
                except ValueError:
                    return None
            # 4xx other than 429 is a permanent answer for this URL: the board
            # is gone or gated. Do not burn retries or trip the host breaker on
            # one dead company.
            if 400 <= resp.status_code < 500 and resp.status_code != 429:
                return None
            policy.note_failure(host)
        if attempt + 1 < attempts:
            backoff = RETRY_BASE_SECONDS * (2 ** attempt)
            backoff += random.uniform(0.0, RETRY_BASE_SECONDS)
            if time.monotonic() + backoff >= deadline:
                return None
            time.sleep(backoff)
    return None


#: HTTP statuses the CURRENT thread's requests got back, so a detail fetch can
#: tell "the page is gone" (404/410) from every other way of finding nothing.
#: `_fetch_timed` resets it before each fetch; nothing else reads it.
_HTTP_STATUSES = threading.local()


def _note_http_status(code: Any) -> None:
    codes = getattr(_HTTP_STATUSES, "codes", None)
    if codes is not None and isinstance(code, int):
        codes.append(code)


#: Only these say the posting itself is gone. 403/429/5xx, timeouts and bot
#: challenges are the site refusing US, never evidence about the job.
GONE_STATUSES = frozenset({404, 410})
#: A job is closed on its page's word only after TWO "gone" answers this far
#: apart, with no other answer between them: one 404 can be a deploy, a CDN
#: hiccup or a renumbered URL.
GONE_CONFIRM_HOURS = _env_float("JOB_INGEST_GONE_CONFIRM_HOURS", 20.0)


_HTTP_HEADERS = {
    "User-Agent": web_bot_auth.USER_AGENT,
    "Accept": "application/json",
    "Content-Type": "application/json",
}

# A public apply page is HTML and often bot-sensitive, so the probe does not
# claim to want JSON and does not send a JSON content type.
_PROBE_HEADERS = {
    "User-Agent": web_bot_auth.USER_AGENT,
    "Accept": "text/html,application/xhtml+xml",
}


def http_probe_status(source: str, url: str, policy: HostPolicy, *,
                      deadline: float, stop: Optional[threading.Event] = None,
                      timeout: float = REQUEST_TIMEOUT) -> Optional[int]:
    """HTTP status of one apply URL, or None for "could not find out".

    HEAD, not GET: the question is only whether the page still exists, and a
    HEAD costs the employer a fraction of a page render. Some ATSs answer HEAD
    with 405, in which case we retry once with GET and read the status only -
    the body is never downloaded into memory beyond the stream header.

    None is returned for every inconclusive condition (blocked host, circuit
    open, out of budget, timeout, network error). The caller must treat None as
    "no information", never as dead - which is the whole reason this returns an
    Optional instead of a bool.
    """
    assert_probe_url(source, url)
    host = HostPolicy.host_of(url)
    if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
        return None
    if not policy.acquire(host, deadline=deadline, stop=stop):
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0.5:
        return None
    eff_timeout = max(0.5, min(float(timeout), remaining))
    # Redirects are followed by `jd_fetcher.safe_status`, never by `requests`:
    # every hop is SSRF-checked BEFORE it is requested and the connection goes
    # to the address that check validated (no DNS rebinding window). This used
    # to be `allow_redirects=True`, so a 302 from any probe host to
    # 169.254.169.254 or an RFC1918 address was fetched unchecked. A refused
    # hop returns None, which this function already means "no information".
    from services.jd_fetcher import safe_status
    try:
        status = safe_status("HEAD", url, timeout=eff_timeout, headers=_PROBE_HEADERS)
        if status in (405, 501):
            status = safe_status("GET", url, timeout=eff_timeout, headers=_PROBE_HEADERS)
    except Exception as exc:
        policy.note_failure(host)
        logger.debug("probe %s: network error on %s (%s)", source, host,
                     type(exc).__name__)
        return None
    if status is None:
        return None
    policy.note_success(host)
    return int(status)


# ---------------------------------------------------------------------------
# Bounded worker pool with REAL backpressure
# ---------------------------------------------------------------------------

class _Deadline(Exception):
    """Raised inside a task that started after the budget was already gone."""


def run_bounded(
    fn: Callable[[Any], Any],
    items: Iterable[Any],
    *,
    max_workers: int,
    deadline: float,
    stop: Optional[threading.Event] = None,
) -> List[Tuple[Any, Any, Optional[str]]]:
    """Run `fn` over `items` with at most `max_workers` concurrent calls.

    Returns [(item, result, error_or_None)] for every item that produced an
    outcome. Items never submitted (budget gone) are simply absent - a partial
    shard is a valid, resumable outcome under ADR-003.

    Three properties this has and the old guest fan-out did not:

    1. The submit window is bounded (`max_workers * 2` futures outstanding), so
       the executor's internal queue cannot grow to thousands of pending tasks.
       That IS the backpressure: we stop reading the registry when workers are
       busy.
    2. The executor is NEVER used as a context manager. `ThreadPoolExecutor
       .__exit__` is `shutdown(wait=True)`, which is precisely why
       `guest_service.py:1159-1194`'s `shutdown(wait=False, cancel_futures=True)`
       did nothing: the inner `with` blocks joined every thread anyway.
    3. Every task's first statement is a cooperative stop/deadline check, and
       every request timeout inside a task is clamped to the remaining budget,
       so tasks that already started still terminate promptly.
    """
    pool_items = list(items)
    results: List[Tuple[Any, Any, Optional[str]]] = []
    if not pool_items:
        return results

    # `stop` is a READ-ONLY external cancel signal owned by the caller (a shard
    # run reuses one event across its listing and detail phases). Teardown must
    # therefore fire an INTERNAL event: setting the caller's event here would
    # cancel the caller's next phase before it started.
    local_stop = threading.Event()

    def _cancelled() -> bool:
        return local_stop.is_set() or (stop is not None and stop.is_set())

    workers = max(1, min(int(max_workers), len(pool_items)))
    window = workers * 2

    def _task(item: Any) -> Any:
        if _cancelled() or time.monotonic() >= deadline:
            raise _Deadline()
        return fn(item)

    executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="jobingest")
    inflight: Dict[Any, Any] = {}
    iterator = iter(pool_items)
    exhausted = False
    try:
        while True:
            while (not exhausted and len(inflight) < window
                   and not _cancelled() and time.monotonic() < deadline):
                try:
                    item = next(iterator)
                except StopIteration:
                    exhausted = True
                    break
                inflight[executor.submit(_task, item)] = item
            if not inflight:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0 or _cancelled():
                break
            done, _pending = futures_wait(set(inflight), timeout=min(remaining, 1.0),
                                          return_when=FIRST_COMPLETED)
            for future in done:
                item = inflight.pop(future)
                try:
                    results.append((item, future.result(), None))
                except _Deadline:
                    results.append((item, None, "deadline"))
                except Exception as exc:
                    results.append((item, None, f"{type(exc).__name__}: {exc}"))
            if exhausted and not inflight:
                break
    finally:
        local_stop.set()
        for future in list(inflight):
            future.cancel()
        # Give already-RUNNING tasks a bounded chance to notice `local_stop`
        # and exit before we walk away from them. `shutdown(wait=False)` alone
        # was right for Lambda, where the container freezes moments later and
        # takes the threads with it. A long-lived process has no such reaper:
        # every shard run leaks its still-running tasks, and at 16 shards x 4
        # sources x 96 ticks a day those threads and sockets accumulate. The
        # wait is bounded (tasks already clamp each request to the remaining
        # budget) so this can delay a shard by at most TEARDOWN_DRAIN_SECONDS,
        # never block it.
        if inflight and TEARDOWN_DRAIN_SECONDS > 0:
            try:
                futures_wait(set(inflight), timeout=TEARDOWN_DRAIN_SECONDS)
            except Exception:  # pragma: no cover - defensive
                pass
        executor.shutdown(wait=False, cancel_futures=True)
    return results


# ---------------------------------------------------------------------------
# Listing discovery - newest first, stop at the freshness boundary
# ---------------------------------------------------------------------------

def _parse_iso(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value or "").strip()
    if not text:
        return None
    text = text.replace("Z", "+00:00")
    for candidate in (text, text[:19], text[:10]):
        try:
            parsed = datetime.fromisoformat(candidate)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


# Pay fields, by the names the six boards actually use. Deliberately a TOP-LEVEL
# lookup on a known list rather than handing the whole job dict to the parser
# and letting it hunt: that parser accepts generic range keys (`min`/`max`,
# `from`/`to`, `start`/`end`), and a job payload has unrelated fields by those
# names - `start` is a start date, not a floor - so a blind search would invent
# salaries. Absent here simply means the description fallback decides.
_PAY_KEYS = ("pay_input_ranges", "salaryRange", "salary_range", "compensation",
             "compensationTierSummary", "salary", "payRange", "pay")


def _pay_of(job: Dict[str, Any]) -> Any:
    if not isinstance(job, dict):
        return None
    for key in _PAY_KEYS:
        value = job.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def _neogov_date(raw: Any) -> Optional[datetime]:
    """NeoGov publishes MM/DD/YY. Unparseable -> None, which the caller treats
    as "skip", never as "posted today" (ADR-001)."""
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return datetime.strptime(text, "%m/%d/%y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _listing_row(member: Dict[str, Any], raw_id: Any, *, title: str, url: str,
                 posted_at: Optional[datetime], location: Any,
                 description: str = "", employment_type: str = "",
                 posted_text: str = "", detail_ref: str = "",
                 compensation: Any = None, seniority: str = "") -> Dict[str, Any]:
    """One listing hit in the shape `inv.normalize_posting` consumes.

    `cost_class` is hard-coded `free`: both registries are direct ATS boards.
    ADR-004's guest exclusion is therefore structural - this worker has no code
    path that can write a `paid` row, so nothing metered can leak onto the
    anonymous path by configuration accident.
    """
    return {
        "source": member["source"],
        "source_job_id": f"{member['member_key']}:{raw_id}",
        "employer_id": _slug(member["display_name"], 120),
        "employer_name": member["display_name"],
        "company": member["display_name"],
        "title": (title or "").strip()[:300],
        "url": url,
        "locations": location if isinstance(location, (list, tuple)) else [location],
        "description": description or "",
        "employment_type": employment_type or "",
        # Whatever shape the board used, if anything. `salary_normalizer` reads
        # SHAPES rather than one vendor's field names, so a board that renames
        # its pay field still lands here, and one that publishes nothing simply
        # yields no band rather than a zero.
        "compensation": compensation,
        "posted_at": posted_at,
        # An employer's OWN statement of the band, when the board publishes one
        # (Amazon's `is_intern` / `university_job`). `normalize_posting` prefers
        # it over classifying the title, which is the right precedence: a
        # graduate requisition titled plainly "Software Development Engineer"
        # is unclassifiable from the title and perfectly clear from the flag.
        "seniority": seniority or "",
        "posted_at_confidence": inv.CONFIDENCE_EXACT if posted_at else inv.CONFIDENCE_UNKNOWN,
        "raw_posted_text": posted_text,
        "cost_class": inv.COST_CLASS_FREE,
        "source_quality": "direct",
        # Registry provenance. Carried onto the posting so the authenticated
        # feed tabs can filter by industry / company / ATS straight off the
        # inventory instead of re-joining against the catalogs at read time.
        "industry": member.get("industry") or "other",
        "ats": member.get("ats") or ("workday" if member["source"] == SOURCE_WORKDAY else ""),
        "tenant": member.get("slug") or member.get("tenant") or member["member_key"],
        "_detail_ref": detail_ref,
        "_member_key": member["member_key"],
    }


def _list_workday(member: Dict[str, Any], *, cutoff: datetime, policy: HostPolicy,
                  deadline: float, stop: Optional[threading.Event] = None,
                  now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Page one Workday tenant newest-first, stopping at the boundary.

    No search term. The old path crossed every tenant with up to 6 terms
    (`workday_jobs_service.py:1194`), which is where 6,078 of the ~7,400
    requests came from; an empty `searchText` returns the tenant's board in
    posted-date order, which is what a freshness crawl actually wants.

    Early stop: after `WORKDAY_STALE_PAGE_TOLERANCE` CONSECUTIVE pages that
    yielded no row inside the boundary. It is deliberately not "stop at the
    first old row": the termless CXS board is ordered newest-first only within
    blocks, and the blocks are not ordered against each other, so an old row
    says nothing about the rows below it. See `ats_providers.workday` for the
    live measurement - the first-old-row rule took Cisco from 336 fresh
    postings to 18.

    This is the FALLBACK path (`JOB_INGEST_USE_PROVIDERS=0`). It must apply the
    same rule as `WorkdayProvider.list_jobs` or flipping that flag silently
    changes how much of every large employer's board reaches the inventory.
    """
    from services.workday_cxs_fetcher import _approx_iso_from_relative

    now = now or _utcnow()
    tenant, host, site = member["tenant"], member["wd_host"], member["site"]
    base = f"https://{tenant}.{host}.myworkdayjobs.com"
    url = f"{base}/wday/cxs/{tenant}/{site}/jobs"
    rows: List[Dict[str, Any]] = []

    max_pages = max(1, WORKDAY_MAX_LISTING_PAGES)
    tolerance = max(0, WORKDAY_STALE_PAGE_TOLERANCE)
    stale_streak = 0
    truncated = True   # cleared by whichever branch proves the board is done
    for page in range(max_pages):
        body = {
            "searchText": "",
            "locations": [],
            "appliedFacets": {},
            "limit": LISTING_PAGE_SIZE,
            "offset": page * LISTING_PAGE_SIZE,
        }
        data = http_get_json(SOURCE_WORKDAY, url, policy, deadline=deadline,
                             stop=stop, method="POST", json_body=body)
        if not isinstance(data, dict):
            # A failed page - first or later - proves nothing about the board:
            # a 429 or a Cloudflare challenge on page one used to count as an
            # empty, COMPLETE listing, which let `_close_stale_in_shard` close
            # every open posting of that employer as "not seen". An empty
            # board answers 200 with no postings (the branch below).
            truncated = True
            break
        postings = data.get("jobPostings") or []
        if not isinstance(postings, list) or not postings:
            truncated = False
            break
        page_fresh = 0
        for posting in postings:
            if not isinstance(posting, dict):
                continue
            title = (posting.get("title") or "").strip()
            if not title:
                continue
            posted_text = (posting.get("postedOn") or "").strip()
            posted_at = _parse_iso(_approx_iso_from_relative(posted_text, now=now))
            if posted_at is None:
                # ADR-001: an unknown date is never promoted to "today". The row
                # is skipped, and - importantly - it does NOT count as crossing
                # the boundary, since we cannot tell where it sits.
                continue
            if posted_at < cutoff:
                continue
            page_fresh += 1
            path = (posting.get("externalPath") or "").lstrip("/")
            req_id = (posting.get("bulletFields") or [None])[0] or path
            if not req_id:
                continue
            rows.append(_listing_row(
                member, req_id,
                title=title,
                url=f"{base}/{site}/{path}" if path else base,
                posted_at=posted_at,
                location=(posting.get("locationsText") or "").strip(),
                employment_type=(posting.get("timeType") or "").strip(),
                posted_text=posted_text,
                detail_ref=path,
            ))
        if len(postings) < LISTING_PAGE_SIZE:
            truncated = False
            break
        if page_fresh:
            stale_streak = 0
        else:
            stale_streak += 1
            if stale_streak > tolerance:
                truncated = False
                break
    member["_listing_truncated"] = truncated
    return rows


def _list_career(member: Dict[str, Any], *, cutoff: datetime, policy: HostPolicy,
                 deadline: float, stop: Optional[threading.Event] = None,
                 now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """List one career-page company.

    These boards return the WHOLE board in a single unpaged call, so "stop at
    the boundary" is applied to the rows rather than to paging: everything older
    than the cutoff is dropped here, before any detail request is considered.
    That is where the cost is on this source - the listing call is one request
    per company either way, but the detail calls are per JOB.

    One unpaged call also means the result is a COMPLETE census of the board
    whenever it succeeds, which is what lets `_close_stale_in_shard` act on
    these members.
    """
    from services.ats_providers.util import greenhouse_text

    ats, slug = member["ats"], member["slug"]
    member["_listing_truncated"] = True
    rows: List[Dict[str, Any]] = []

    def board_rows(data, field=None):
        # An unavailable response (including a refused request) is not an
        # empty board. Only the vendor's explicit array can prove absence.
        if field:
            data = data.get(field) if isinstance(data, dict) else None
        if not isinstance(data, list):
            return []
        keys = {"neogov": ("ID",), "workable": ("shortcode", "id")}.get(ats, ("id",))
        valid = [item for item in data if isinstance(item, dict)
                 and any(item.get(key) is not None and str(item[key]).strip() for key in keys)]
        member["_listing_truncated"] = len(valid) != len(data)
        return valid

    # A DEEP run (listing back past the 7-day window to find older early-career
    # roles) asks Greenhouse for the bodies too: still one request per board,
    # and most entry roles are entry-level only in their stated years.
    deep = bool(now) and cutoff < (now or _utcnow()) - timedelta(days=FRESHNESS_BOUNDARY_DAYS + 1)
    if ats == "greenhouse":
        url = ("https://boards-api.greenhouse.io/v1/boards/"
               f"{slug}/jobs?content={'true' if deep else 'false'}")
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        for job in board_rows(data, "jobs"):
            # first_published ONLY. ADR-001 removed the updated_at fallback:
            # Greenhouse is 686 of 1309 companies, so re-dating an edited req as
            # "posted today" was the single largest source of fake freshness.
            posted_at = _parse_iso(job.get("first_published"))
            if posted_at is None or posted_at < cutoff:
                continue
            rows.append(_listing_row(
                member, job.get("id"), title=job.get("title") or "",
                url=job.get("absolute_url") or "", posted_at=posted_at,
                location=((job.get("location") or {}).get("name")) or "",
                compensation=_pay_of(job),
                **({"description": greenhouse_text(job.get("content") or "")[:15000]}
                   if deep and job.get("content") else {})))

    elif ats == "lever":
        url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        for job in board_rows(data):
            posted_at = _epoch_ms(job.get("createdAt"))
            if posted_at is None or posted_at < cutoff:
                continue
            rows.append(_listing_row(
                member, job.get("id"), title=job.get("text") or "",
                url=job.get("hostedUrl") or "", posted_at=posted_at,
                location=(job.get("categories") or {}).get("location") or "",
                # Lever ships the body in the listing, so this source needs no
                # detail request at all - but it is spread across four fields.
                description=_lever_body(job), compensation=_pay_of(job)))

    elif ats == "ashby":
        url = f"https://api.ashbyhq.com/posting-api/job-board/{slug}"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        for job in board_rows(data, "jobs"):
            if job.get("isListed") is False:
                continue
            posted_at = _parse_iso(job.get("publishedAt") or job.get("publishedDate"))
            if posted_at is None or posted_at < cutoff:
                continue
            rows.append(_listing_row(
                member, job.get("id"), title=job.get("title") or "",
                url=job.get("jobUrl") or "", posted_at=posted_at,
                location=job.get("location") or "",
                employment_type=str(job.get("employmentType") or ""),
                description=str(job.get("descriptionPlain") or ""),
                compensation=_pay_of(job)))

    elif ats == "smartrecruiters":
        url = (f"https://api.smartrecruiters.com/v1/companies/{slug}/postings"
               f"?limit=100&offset=0")
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        for job in board_rows(data, "content"):
            posted_at = _parse_iso(job.get("releasedDate") or job.get("createdOn"))
            if posted_at is None or posted_at < cutoff:
                continue
            loc = job.get("location") or {}
            # `ref` is a URL string in the live API; it was a dict in an older
            # one. Accept both rather than assuming, because the failure mode of
            # assuming is an exception that discards the WHOLE employer.
            ref = job.get("ref")
            ref_url = ref.get("jobAd") if isinstance(ref, dict) else ref
            rows.append(_listing_row(
                member, job.get("id"), title=job.get("name") or "",
                url=str(ref_url or ""), posted_at=posted_at,
                location=", ".join(str(loc.get(k) or "") for k in ("city", "region", "country")),
                detail_ref=str(job.get("id") or ""), compensation=_pay_of(job)))

    elif ats == "neogov":
        # POST, and the XHR header is required - a GET or a bare POST 404s.
        # `http_get_json` already speaks POST because Workday CXS needs it.
        url = f"https://www.governmentjobs.com/careers/{slug}/home/loadJobsOnMaps"
        # Measured: the body format is irrelevant (JSON or form both work) but
        # WITHOUT this header the endpoint returns 404, which reads as "no such
        # agency" rather than "you asked wrong".
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop,
                             method="POST", json_body={},
                             extra_headers={"X-Requested-With": "XMLHttpRequest"})
        for job in board_rows(data, "jobList"):
            posted_at = _neogov_date(job.get("PostingDate"))
            if posted_at is None or posted_at < cutoff:
                continue
            job_id = job.get("ID")
            # `Classification` is the human title; `JobTitle` is a URL slug.
            title = str(job.get("Classification") or "").strip()
            if not job_id or not title:
                continue
            rows.append(_listing_row(
                member, job_id, title=title,
                url=f"https://www.governmentjobs.com/careers/{slug}/jobs/{job_id}",
                posted_at=posted_at,
                location=str(job.get("Location") or ""),
                employment_type=str(job.get("JobType") or ""),
                description=str(job.get("FullDescription") or ""),
                compensation=job.get("SalaryInfo")))

    elif ats == "workable":
        from services.ats_providers.boards import workable_widget_jobs
        url = f"https://apply.workable.com/api/v1/widget/accounts/{slug}?details=true"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        widget_rows = board_rows(data, "jobs")
        for job in workable_widget_jobs(widget_rows):
            posted_at = _parse_iso(job.get("published_on") or job.get("created_at"))
            if posted_at is None or posted_at < cutoff:
                continue
            shortcode = str(job.get("shortcode") or "")
            from services.career_pages_service import _html_to_text
            rows.append(_listing_row(
                member, shortcode or job.get("id"), title=job.get("title") or "",
                url=job.get("url") or "", posted_at=posted_at,
                location=job["_widget_locations"],
                # `details=true` above inlines the body; it used to be dropped
                # here and fetched again, one throttled request per posting.
                description=_html_to_text(str(job.get("description") or ""))[:15000],
                detail_ref=shortcode))

    elif ats == "recruitee":
        url = f"https://{slug}.recruitee.com/api/offers/"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline, stop=stop)
        for job in board_rows(data, "offers"):
            posted_at = _parse_iso(job.get("published_at") or job.get("created_at"))
            if posted_at is None or posted_at < cutoff:
                continue
            rows.append(_listing_row(
                member, job.get("id"), title=job.get("title") or "",
                url=job.get("careers_url") or job.get("careers_apply_url") or "",
                posted_at=posted_at,
                location=", ".join(str(job.get(k) or "") for k in ("city", "state_code", "country")),
                description=str(job.get("description") or "")))

    # Newest-first ordering is asserted on OUR side for this source, because the
    # boards do not promise it. The detail budget is spent top-down, so the
    # freshest jobs get bodies first when a shard runs out of budget.
    rows.sort(key=lambda r: r["posted_at"] or cutoff, reverse=True)
    return rows


def _lever_body(job: Dict[str, Any]) -> str:
    """Assemble a Lever posting's full text from the four fields it spans.

    `descriptionPlain` alone is wrong twice over. It is EMPTY on a large share
    of real postings (7 of 17 on the first board checked), and even when
    present it holds only the intro blurb: the actual requirements live in
    `lists`, the structured "What You'll Do" / "What You'll Bring" sections,
    with `additionalPlain` carrying benefits and EEO text.

    Reading only `descriptionPlain` therefore stored ~60% of Lever postings
    with no body at all. Those rows extract no requirements, so they cannot be
    scored, cannot be classified beyond their title, and are excluded from
    results by the job-evidence gate - they occupy the inventory while being
    unservable.

    `lists[].content` is HTML, so it goes through the same text extractor the
    detail path uses. Section headings are kept: "What You'll Bring" is a
    strong signal for the required-vs-preferred split in
    `fit_score._split_sections`.
    """
    from services.career_pages_service import _html_to_text

    parts: List[str] = []
    for key in ("openingPlain", "descriptionPlain"):
        value = str(job.get(key) or "").strip()
        if value:
            parts.append(value)
    if not parts:
        # Some boards populate only the body variant.
        body = str(job.get("descriptionBodyPlain") or "").strip()
        if body:
            parts.append(body)

    for section in (job.get("lists") or []):
        if not isinstance(section, dict):
            continue
        heading = str(section.get("text") or "").strip()
        content = _html_to_text(str(section.get("content") or "")).strip()
        if heading and content:
            parts.append(f"{heading}\n{content}")
        elif content:
            parts.append(content)

    extra = str(job.get("additionalPlain") or "").strip()
    if extra:
        parts.append(extra)
    return "\n\n".join(parts)


def _epoch_ms(value: Any) -> Optional[datetime]:
    try:
        ms = int(value)
    except (TypeError, ValueError):
        return None
    if ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


# Vendors whose listing already has a battle-tested path in this file.
# Routing those through providers would change live Workday/Greenhouse
# behaviour without rewriting the ingest tests — G8 forbids that. New
# vendors (oracle_orc, icims, jobvite, bamboohr, taleo) have NO legacy
# path, so they MUST go through the provider or they ingest nothing.
#: Vendors pinned to the pre-ADR-004 `_list_workday` / `_list_career` fetchers.
#:
#: The pin exists to protect sources that were already live (G8: no regression),
#: NOT as a statement that the legacy path is better. SmartRecruiters was
#: removed from it on 2026-08-19 because the protection had inverted: its legacy
#: branch crashed on every member with
#:
#:     AttributeError: 'str' object has no attribute 'get'
#:
#: because `posting["ref"]` is a URL STRING in the live API and the code called
#: `.get("jobAd")` on it. One exception per member meant all 116 SmartRecruiters
#: employers produced zero postings — AbbVie alone publishes 1,728 — while a
#: provider verified against the live API sat unused behind this set.
_LEGACY_LISTING_VENDORS = frozenset({
    "workday", "greenhouse", "lever", "ashby",
    "workable", "recruitee", "neogov",
})

#: Vendors whose `site` names a REGION ("eu"). The legacy listing and detail
#: paths below hard-code each vendor's US API host and ignore `site`, so an EU
#: Greenhouse or Lever member sent down them would silently query the US region
#: - reading nothing, or somebody else's board, as this employer's. A regional
#: member therefore always goes through its provider, and never falls back.
_REGIONAL_VENDORS = frozenset({"greenhouse", "lever"})


def _is_regional_member(member: Dict[str, Any]) -> bool:
    return (_vendor_of(member) in _REGIONAL_VENDORS
            and bool(str(member.get("site") or "").strip()))


def _uses_legacy_listing(member: Dict[str, Any]) -> bool:
    return (_vendor_of(member) in _LEGACY_LISTING_VENDORS
            and not _is_regional_member(member))


def _endpoint_from_member(member: Dict[str, Any]):
    from services.ats_providers.base import Endpoint

    vendor = _vendor_of(member)
    extra = dict(member.get("extra") or {})
    if vendor == "workday" and not extra.get("wd_host"):
        extra["wd_host"] = member.get("wd_host") or "wd1"
    return Endpoint(
        vendor=vendor,
        tenant=str(member.get("tenant") or member.get("slug") or ""),
        site=str(member.get("site") or ""),
        host=str(member.get("host") or "").strip().lower(),
        display_name=str(member.get("display_name") or ""),
        industry=str(member.get("industry") or "other"),
        extra=extra,
    )


def _recording(fetcher: Any) -> Any:
    """A provider fetcher that also notes its HTTP status (`_note_http_status`)."""
    if fetcher is None:
        return None

    def call(*args: Any, **kwargs: Any) -> Any:
        out = fetcher(*args, **kwargs)
        if isinstance(out, tuple) and out:
            _note_http_status(out[0])
        return out
    return call


def _provider_fetch_context(member: Dict[str, Any], *, cutoff: datetime,
                            deadline: float, stop: Optional[threading.Event],
                            session: Any = None):
    """A FetchContext whose guard is THIS worker's SSRF allowlist.

    Providers must not grow a second outbound path. The crawler's host
    allowlist + `jd_fetcher.url_is_safe` stay load-bearing; the provider
    just speaks the vendor protocol on top.
    """
    import time as _time
    from services.ats_providers.base import FetchContext
    from services.ats_providers.http import PacedSession, make_fetchers

    source = str(member.get("source") or "")
    member_deadline = min(
        deadline,
        _time.monotonic() + member_budget_seconds(_vendor_of(member)))

    # An employer's own careers page has no vendor host to allowlist, so the
    # member is pinned to ITS host instead: nothing off it is ever fetched.
    own_host = _own_site_host(member)

    def guard(_vendor: str, url: str) -> str:
        if own_host:
            return assert_own_site_url(own_host, url)
        return assert_outbound_url(source, url)

    get_json, get_text, post_json = (
        _recording(fn) for fn in make_fetchers(
            session if session is not None else PacedSession(),
            guard=guard, deadline=member_deadline, stop=stop,
            follow_redirects=member.get("host") not in _DIRECT_CAREER_HOSTS))
    cutoff_iso = cutoff.astimezone(timezone.utc).isoformat() if cutoff else None
    return FetchContext(
        get_json=get_json, get_text=get_text, post_json=post_json,
        deadline=member_deadline, stop=stop, cutoff_iso=cutoff_iso,
        logger=logger,
    )


def _location_with_stated_country(location: Any, country: Any) -> Any:
    """The location, with the country the board STATED when the place alone
    does not say.

    A provider's `country` was dropped on the way to the inventory, so a board
    that prints "San Jose" beside "United States of America" stored a bare
    city no resolver can place: of TikTok's first 1,112 postings 700 had no
    country, 265 of them San Jose and 118 Seattle, and a US-only board showed
    none of them. A location that already resolves is never touched, and a
    multi-place string is left to `normalize_location`.
    """
    place = str(location or "").strip() if isinstance(location, str) else ""
    stated = str(country or "").strip()
    if not place or not stated or ";" in place:
        return location
    try:
        parsed = inv.normalize_location(place).get("country_code")
        stated_code = inv.normalize_country(stated)
        tail = place.rsplit(",", 1)[-1].strip().upper() if "," in place else ""
        if parsed and stated_code and parsed != stated_code and tail == stated_code:
            # "City, XX" where XX IS the country the board states. IBM prints
            # "Ehningen, DE" and "Markham, CA" beside country Germany / Canada;
            # read alone, DE and CA are US state codes, so German and Canadian
            # requisitions filed as Delaware and California and filled US-only
            # boards (live, 2026-11-03). Only that exact collision is
            # overridden: "Austin, TX" beside a stated Canada stays Texas.
            return {"raw": place, "country": stated}
        if parsed:
            return location
        joined = f"{place}, {stated}"
        if inv.normalize_location(joined).get("country_code"):
            return joined
    except Exception:
        pass
    return location


def _provider_locations(job: Any) -> Any:
    """Keep explicitly separated places separated through inventory parsing.

    A display string containing three countries is still ONE location to
    normalize_locations. Providers that merge per-location copies of a req
    carry the original distinct places alongside the compatible display text.
    """
    stated = (getattr(job, "extra", None) or {}).get("locations")
    if isinstance(stated, (list, tuple)):
        places = [place.strip() for place in stated if isinstance(place, str) and place.strip()]
        if places:
            return places
    return _location_with_stated_country(
        getattr(job, "location", "") or "", getattr(job, "country", "") or "")


def _raw_job_to_listing(member: Dict[str, Any], job: Any, *,
                        cutoff: datetime) -> Optional[Dict[str, Any]]:
    posted_at = _parse_iso(getattr(job, "posted_at", "") or "")
    # Newest-first vendors (ORC) can stop paging at the boundary; HTML vendors
    # (iCIMS) cannot, so an undated row is kept rather than dropped. A dated
    # row past the cutoff is always dropped — that is ADR-001.
    if posted_at is not None and posted_at < cutoff:
        return None
    rid = str(getattr(job, "source_job_id", "") or "").strip()
    title = str(getattr(job, "title", "") or "").strip()
    if not rid or not title:
        return None
    detail = str(getattr(job, "detail_url", "") or "")
    return _listing_row(
        member, rid,
        title=title,
        url=str(getattr(job, "apply_url", "") or ""),
        posted_at=posted_at,
        location=_provider_locations(job),
        description=str(getattr(job, "description", "") or ""),
        employment_type=str(getattr(job, "employment_type", "") or ""),
        posted_text=str(getattr(job, "raw_posted_text", "") or ""),
        detail_ref=detail or rid,
        compensation=getattr(job, "compensation", None),
        seniority=str((getattr(job, "extra", None) or {}).get("seniority") or ""),
    )


def _list_via_provider(member: Dict[str, Any], *, cutoff: datetime,
                       deadline: float,
                       stop: Optional[threading.Event] = None
                       ) -> Optional[List[Dict[str, Any]]]:
    """List through the registered provider, or None to fall back.

    None means "this vendor has no provider / the registry is down" — the
    caller then uses `_list_workday` / `_list_career`. An empty list means
    the provider ran and the board is empty, which must NOT fall through
    or a working iCIMS tenant would be re-fetched by a Greenhouse URL.
    """
    registry = _ats_registry()
    if registry is None:
        return None
    vendor = _vendor_of(member)
    provider = registry.get(vendor)
    if provider is None:
        return None
    endpoint = _endpoint_from_member(member)
    if not endpoint.tenant:
        return []
    ctx = _provider_fetch_context(member, cutoff=cutoff, deadline=deadline,
                                  stop=stop)
    if vendor == "job_sitemap":
        # What each job page said, so a page is fetched once and later runs
        # list it from here (services/job_sitemap_cache.py).
        from services.job_sitemap_cache import cache_for
        ctx.options["page_cache"] = cache_for(endpoint.member_key)
    rows: List[Dict[str, Any]] = []
    # Assume truncated until the provider's generator RUNS OUT, which is the
    # only proof the board was read to its end. Breaking out below, or raising,
    # leaves it True - see `_close_stale_in_shard`.
    member["_listing_truncated"] = True
    try:
        for job in provider.list_jobs(endpoint, ctx):
            if ctx.should_stop():
                # job_sitemap finishes fetching before it yields its first row.
                # A member timeout can otherwise discard every page we just
                # read. Drain only buffered results within the shard budget.
                if (vendor != "job_sitemap" or time.monotonic() >= deadline
                        or (stop is not None and stop.is_set())):
                    break
                ctx.listing_truncated = True
            row = _raw_job_to_listing(member, job, cutoff=cutoff)
            if row is not None:
                rows.append(row)
        else:
            member["_listing_truncated"] = bool(ctx.listing_truncated)
    except Exception as exc:
        from services.ats_providers.base import ChallengeError
        if isinstance(exc, ChallengeError):
            logger.warning("ingest: %s challenged on %s (%s)",
                           vendor, endpoint.member_key, exc)
        else:
            logger.warning("ingest: provider %s failed for %s (%s: %s)",
                           vendor, endpoint.member_key, type(exc).__name__, exc)
        # Keep validated rows from pages that answered. A later page failure
        # cannot prove the board was completely read.
        member["_listing_truncated"] = True
    return rows


def _detail_via_provider(row: Dict[str, Any], member: Dict[str, Any], *,
                         deadline: float,
                         stop: Optional[threading.Event] = None,
                         session: Any = None) -> Optional[str]:
    registry = _ats_registry()
    if registry is None:
        return None
    vendor = _vendor_of(member)
    provider = registry.get(vendor)
    if provider is None or not getattr(provider, "has_detail", False):
        return None
    from services.ats_providers.base import RawJob

    endpoint = _endpoint_from_member(member)
    ctx = _provider_fetch_context(
        member, cutoff=datetime(1970, 1, 1, tzinfo=timezone.utc),
        deadline=deadline, stop=stop, session=session)
    # The posting's own id. `_detail_ref` is the provider's `detail_url`, and a
    # URL is not an id: Oracle and Taleo address the detail BY id, so handing
    # them the URL asked for a requisition called "https://..." and every such
    # fetch came back empty. A ref that is not a URL is still honoured as an id.
    ref = str(row.get("_detail_ref") or "")
    raw_id = str(row.get("source_job_id") or "").rsplit(":", 1)[-1]
    if ref and not ref.lower().startswith(("http://", "https://")):
        raw_id = ref
    job = RawJob(
        source_job_id=raw_id,
        title=str(row.get("title") or ""),
        apply_url=str(row.get("url") or ""),
        description=str(row.get("description") or ""),
        detail_url=str(row.get("_detail_ref") or ""),
    )
    try:
        detailed = provider.fetch_detail(endpoint, job, ctx)
    except Exception as exc:
        logger.debug("ingest: detail %s %s failed (%s)",
                     vendor, raw_id, type(exc).__name__)
        return ""
    if detailed is None:
        return ""
    _adopt_detail_date(row, detailed)
    # A location-free RMK listing can learn its place from the same detail
    # response that supplies its body. Preserve every already-listed place.
    if not any(row.get("locations") or []):
        stated_location = _provider_locations(detailed)
        if stated_location:
            row["locations"] = stated_location if isinstance(stated_location, list) else [stated_location]
    return str(detailed.description or "")[:15000]


#: Listing date texts that are only an approximation of the posting date.
_RELATIVE_POSTED_RE = re.compile(r"\b(ago|today|yesterday|\d+\s*\+|just posted|new)\b",
                                 re.IGNORECASE)


def _adopt_detail_date(row: Dict[str, Any], detailed: Any) -> None:
    """Keep an EXACT date the detail page states when the listing had none or
    only a relative one.

    This path used to keep the description and drop everything else, so a
    provider that reads a stated date from the detail - own-site pages
    ("Date Posted: December 12, 2025", AGAP Technologies), Workday's
    `startDate` behind a "Posted 30+ Days Ago" listing - changed nothing in
    production: the 2026-10-22 link scan found 33 of 84 own-site cards from
    2021 to August 2026 shown as new.
    """
    from services.ats_providers.base import DATE_EXACT
    if str(getattr(detailed, "date_confidence", "") or "") != DATE_EXACT:
        return
    stated = _parse_iso(str(getattr(detailed, "posted_at", "") or ""))
    if stated is None:
        return
    current = row.get("posted_at")
    approximate = bool(_RELATIVE_POSTED_RE.search(str(row.get("raw_posted_text") or "")))
    if current is not None and not approximate:
        return
    row["posted_at"] = stated
    row["posted_at_confidence"] = inv.CONFIDENCE_EXACT
    row["raw_posted_text"] = str(getattr(detailed, "raw_posted_text", "") or "")[:200]


def list_member(member: Dict[str, Any], *, cutoff: datetime, policy: HostPolicy,
                deadline: float, stop: Optional[threading.Event] = None,
                now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    # Every listing path sets this; the default is the SAFE one ("we did not
    # prove we read the whole board"), so a path that forgets to set it cannot
    # cause `_close_stale_in_shard` to delete live inventory.
    member["_listing_truncated"] = True
    regional = _is_regional_member(member)
    if (USE_PROVIDERS or regional) and not _uses_legacy_listing(member):
        listed = _list_via_provider(member, cutoff=cutoff, deadline=deadline,
                                    stop=stop)
        if listed is not None:
            return listed
        if regional:
            # No provider to speak the region: nothing, never the US API.
            return []
    if member.get("source") == SOURCE_WORKDAY:
        return _list_workday(member, cutoff=cutoff, policy=policy,
                             deadline=deadline, stop=stop, now=now)
    return _list_career(member, cutoff=cutoff, policy=policy,
                        deadline=deadline, stop=stop, now=now)


# ---------------------------------------------------------------------------
# Detail normalization - fetch a body at most once per changed posting
# ---------------------------------------------------------------------------

#: Listing teasers from these vendors are not JDs. A one-line ShortDescription
#: must still hit the detail endpoint. Lever/Ashby listing payloads that already
#: carry a real body are not in this set.
_TEASER_LISTING_VENDORS = frozenset({
    "workday", "oracle", "oracle_orc", "icims", "eightfold", "cornerstone", "taleo",
})
MIN_USABLE_DESCRIPTION_CHARS = 80
#: A listing description this long is a posting body whatever the vendor. Below
#: it, a board that HAS a detail route is assumed to have printed a teaser
#: (a short posting that really is whole costs DETAIL_MAX_ATTEMPTS requests).
#: Measured 2026-10-06 on the live inventory: Oracle listings carry a median of
#: 131 characters, iCIMS 532, against ~6,500 for a fetched Workday body - and
#: because 131 >= MIN_USABLE_DESCRIPTION_CHARS those teasers were being stored
#: AS the description, so 62% of Oracle and 81% of iCIMS engineering postings
#: were too thin to score and sat capped at 40 on every board.
FULL_LISTING_BODY_CHARS = 1200
#: `body_state` on a stored posting. FULL: the detail was fetched, or the
#: listing is all there is. TEASER: listing text stored while a detail fetch is
#: still owed (over budget, or it failed).
BODY_FULL = "full"
BODY_TEASER = "teaser"
#: Kept for readers of the old rule. A detail that keeps failing is no longer
#: abandoned after this many misses; it is asked again on `DETAIL_RETRY_HOURS`.
DETAIL_MAX_ATTEMPTS = 2
#: Hours until a missed detail is asked again: after the 1st miss, the 2nd, and
#: every one after that, for as long as the posting stays open. Two misses used
#: to mean "never again": on 2026-11-05 that had abandoned 2,251 open postings
#: (1,348 career-pages, 773 Workday, 130 Oracle), most of them on two boards
#: whose detail route had broken, so a fix there could never reach them.
DETAIL_RETRY_HOURS = (1, 6, 24)
#: Share of every run's detail budget kept for postings still owed a body that
#: the LISTING no longer shows (`_owed_backlog`, oldest first). Without it the
#: newest rows took the whole budget every tick (Workday deferred 90,037 fetches
#: a day), and a posting that missed its first week was never fetched at all:
#: 6,401 open Workday postings had never had one attempt, 6,799 of them older
#: than the 7 days the listing reads.
BACKLOG_DETAIL_SHARE = _env_float("JOB_INGEST_BACKLOG_SHARE", 0.2)
#: An owed posting the backlog selects but cannot fetch (no route left, or a
#: row it cannot rebuild) is moved aside this long, so it never blocks the
#: front of an oldest-first queue.
BACKLOG_DEFER_DAYS = _env_int("JOB_INGEST_BACKLOG_DEFER_DAYS", 7)
#: Owed postings one employer may have fetched in one run. A big backlog on one
#: site (Procore: 86) otherwise fills a run, and at one paced request a second
#: it cannot finish - or, unpaced, gets the box blocked by the site's CDN.
BACKLOG_PER_MEMBER = _env_int("JOB_INGEST_BACKLOG_PER_MEMBER", 10)
#: A fetch that comes back empty this close to the run's deadline was clamped
#: by it (`fetch_detail` shortens its timeouts to the remaining budget), so
#: its emptiness is the budget's, not the posting's.
DEADLINE_CUT_SECONDS = _env_float("JOB_INGEST_DEADLINE_CUT_SECONDS", 2.0)
#: Seconds one detail fetch takes when the site is not slowing us down. Only
#: used to PLAN how many fetches one pacing key can serve before the run's
#: deadline (`_plan_detail_fetches`). A low guess costs a refusal near the end
#: of the run, which is a deferral and never a miss.
DETAIL_FETCH_SECONDS = _env_float("JOB_INGEST_DETAIL_FETCH_SECONDS", 1.0)


def _detail_pacing(member: Dict[str, Any]) -> Optional[Tuple[str, float, int]]:
    """`(key, min_interval, max_concurrency)` the run's shared pacing session
    will hold this member's detail fetches to, or None when they do not go
    through it (the legacy listing vendors are paced by `HostPolicy`).

    The key is the provider's `pacing_key` when it has one - every iCIMS tenant
    shares "icims.com" - and the board otherwise, which is the host the
    session keys on."""
    if _uses_legacy_listing(member) or not (USE_PROVIDERS or _is_regional_member(member)):
        return None
    registry = _ats_registry()
    provider = registry.get(_vendor_of(member)) if registry is not None else None
    policy = getattr(provider, "policy", None)
    if policy is None or not getattr(provider, "has_detail", False):
        return None
    key = str(getattr(policy, "pacing_key", None) or f"board:{member.get('member_key')}")
    try:
        interval = max(0.0, float(getattr(policy, "min_interval", 0.0) or 0.0))
        concurrency = max(1, int(getattr(policy, "max_concurrency", 1) or 1))
    except (TypeError, ValueError):
        interval, concurrency = 0.0, 1
    return key, interval, concurrency


def _plan_detail_fetches(new_rows: List[Tuple[Dict[str, Any], Dict[str, Any]]],
                         backlog_rows: List[Tuple[Dict[str, Any], Dict[str, Any]]], *,
                         seconds_left: float):
    """Order a run's detail fetches and set aside what their pacing cannot serve.

    Returns `(ordered, new_over, backlog_over)`.

    Since one pacing session serves every detail fetch of a run (2026-11-05),
    a key paced at 2.5 s (iCIMS, all tenants) or one request a second (an
    employer's own site) can serve only so many fetches before the deadline.
    Everything past that used to be handed to the workers anyway: they sat in
    the key's queue, the queue refused them at the end, and each refusal was
    written as a failed attempt on a NEW posting - so it waited an hour, then
    six, then a day for its next try. Now the plan stops at what each key can
    serve: the rest of the new rows are DEFERRED (written from the listing,
    fetched next run, no miss), and the rest of the backlog is left untouched.

    Within a key: newest new rows first, with `BACKLOG_DETAIL_SHARE` of the
    key's capacity kept for its owed backlog. Across keys: round-robin, so the
    workers spread over sites instead of all waiting on one site's pacing.
    Members the shared session does not pace are interleaved but never capped.
    """
    groups: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    def group_of(pair):
        pacing = _detail_pacing(pair[0])
        key = pacing[0] if pacing else f"unpaced:{pair[0].get('member_key')}"
        g = groups.get(key)
        if g is None:
            cap = None
            if pacing:
                _key, interval, concurrency = pacing
                per_fetch = max(interval, DETAIL_FETCH_SECONDS / concurrency, 1e-3)
                cap = max(1, int(max(0.0, float(seconds_left)) / per_fetch))
            g = groups[key] = {"cap": cap, "new": [], "old": []}
            order.append(key)
        return g

    for pair in new_rows:
        group_of(pair)["new"].append(pair)
    for pair in backlog_rows:
        group_of(pair)["old"].append(pair)

    queues: List[List[Tuple[Dict[str, Any], Dict[str, Any]]]] = []
    new_over: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    backlog_over: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    for key in order:
        g = groups[key]
        new, old, cap = g["new"], g["old"], g["cap"]
        if cap is not None and len(new) + len(old) > cap:
            keep_old = min(len(old), int(cap * BACKLOG_DETAIL_SHARE))
            keep_new = min(len(new), cap - keep_old)
            keep_old = min(len(old), cap - keep_new)
            new_over.extend(new[keep_new:])
            backlog_over.extend(old[keep_old:])
            new, old = new[:keep_new], old[:keep_old]
        if new or old:
            queues.append(new + old)
    ordered: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    while queues:
        for queue in list(queues):
            ordered.append(queue.pop(0))
            if not queue:
                queues.remove(queue)
    return ordered, new_over, backlog_over


def detail_retry_at(misses: int, now: datetime) -> datetime:
    """When a posting whose detail has missed `misses` times is asked again."""
    hours = DETAIL_RETRY_HOURS[min(max(1, int(misses)), len(DETAIL_RETRY_HOURS)) - 1]
    return now + timedelta(hours=hours)


def _has_detail_route(row: Dict[str, Any], member: Dict[str, Any]) -> bool:
    """Is there somewhere to fetch this posting's body from?"""
    vendor = _vendor_of(member)
    if vendor not in _LEGACY_LISTING_VENDORS:
        registry = _ats_registry()
        provider = registry.get(vendor) if registry is not None else None
        if provider is not None:
            return bool(getattr(provider, "has_detail", False)
                        and (row.get("_detail_ref") or row.get("source_job_id")))
    if member.get("source") == SOURCE_WORKDAY:
        return bool(row.get("_detail_ref"))
    return member.get("ats") in _ATS_WITH_DETAIL


def _listing_description_is_complete(row: Dict[str, Any], member: Dict[str, Any]) -> bool:
    desc = str(row.get("description") or "")
    if not desc:
        return False
    if len(desc) >= FULL_LISTING_BODY_CHARS:
        return True
    # A board with a detail route keeps its posting body there. A provider
    # says so by declaring `has_detail`, and that declaration used to be
    # ignored the moment the listing printed any text at all: Paylocity's
    # fixed 110-character teaser, JPMorgan's 120-character Oracle blurb.
    if _has_detail_route(row, member):
        return False
    vendor = _vendor_of(member)
    if vendor in _TEASER_LISTING_VENDORS or member.get("source") in (
            SOURCE_WORKDAY, SOURCE_ORACLE, SOURCE_ICIMS):
        # No route: the teaser is the most there will ever be.
        return len(desc) >= MIN_USABLE_DESCRIPTION_CHARS
    return True


def _detail_revision(member: Dict[str, Any]) -> int:
    """The member's provider `detail_revision` (1 when it has none)."""
    registry = _ats_registry()
    provider = registry.get(_vendor_of(member)) if registry is not None else None
    try:
        return max(1, int(getattr(provider, "detail_revision", 1) or 1))
    except (TypeError, ValueError):
        return 1


def _owes_a_detail_fetch(existing: Dict[str, Any], row: Dict[str, Any],
                         member: Dict[str, Any], *,
                         now: Optional[datetime] = None) -> bool:
    """A stored posting whose body is only the listing teaser.

    `_listing_implies_same_content` asks "does the stored doc have a body?" and
    a teaser answers yes, so a row written from the listing was never fetched
    again - the deferral that was meant to last one tick lasted for the life of
    the posting. This is the other half of that rule: a body that is known, or
    looks, to be a teaser is still owed its detail.
    """
    if not existing or existing.get("body_state") == BODY_FULL:
        return False
    try:
        recorded_under = int(existing.get("detail_revision") or 1)
    except (TypeError, ValueError):
        recorded_under = 1
    # A miss waits out its retry window (`DETAIL_RETRY_HOURS`) instead of
    # taking a slot of every tick's budget - and is never abandoned. A route
    # since fixed (`detail_revision`) is asked at once: misses recorded under
    # the old route say nothing about the new one.
    retry_at = _aware(existing.get("detail_next_at"))
    if retry_at is not None and recorded_under >= _detail_revision(member) \
            and retry_at > (now or _utcnow()):
        return False
    if existing.get("body_state") != BODY_TEASER:
        # Written before `body_state` existed: judge it by its size.
        try:
            chars = int(existing.get("description_chars") or 0)
        except (TypeError, ValueError):
            chars = 0
        if chars >= FULL_LISTING_BODY_CHARS:
            return False
    return _needs_http_detail(row, member)


def _listing_implies_same_content(existing: Dict[str, Any], row: Dict[str, Any], *,
                                  ignore_reader: bool = False) -> bool:
    """True when the LISTING fields prove `content_hash` cannot have moved.

    `inv.compute_content_hash` digests exactly: employer_id, normalized title,
    employment_type, location keys, description body. The first four are all
    visible in the listing payload, so when they match a stored doc that already
    HAS a body, re-fetching the body could only reproduce the same hash. That is
    the whole fetch-once rule: this check is what turns ~20 detail requests per
    company into ~0 on a steady-state re-run.

    "Already has a body" is `description_chars`, NOT `description_text`. The
    body now lives in S3 and the Mongo field is empty by design, so testing the
    text would make this return False for every posting on every crawl and
    silently re-fetch the entire registry every 15 minutes.
    """
    if not existing:
        return False
    if not (existing.get("description_chars")
            or existing.get("description_text")
            or existing.get("description_ref")):
        return False
    if existing.get("status") != inv.STATUS_ACTIVE:
        return False
    if existing.get("normalization_version") != inv.NORMALIZATION_VERSION:
        return False
    # The extractor contract counts too. `needs_parse` is only ever evaluated
    # inside `upsert_posting`, which an unchanged posting never reaches - so
    # without this line an EXTRACTOR_VERSION bump silently does nothing to the
    # existing inventory, which is the opposite of what that constant is for.
    if not ignore_reader and \
            (existing.get("requirements") or {}).get("extractor_version") != inv.EXTRACTOR_VERSION:
        return False
    if existing.get("title_normalized") != inv.normalize_title(row.get("title")):
        return False
    # The SAME normaliser that stored it (`_safe_key`); `_slug` keeps "_" and
    # accents, so "FULL_TIME" never matched and re-queued every run.
    if (existing.get("employment_type") or "") != inv._safe_key(row.get("employment_type"), 40):
        return False
    old_keys = sorted((l or {}).get("key", "") for l in (existing.get("locations") or []))
    new_keys = sorted(l["key"] for l in inv.normalize_locations(row.get("locations")))
    return old_keys == new_keys


#: Stored postings one shard tick may re-read from the body we already hold,
#: because only the READER changed. One local object-store read and one regex
#: pass each (~20 ms); no request reaches the employer.
REREAD_PER_SHARD = _env_int("JOB_INGEST_REREAD_PER_SHARD", 300)


def _only_reader_is_stale(existing: Optional[Dict[str, Any]], row: Dict[str, Any]) -> bool:
    """The listing proves the body has not moved; only the extractor has.

    An EXTRACTOR_VERSION bump used to make every unchanged posting "need" a
    detail fetch, so the upgrade reached the inventory at the speed of the
    detail budget - which, for Workday, is never: measured 2026-11-03, 74,660
    active Workday postings still carried a pre-`jd_profile` reading (v8) and
    67,223 of them had the very body the reader needed sitting in our own
    store. Such a posting is re-read from that body instead.
    """
    if not existing:
        return False
    if (existing.get("requirements") or {}).get("extractor_version") == inv.EXTRACTOR_VERSION:
        return False
    return _listing_implies_same_content(existing, row, ignore_reader=True)


def _reread_stored(src: str, pending: List[Tuple[Dict[str, Any], str]], *,
                   deadline: float, stop: Optional[threading.Event],
                   counts: Dict[str, int], now: datetime) -> None:
    """Re-read up to `REREAD_PER_SHARD` stored bodies with the current reader.

    Runs AFTER the shard's writes, inside its deadline, so it can only use time
    the shard did not need; what is left over is re-read on a later tick (the
    posting is still stale, so it is still selected)."""
    for existing, title in pending[:max(0, REREAD_PER_SHARD)]:
        if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
            counts["reread_skipped_budget"] += 1
            continue
        sjid = existing.get("source_job_id") or ""
        ch = existing.get("content_hash") or ""
        try:
            # A targeted skill/level reread needs the original text even
            # when the old parse carries a compatible extractor version.
            reusable = None if existing.get("_refresh_skills") else inv.find_parsed_requirements(ch)
            if reusable and inv.mark_requirements_parsed(src, sjid, ch, reusable, now=now):
                counts["reread_reused"] += 1
                continue
            body = inv.stored_description(src, existing)
            if not body.strip():
                counts["reread_no_body"] += 1
                continue
            if _persist_requirements(src, sjid, ch, body, title, now=now):
                counts["reread_parsed"] += 1
            else:
                counts["reread_failed"] += 1
        except Exception as exc:  # pragma: no cover - never break a crawl
            counts["reread_failed"] += 1
            logger.warning("ingest: stored re-read failed for %s: %s",
                           str(sjid)[:40], type(exc).__name__)
    counts["reread_deferred"] += max(0, len(pending) - max(0, REREAD_PER_SHARD))


def _member_tenant(member: Dict[str, Any]) -> str:
    """The `tenant` a posting from this member is stored under (`_listing_row`)."""
    return str(member.get("slug") or member.get("tenant") or member["member_key"])


def _ref_is_mangled(ref: str) -> bool:
    """A URL ref whose host lost its dots. Refs were stored through the filter
    guard for a few hours on 2026-11-05, which writes "." as "_"
    ("https://listings_jobs_gmu_edu/..."); such a ref can only ever miss."""
    if not ref.lower().startswith(("http://", "https://")):
        return False
    host = ref.split("//", 1)[1].split("/", 1)[0]
    return "." not in host


def _workday_path_from_apply_url(member: Dict[str, Any], url: str) -> str:
    """The `externalPath` the LEGACY Workday detail fetch appends, rebuilt from
    the apply link `_list_workday` minted as `{base}/{site}/{path}`."""
    tenant, host, site = (str(member.get(k) or "") for k in ("tenant", "wd_host", "site"))
    if not (tenant and host and site and url):
        return ""
    base = f"https://{tenant}.{host}.myworkdayjobs.com"
    m = re.match(re.escape(base) + r"/(?:[a-z]{2}-[a-z]{2}/)?" + re.escape(site) + r"/(.+)$",
                 url.split("#", 1)[0].split("?", 1)[0], re.IGNORECASE)
    return (m.group(1) if m else "").strip("/")


def _stored_detail_ref(doc: Dict[str, Any], member: Dict[str, Any]) -> str:
    """Where a STORED posting's body is fetched from, without its listing row,
    in the form THIS member's fetch path expects.

    * Legacy Workday (`_uses_legacy_listing`) appends a PATH to its own CXS
      base, so the path is rebuilt from the stored apply link - which is
      stored with its dots intact - rather than trusted from `detail_ref`.
    * Otherwise the kept `detail_ref`, unless it is a mangled URL.
    * Otherwise the provider rebuilds it (`detail_ref_from_apply_url`, exact
      for provider-path Workday), or - for a vendor whose posting page IS the
      apply link (`detail_is_apply_url`) - the apply link itself.
    * "" means the detail is addressed by the posting's own id, or cannot be
      rebuilt; then a miss says so and is retried on its schedule."""
    url = str(doc.get("canonical_url") or "")
    if member.get("source") == SOURCE_WORKDAY and _uses_legacy_listing(member):
        return _workday_path_from_apply_url(member, url)
    ref = str(doc.get("detail_ref") or "")
    if ref and not _ref_is_mangled(ref):
        return ref
    registry = _ats_registry()
    provider = registry.get(_vendor_of(member)) if registry is not None else None
    rebuild = getattr(provider, "detail_ref_from_apply_url", None)
    if callable(rebuild):
        try:
            rebuilt = str(rebuild(_endpoint_from_member(member), url) or "")
        except Exception:  # pragma: no cover - a bad URL is a miss, not a crash
            rebuilt = ""
        if rebuilt:
            return rebuilt
    if getattr(provider, "detail_is_apply_url", False) and url:
        return url
    return ""


def _row_from_stored(doc: Dict[str, Any], member: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """A stored posting as the listing row that wrote it, so the SAME detail
    fetch and the SAME write path serve it. Built by `_listing_row` from the
    stored fields; the date fields are restored as stored, because the listing
    row would call a relative date exact."""
    key = str(member["member_key"])
    sjid = str(doc.get("source_job_id") or "")
    if not sjid.startswith(key + ":"):
        return None
    raw_id = sjid[len(key) + 1:]
    locations = [{"raw": l.get("raw") or "", "country": l.get("country") or ""}
                 for l in (doc.get("locations") or []) if isinstance(l, dict) and l.get("raw")]
    seniority = str(doc.get("seniority") or "")
    row = _listing_row(
        member, raw_id,
        title=str(doc.get("title_raw") or ""),
        url=str(doc.get("canonical_url") or ""),
        posted_at=_aware(doc.get("posted_at")),
        location=locations,
        description=str(doc.get("description_text") or ""),
        employment_type=str(doc.get("employment_type") or ""),
        posted_text=str(doc.get("raw_posted_text") or ""),
        detail_ref=_stored_detail_ref(doc, member),
        seniority="" if seniority in ("", inv.SENIORITY_UNKNOWN) else seniority,
    )
    if row.get("source_job_id") != sjid:
        return None
    if doc.get("posted_at_confidence"):
        row["posted_at_confidence"] = doc["posted_at_confidence"]
    row["_backlog"] = True
    row["_detail_misses"] = int(doc.get("detail_misses") or 0)
    row["_stored_revision"] = int(doc.get("detail_revision") or 1)
    row["_gone_seen_at"] = doc.get("detail_gone_at")
    return row


def _owed_backlog(src: str, members: List[Dict[str, Any]], *, exclude: set,
                  now: datetime, limit: int) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Open postings of this shard's boards still owed a body, oldest first,
    whose retry window has passed - as `(member, row)` pairs ready for
    `fetch_detail`. Never raises: a failed read is an empty backlog."""
    if limit <= 0 or not members:
        return []
    by_key = {str(m["member_key"]): m for m in members}
    tenants = sorted({_member_tenant(m) for m in members})
    try:
        # Twice the limit: a run that meets unworkable rows at the front of
        # the queue moves them aside AND still fetches its share.
        docs = inv.find_owed_details(src, tenants, now=now, limit=2 * limit + len(exclude),
                                     member_keys=sorted(by_key))
    except Exception as exc:  # pragma: no cover - the crawl must not fail on this
        logger.warning("ingest: owed-detail read failed for %s: %s", src, type(exc).__name__)
        return []
    out: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    unworkable: List[str] = []
    per_member: Dict[str, int] = defaultdict(int)
    for doc in docs:
        sjid = str(doc.get("source_job_id") or "")
        if sjid in exclude:
            continue                   # the listing wrote it this run
        member = by_key.get(sjid.rsplit(":", 1)[0]) if ":" in sjid else None
        if member is None:
            # Member keys may themselves hold a colon; fall back to a prefix scan.
            member = next((m for k, m in by_key.items() if sjid.startswith(k + ":")), None)
        row = _row_from_stored(doc, member) if member is not None else None
        if row is None or not _needs_http_detail(row, member):
            # Nothing this shard can fetch for it. Left as is it would be
            # selected first again next run, and the run after: move it aside.
            unworkable.append(sjid)
            continue
        if per_member[member["member_key"]] >= BACKLOG_PER_MEMBER:
            continue                  # this employer's share of the run is used
        per_member[member["member_key"]] += 1
        out.append((member, row))
        if len(out) >= limit:
            break
    if unworkable:
        try:
            inv.defer_owed_details(src, unworkable, until=now + timedelta(days=BACKLOG_DEFER_DAYS),
                                   reason="unworkable", now=now)
        except Exception as exc:  # pragma: no cover
            logger.warning("ingest: deferring %d owed postings failed: %s",
                           len(unworkable), type(exc).__name__)
    return _interleave_by_member(out)


def _interleave_by_member(pairs: List[Tuple[Dict[str, Any], Dict[str, Any]]]
                          ) -> List[Tuple[Dict[str, Any], Dict[str, Any]]]:
    """Round-robin across employers, each keeping its own oldest-first order,
    so concurrent fetch workers spread over many sites instead of queueing on
    one site's pacing."""
    queues: Dict[str, List[Tuple[Dict[str, Any], Dict[str, Any]]]] = {}
    for pair in pairs:
        queues.setdefault(str(pair[0]["member_key"]), []).append(pair)
    out: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    while queues:
        for key in list(queues):
            out.append(queues[key].pop(0))
            if not queues[key]:
                del queues[key]
    return out


def _record_backlog_gone(src: str, row: Dict[str, Any], *, now: datetime) -> bool:
    """The posting's own page answered 404/410. Closes it on the SECOND such
    answer at least `GONE_CONFIRM_HOURS` after the first; otherwise records the
    first and schedules the recheck. Returns True when it closed the posting."""
    first = _aware(row.get("_gone_seen_at"))
    try:
        if first is not None and (now - first) >= timedelta(hours=GONE_CONFIRM_HOURS):
            return inv.close_posting(src, row["source_job_id"], reason="detail_gone", now=now)
        inv.record_detail_gone(src, row["source_job_id"], first_seen=first or now,
                               recheck_at=now + timedelta(hours=max(GONE_CONFIRM_HOURS, 24.0)),
                               now=now)
    except Exception as exc:  # pragma: no cover
        logger.warning("ingest: recording a gone posting failed: %s", type(exc).__name__)
    return False


def _record_backlog_miss(src: str, row: Dict[str, Any], member: Dict[str, Any], *,
                         now: datetime) -> None:
    """Count a backlog miss and schedule the next try; touches nothing else."""
    revision = _detail_revision(member)
    misses = 1 if int(row.get("_stored_revision") or 1) < revision \
        else int(row.get("_detail_misses") or 0) + 1
    try:
        inv.record_detail_miss(src, row["source_job_id"], misses=misses, revision=revision,
                               next_at=detail_retry_at(misses, now), now=now)
    except Exception as exc:  # pragma: no cover
        logger.warning("ingest: recording a detail miss failed: %s", type(exc).__name__)


def _interleave_board_writes(details):
    """Give each board one turn per round, preserving order within a board."""
    boards = defaultdict(deque)
    for result in details:
        (member, _row), _description, _error = result
        boards[member["member_key"]].append(result)
    pending = deque(boards.values())
    while pending:
        board = pending.popleft()
        yield board.popleft()
        if board:
            pending.append(board)


def _needs_http_detail(row: Dict[str, Any], member: Dict[str, Any]) -> bool:
    """Would `fetch_detail` actually make a network request for this row?

    Mirrors `fetch_detail`'s own early-outs. Kept next to it deliberately: if
    one grows a new source the other must too, and the failure mode of drift is
    quiet (a source silently loses ingestion throughput), so they are reviewed
    together.
    """
    if _listing_description_is_complete(row, member):
        return False
    return _has_detail_route(row, member)


def fetch_detail(row: Dict[str, Any], member: Dict[str, Any], *, policy: HostPolicy,
                 deadline: float, stop: Optional[threading.Event] = None,
                 session: Any = None) -> str:
    """Fetch one posting body. Returns "" when unavailable - a body-less row is
    still worth storing (title/employer/date are the freshness surface), it just
    cannot be requirement-parsed."""
    listing_desc = str(row.get("description") or "")
    if _listing_description_is_complete(row, member):
        return listing_desc
    source = member["source"]
    regional = _is_regional_member(member)
    if (USE_PROVIDERS or regional) and not _uses_legacy_listing(member):
        body = _detail_via_provider(row, member, deadline=deadline, stop=stop, session=session)
        if body is not None:
            fetched = str(body).strip()
            return fetched if len(fetched) >= len(listing_desc) else listing_desc
        if regional:
            return listing_desc

    if source == SOURCE_WORKDAY:
        path = row.get("_detail_ref") or ""
        if not path:
            return listing_desc
        from services.workday_cxs_fetcher import _detail_html_to_text

        url = (f"https://{member['tenant']}.{member['wd_host']}.myworkdayjobs.com"
               f"/wday/cxs/{member['tenant']}/{member['site']}/{path}")
        data = http_get_json(SOURCE_WORKDAY, url, policy, deadline=deadline,
                             stop=stop, timeout=DETAIL_TIMEOUT)
        info = (data or {}).get("jobPostingInfo") if isinstance(data, dict) else None
        if not isinstance(info, dict):
            return listing_desc
        fetched = _detail_html_to_text(str(info.get("jobDescription") or ""))[:15000]
        return fetched if len(fetched) >= len(listing_desc) else listing_desc

    ats, slug = member.get("ats"), member.get("slug")
    if ats not in _ATS_WITH_DETAIL:
        return ""
    raw_id = str(row.get("_detail_ref") or "") or str(row["source_job_id"]).rsplit(":", 1)[-1]
    if not raw_id:
        return ""
    from services.career_pages_service import _html_to_text

    if ats == "greenhouse":
        url = f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{raw_id}"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline,
                             stop=stop, timeout=DETAIL_TIMEOUT)
        from services.ats_providers.util import greenhouse_text
        return greenhouse_text(data.get("content") or "")[:15000] if isinstance(data, dict) else ""
    if ats == "smartrecruiters":
        url = f"https://api.smartrecruiters.com/v1/companies/{slug}/postings/{raw_id}"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline,
                             stop=stop, timeout=DETAIL_TIMEOUT)
        if not isinstance(data, dict):
            return ""
        sections = ((data.get("jobAd") or {}).get("sections") or {})
        return " ".join(
            _html_to_text((sections.get(k) or {}).get("text") or "")
            for k in ("jobDescription", "qualifications", "additionalInformation")
        ).strip()[:15000]
    if ats == "workable":
        url = f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{raw_id}"
        data = http_get_json(SOURCE_CAREER, url, policy, deadline=deadline,
                             stop=stop, timeout=DETAIL_TIMEOUT)
        if not isinstance(data, dict):
            return ""
        return _html_to_text(
            f"{data.get('description') or ''} {data.get('requirements') or ''}")[:15000]
    return ""


# ---------------------------------------------------------------------------
# The shard run
# ---------------------------------------------------------------------------

def _aware(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _admit_by_age(rows: List[Tuple[Dict[str, Any], Dict[str, Any]]],
                  existing_by_id: Dict[str, Dict[str, Any]], *,
                  fresh_cutoff: datetime
                  ) -> Tuple[List[Tuple[Dict[str, Any], Dict[str, Any]]], int]:
    """`(rows to process, rows dropped)` after the listing read back to the
    EARLY-CAREER window.

    Listing now reads back `inv.EARLY_CAREER_MAX_AGE_DAYS` (30), because intern
    and entry postings are kept that long. A row older than the general 7-day
    window is admitted only when it is early-career: its TITLE says so, or the
    inventory already holds it at that level (read from its body when it was
    fresh). Everything else ages out exactly as before. Undated rows are not an
    age question and pass through unchanged.
    """
    from services import fit_score

    kept: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
    dropped = 0
    for member, row in rows:
        posted = _aware(row.get("posted_at"))
        if posted is not None and posted < fresh_cutoff:
            stored_level = (existing_by_id.get(row.get("source_job_id")) or {}).get("seniority")
            title_level = fit_score.title_level(row.get("title") or "")
            body = str(row.get("description") or "")
            # The body, when the listing carries one (Lever, Ashby; Greenhouse
            # on a deep run): most entry roles say so only in their years.
            body_level = (fit_score.level_from_signals(row.get("title") or "", description=body)
                          if body.strip() and title_level is None else None)
            if (stored_level not in inv.EARLY_CAREER_LEVELS
                    and title_level not in inv.EARLY_CAREER_LEVELS
                    and body_level not in inv.EARLY_CAREER_LEVELS):
                dropped += 1
                continue
        kept.append((member, row))
    return kept, dropped


def _inside_listing_window(posted_at: Any, seniority: Any, fresh_cutoff: datetime,
                           early_cutoff: datetime) -> bool:
    """Whether a posting this old is still one the listing would re-see, so
    not re-seeing it means it is gone. Early-career postings are listed back
    to `early_cutoff`, the rest to `fresh_cutoff`."""
    posted = _aware(posted_at)
    if posted is None:
        return True
    cutoff = early_cutoff if str(seniority or "") in inv.EARLY_CAREER_LEVELS else fresh_cutoff
    return posted >= cutoff


def _close_stale_in_shard(source: str, censused_keys: set, *, cutoff_seen: datetime,
                          fresh_cutoff: datetime, run_id: str,
                          now: datetime, limit: int = 200,
                          early_cutoff: Optional[datetime] = None,
                          observed_ids: Optional[set] = None) -> int:
    """Close postings this shard is responsible for that the run did not re-see.

    Two guards make this safe under the early-stop rule:

    * membership - only `source_job_id`s whose member-key prefix belongs to a
      member whose listing was a COMPLETE CENSUS this run (`censused_keys`,
      not merely `listed_keys`). A member whose board timed out must not have
      its jobs closed - and neither must one the page cap cut short, which is
      the common case for a large Workday tenant: reading 600 of 1,227 rows is
      not evidence that the other 627 openings were taken down.
    * age - only postings still inside the freshness window. Listing stops at
      the 7-day boundary, so an 8-day-old posting is legitimately not re-seen
      and closing it here would delete real inventory on every tick.
    """
    if not censused_keys:
        return 0
    candidates = inv.find_stale_for_verification(source, older_than=cutoff_seen,
                                                 limit=limit * 5)
    closed = 0
    for candidate in candidates:
        if closed >= limit:
            break
        source_job_id = str(candidate.get("source_job_id") or "")
        member_key = source_job_id.split(":", 1)[0]
        if member_key not in censused_keys:
            continue
        # Detail failure or a write deadline can leave last_verified_at old
        # even though the listing itself confirmed this posting is still live.
        if observed_ids and source_job_id in observed_ids:
            continue
        doc = inv.get_posting(source, source_job_id)
        if not doc:
            continue
        if not _inside_listing_window(doc.get("posted_at"), doc.get("seniority"),
                                      fresh_cutoff, early_cutoff or fresh_cutoff):
            continue  # aged out of the listing window, not actually gone
        if inv.close_posting(source, source_job_id, reason="not_seen", now=now):
            closed += 1
    if closed:
        inv.bump_run_counts(run_id, closed=closed)
    return closed


def _rotate_members(members: List[Dict[str, Any]], *,
                    now: datetime) -> List[Dict[str, Any]]:
    """Same members, rotated start point (see `MEMBER_ROTATION_SECONDS`)."""
    if len(members) < 2 or MEMBER_ROTATION_SECONDS <= 0:
        return members
    tick = int(now.timestamp() // MEMBER_ROTATION_SECONDS)
    offset = tick % len(members)
    return members[offset:] + members[:offset]


def run_shard(
    source: str,
    shard: str,
    *,
    owner: Optional[str] = None,
    now: Optional[datetime] = None,
    budget_seconds: Optional[float] = None,
    max_age_days: int = FRESHNESS_BOUNDARY_DAYS,
    listing_workers: int = LISTING_WORKERS,
    detail_workers: int = DETAIL_WORKERS,
    max_details: int = MAX_DETAIL_FETCHES,
    backlog_only: bool = False,
) -> Dict[str, Any]:
    """Ingest ONE shard. Never raises.

    `backlog_only` skips the listing and spends the whole detail budget on
    postings still owed a body (`_owed_backlog`), through the same fetch,
    write and parse path - what `scripts/fill_missing_descriptions.py` runs to
    clear a backlog faster than the crawl's reserved share does.

    Phases, in order:
      1. lease         - `acquire_lease`; a second delivery of the same shard
                         while the first runs returns `skipped=lease_unavailable`
                         and touches nothing.
      2. listing       - bounded fan-out over the shard's members, newest-first,
                         stopping at the freshness boundary.
      3. triage        - rows whose listing fields prove the content_hash is
                         unchanged get a batched `touch_seen` and NO detail
                         request. Everything else queues for a body.
      4. detail        - bounded fan-out, capped at `max_details`, spent on the
                         freshest rows first.
      5. write         - sequential idempotent `upsert_posting`. Duplicate
                         delivery is a no-op update; `first_seen_at` never moves.
      6. parse-reuse   - a changed body whose content_hash was ALREADY parsed
                         (same JD on another board, or a revert) reuses the
                         stored requirements with zero Bedrock spend.
      7. progress      - monotonic watermark, closure of shard-owned rows,
                         success/failure state, run record.
    """
    started = time.monotonic()
    result: Dict[str, Any] = {"source": source, "shard": shard}
    try:
        src = normalize_source(source)
        shard_id = normalize_shard(src, shard)
    except ValueError as exc:
        # A bad payload is not a shard failure - there is no shard to back off.
        logger.warning("ingest: rejected job payload (%s)", exc)
        return {"source": str(source), "shard": str(shard), "error": "invalid_shard"}

    result.update({"source": src, "shard": shard_id})
    now = now or _utcnow()
    owner = owner or _default_owner()
    budget = float(budget_seconds if budget_seconds is not None else SHARD_BUDGET_SECONDS)
    deadline = started + max(1.0, budget)
    fresh_cutoff = now - timedelta(days=max(0, int(max_age_days)))
    # Once a day per shard (`inv.deep_listing_due`) the listing reads back to
    # the EARLY-CAREER window and `_admit_by_age` keeps only early-career rows
    # older than `fresh_cutoff`; every other run lists the usual 7 days.
    early_cutoff = min(fresh_cutoff,
                       now - timedelta(days=max(0, int(inv.EARLY_CAREER_MAX_AGE_DAYS))))

    # `now` is threaded through every state write so a run is deterministic:
    # the lease expiry, the backoff window and the posting timestamps must all
    # come from ONE clock reading, not from three separate `datetime.now()`
    # calls taken minutes apart inside a slow run.
    from services import ingest_shutdown
    if ingest_shutdown.requested():
        # The runner is stopping: do not take a lease it would only abandon.
        result.update({"skipped": "shutting_down", "counts": {}})
        return result
    state = inv.acquire_lease(src, shard_id, owner,
                              ttl_seconds=inv.LEASE_TTL_SECONDS, now=now)
    if state is None:
        # Either another worker holds it (duplicate at-least-once delivery, or a
        # tick overlapping the previous one) or the shard is in backoff. Both
        # are correct no-ops, not errors.
        result.update({"skipped": "lease_unavailable", "counts": {}})
        return result

    deep = (not backlog_only) and inv.deep_listing_due(state, now, source=src, shard=shard_id)
    list_cutoff = early_cutoff if deep else fresh_cutoff
    if deep:
        # A deep run reads more pages; give it room so it still WRITES.
        deadline = started + max(1.0, budget * DEEP_BUDGET_MULTIPLIER)
    run_id = inv.start_run(src, shard_id, trace_id=owner, now=now)

    def finish(status):
        # The shard's fixed observation time is also its start time. Record
        # elapsed time separately so a multi-minute crawl doesn't log as 0 ms.
        elapsed = timedelta(seconds=max(0.0, time.monotonic() - started))
        inv.finish_run(run_id, status=status, now=now + elapsed)

    members = _rotate_members(shard_members(src, shard_id), now=now)
    policy = HostPolicy()
    stop = threading.Event()
    # A deploy's SIGTERM sets this, so the shard winds down the way it would at
    # its deadline instead of being killed mid-write (`ingest_shutdown`).
    ingest_shutdown.register(stop)
    counts: Dict[str, int] = defaultdict(int)
    result.update({"run_id": run_id, "owner": owner, "members": len(members)})

    try:
        # --- 2. listing ------------------------------------------------------
        listed_keys: set = set()
        rows: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        listing = [] if backlog_only else run_bounded(
            lambda m: list_member(m, cutoff=list_cutoff, policy=policy,
                                  deadline=deadline, stop=stop, now=now),
            members, max_workers=listing_workers, deadline=deadline, stop=stop)
        # Two different sets, and conflating them deletes inventory:
        #   `listed_keys`   - members that listed successfully. Drives the
        #                     "did the whole shard fail?" check and the count.
        #   `censused_keys` - members whose listing was a COMPLETE census of
        #                     the board. ONLY these may have unseen postings
        #                     closed. A member cut short by the page cap, the
        #                     member budget or a mid-board error did not fail,
        #                     but it also did not prove that the postings it
        #                     never reached are gone - and Workday's deep
        #                     boards are truncated routinely by design.
        censused_keys: set = set()
        for member, member_rows, error in listing:
            if error:
                counts["errors"] += 1
                inv.record_run_failure(run_id, error, item=member["member_key"])
                continue
            # iCIMS returns a truncated listing on DNS/transport failure,
            # a challenge or unrecognized HTML. Only an explicit empty state
            # is evidence of a successful empty scan. Back off a failed shard.
            if src == SOURCE_ICIMS and not member_rows and member.get("_listing_truncated"):
                counts["unavailable_members"] += 1
                inv.record_run_failure(run_id, "iCIMS listing unavailable", item=member["member_key"])
                continue
            listed_keys.add(member["member_key"])
            if not member.get("_listing_truncated", True):
                censused_keys.add(member["member_key"])
            else:
                counts["truncated_members"] += 1
            for row in member_rows or []:
                rows.append((member, row))
        counts["fetched"] += len(rows)
        inv.renew_lease(src, shard_id, owner, now=now)

        # --- 3. triage: which rows actually need a body ----------------------
        # ONE query for the whole shard, not one per row. A shard lists ~20
        # boards and several hundred postings, so per-row `get_posting` calls
        # meant several hundred sequential Atlas round trips inside a 90s
        # budget - the triage step alone could consume most of the shard's
        # wall clock and starve the detail fetches that actually add inventory.
        existing_by_id = inv.get_postings_map(
            src, [row["source_job_id"] for _m, row in rows])
        rows, aged_out = _admit_by_age(rows, existing_by_id, fresh_cutoff=fresh_cutoff)
        if aged_out:
            counts["aged_not_early_career"] += aged_out

        touch_ids: List[str] = []
        needs_detail: List[Tuple[Dict[str, Any], Dict[str, Any]]] = []
        reread: List[Tuple[Dict[str, Any], str]] = []
        for member, row in rows:
            existing = existing_by_id.get(row["source_job_id"])
            if (_listing_implies_same_content(existing, row)
                    and not _owes_a_detail_fetch(existing, row, member, now=now)):
                touch_ids.append(row["source_job_id"])
                counts["unchanged"] += 1
            elif (_only_reader_is_stale(existing, row)
                    and not _owes_a_detail_fetch(existing, row, member, now=now)):
                # Same body, older reader: re-read what we hold, fetch nothing.
                touch_ids.append(row["source_job_id"])
                counts["unchanged"] += 1
                reread.append((existing, str(row.get("title") or "")))
            else:
                if existing and int(existing.get("detail_revision") or 1) < _detail_revision(member) \
                        and int(existing.get("detail_misses") or 0):
                    row["_restart_misses"] = True
                needs_detail.append((member, row))
        for start in range(0, len(touch_ids), 500):
            inv.touch_seen(src, touch_ids[start:start + 500], now=now)

        # --- 4. detail: bounded, freshest first ------------------------------
        # The budget exists to bound OUTBOUND REQUESTS, so only rows that would
        # actually make one may consume it. Lever, Ashby and Recruitee ship the
        # body in the listing payload, and a Workday row with no detail path has
        # nowhere to fetch from; charging those against `max_details` would
        # throttle ~450 of the 1309 career-page companies against a budget they
        # never spend, and silently drop the overflow (rows past the budget are
        # not written at all).
        needs_detail.sort(key=lambda pair: pair[1]["posted_at"] or fresh_cutoff,
                          reverse=True)
        free_rows = [p for p in needs_detail if not _needs_http_detail(p[1], p[0])]
        fetch_rows = [p for p in needs_detail if _needs_http_detail(p[1], p[0])]
        # Postings still owed a body that this listing did not show (older than
        # the window it reads, or on a board cut short). A share of the budget
        # is theirs, oldest first, so the newest rows can never starve them.
        backlog = _owed_backlog(
            src, members, exclude={row["source_job_id"] for _m, row in rows},
            now=now, limit=max(0, int(max_details)))
        reserve = (min(len(backlog), max(1, math.ceil(max(0, int(max_details))
                                                    * BACKLOG_DETAIL_SHARE)))
                   if backlog else 0)
        detail_targets = fetch_rows[:max(0, int(max_details) - reserve)]
        backlog_targets = backlog[:max(0, int(max_details) - len(detail_targets))]
        counts["backlog-owed"] += len(backlog)
        counts["backlog-attempted"] += len(backlog_targets)
        # Rows past the budget are DEFERRED, not discarded.
        #
        # They used to be dropped outright, and for a vendor whose listing
        # carries no body that meant losing almost the whole employer. Rippling
        # publishes 704 postings with no description and no date on the listing,
        # so every row needed a detail fetch and competed for one shard-wide
        # budget of `max_details` shared with ~20 other boards: 5 postings were
        # written and 699 vanished. The same shape hits every HTML vendor added
        # under ADR-004 (iCIMS, Jobvite, BambooHR, JazzHR, Taleo), which is why
        # their counts were a rounding error next to their real boards.
        #
        # A posting with no description is still a job a seeker can see and
        # apply to; an unwritten one is not. So the overflow is written from the
        # LISTING, and enriched on a later tick: `_listing_implies_same_content`
        # only short-circuits a row whose stored doc already HAS a body, so a
        # body-less doc is re-queued for detail next run automatically. The
        # budget still bounds outbound requests per tick, which is what it is
        # for — it was never meant to bound the inventory.
        deferred = fetch_rows[len(detail_targets):]
        counts["detail_deferred"] += len(deferred)
        # A fetch the run's deadline cut short says nothing about the posting:
        # it is NOT a miss. Recorded here because only the fetch itself knows
        # whether it ended with time left (2026-11-05: Procore's 90 owed
        # postings were all scheduled out a day by misses in slow shards,
        # while the same fetch, run alone, read every one).
        cut_ids: set = set()
        # Fetches whose EVERY HTTP answer was 404/410: the page says the job
        # is gone. Acted on for backlog rows only, and only on a second such
        # answer `GONE_CONFIRM_HOURS` later (`_record_backlog_gone`).
        gone_ids: set = set()
        # Fetches that got NO HTTP answer: refused by pacing, connections
        # dropped or reset. The site said nothing about the posting.
        silent_ids: set = set()

        # ONE pacing session for every detail fetch of this run. Each fetch
        # used to build its own, so a provider's per-site spacing (own-site
        # careers pages: one request at a time, a second apart) never applied
        # ACROSS postings: one run sent 88 Procore detail requests six at a
        # time, and Procore's CDN dropped every connection after the first
        # few (2026-11-05). `HostPolicy` already paced the legacy path per run.
        from services.ats_providers.http import PacedSession as _PacedSession
        detail_session = _PacedSession()

        # Only what each pacing key can serve before the deadline is handed
        # to the workers (`_plan_detail_fetches`); the rest waits for the next
        # run without a miss.
        planned, over_new, over_backlog = _plan_detail_fetches(
            detail_targets, backlog_targets,
            seconds_left=deadline - time.monotonic() - DEADLINE_CUT_SECONDS)
        if over_new or over_backlog:
            over = {id(p[1]) for p in over_new} | {id(p[1]) for p in over_backlog}
            detail_targets = [p for p in detail_targets if id(p[1]) not in over]
            backlog_targets = [p for p in backlog_targets if id(p[1]) not in over]
            deferred = deferred + over_new
            counts["detail_deferred"] += len(over_new)
            counts["detail-over-pace"] += len(over_new)
            counts["backlog-over-pace"] += len(over_backlog)
            counts["backlog-attempted"] -= len(over_backlog)

        refused_ids: set = set()

        def _fetch_timed(pair):
            _HTTP_STATUSES.codes = []
            refused_before = detail_session.refusals() + WORKDAY_GATE.refusals()
            try:
                body = fetch_detail(pair[1], pair[0], policy=policy, deadline=deadline,
                                    stop=stop, session=detail_session)
            finally:
                codes = list(getattr(_HTTP_STATUSES, "codes", None) or [])
                _HTTP_STATUSES.codes = None
            if time.monotonic() >= deadline - DEADLINE_CUT_SECONDS or (
                    stop is not None and stop.is_set()):
                cut_ids.add(id(pair[1]))
            if detail_session.refusals() + WORKDAY_GATE.refusals() > refused_before:
                # Our own pacing turned a request away before it was sent (no
                # slot before the deadline, a breaker another posting tripped,
                # a full concurrency slot, the Workday gate cooling down), or a
                # bot wall challenged it. Neither says anything about THIS
                # posting, so it is not a miss: the next run asks again.
                cut_ids.add(id(pair[1]))
                refused_ids.add(id(pair[1]))
            if codes and all(c in GONE_STATUSES for c in codes):
                gone_ids.add(id(pair[1]))
            if not codes:
                silent_ids.add(id(pair[1]))
            return body

        details = run_bounded(
            _fetch_timed, planned, max_workers=detail_workers,
            deadline=deadline, stop=stop)
        if refused_ids:
            counts["detail-refused-by-pacing"] += len(refused_ids)
        # Body-in-listing rows join the write set without a request; so do the
        # deferred ones, with whatever the listing gave us.
        details = list(details) + [
            (pair, str(pair[1].get("description") or ""), None) for pair in free_rows
        ]
        details.extend((pair, str(pair[1].get("description") or ""), None)
                       for pair in deferred)
        if src == SOURCE_CAREER:
            # Include boards whose entire detail queue was deferred. A busy
            # neighbor must not take every write before their first listing.
            details = list(_interleave_board_writes(details))
        # What each row's body IS, so the next tick knows whether one is owed.
        attempted_ids = {id(pair[1]) for pair in detail_targets + backlog_targets}
        backlog_ids = {id(pair[1]) for pair in backlog_targets}
        deferred_ids = {id(pair[1]) for pair in deferred}
        counts["detail_free"] += len(free_rows)
        inv.renew_lease(src, shard_id, owner, now=now)

        # --- 5/6. write + parse reuse ---------------------------------------
        # Deadline-checked like the IO stages above. Writes are several database
        # round trips per posting, so a slow or distant cluster can make THIS
        # the stage that overruns: without the check a shard sailed past its 90s
        # budget and, in Lambda, would be killed mid-loop at the 300s function
        # timeout - losing the run record and holding the lease until its TTL.
        # Stopping early is safe by construction: the watermark only advances
        # over rows actually written, so the next tick resumes from there.
        watermark: Optional[datetime] = None
        parse_queue: List[Dict[str, str]] = []
        for (member, row), description, error in details:
            if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
                counts["write_skipped_budget"] += 1
                continue
            listing_desc = str(row.get("description") or "")
            fetched = bool(description) and description != listing_desc
            cut = error == "deadline" or (id(row) in cut_ids and not fetched) or (
                id(row) in silent_ids and not fetched and id(row) in backlog_ids)
            if id(row) in backlog_ids and cut:
                # Never asked, or asked as the budget ran out: untouched, so
                # the next run asks again at once.
                counts["backlog-cut"] += 1
                continue
            if id(row) in backlog_ids and not error and not fetched and id(row) in gone_ids:
                if _record_backlog_gone(src, row, now=now):
                    counts["backlog-closed-gone"] += 1
                else:
                    counts["backlog-gone-once"] += 1
                continue
            if id(row) in backlog_ids and (error or not fetched):
                # A backlog fetch that found nothing is a MISS and nothing
                # more. It is not written through `upsert_posting`, which would
                # mark the posting live again on no evidence at all - a closed
                # job must not be kept open by our asking about it.
                counts["backlog-missed"] += 1
                _record_backlog_miss(src, row, member, now=now)
                continue
            if error:
                counts["errors"] += 1
                inv.record_run_failure(run_id, error, item=row["source_job_id"])
                continue
            if id(row) in backlog_ids:
                counts["backlog-filled"] += 1
            payload = dict(row)
            # Where this posting's body is fetched from, KEPT on the posting so
            # a later pass can fetch it without the listing (`_owed_backlog`).
            detail_ref = str(payload.pop("_detail_ref", None) or "")
            if detail_ref:
                payload["detail_ref"] = detail_ref
            payload.pop("_member_key", None)
            for internal in ("_backlog", "_detail_misses", "_stored_revision", "_gone_seen_at"):
                payload.pop(internal, None)
            if payload.pop("_restart_misses", None):
                payload["detail_misses_restart"] = True
            if description:
                payload["description"] = description
            if id(row) in attempted_ids and cut:
                # Written from the listing like a deferred row: a cut fetch is
                # not an attempt, so no miss and no retry wait.
                payload["body_state"] = BODY_TEASER
                counts["detail-cut"] += 1
            elif id(row) in attempted_ids:
                # `fetch_detail` hands the listing text back when the fetch
                # failed or found nothing longer.
                got_detail = bool(description) and description != listing_desc
                payload["body_state"] = BODY_FULL if got_detail else BODY_TEASER
                payload["detail_attempted"] = not got_detail
                payload["detail_revision"] = _detail_revision(member)
                if not got_detail:
                    prior = existing_by_id.get(row["source_job_id"]) or {}
                    misses = (0 if row.get("_restart_misses")
                              else int(prior.get("detail_misses") or 0)) + 1
                    payload["detail_next_at"] = detail_retry_at(misses, now)
            elif id(row) in deferred_ids:
                payload["body_state"] = BODY_TEASER
            else:
                payload["body_state"] = BODY_FULL
            try:
                outcome = inv.upsert_posting(payload, run_id=run_id, now=now)
            except ValueError as exc:
                counts["errors"] += 1
                inv.record_run_failure(run_id, str(exc), item=row.get("source_job_id"))
                continue
            counts["upserted"] += 1
            if outcome["created"]:
                counts["created"] += 1
            if outcome["content_changed"]:
                counts["changed"] += 1
            else:
                counts["unchanged"] += 1
            posted_at = row.get("posted_at")
            if isinstance(posted_at, datetime):
                aware = posted_at if posted_at.tzinfo else posted_at.replace(tzinfo=timezone.utc)
                watermark = aware if watermark is None or aware > watermark else watermark
            if outcome.get("kept_stored_body"):
                # The stored body is the fetched one; this row only carried the
                # teaser, and parsing THAT against the stored hash would
                # replace real requirements with a blurb's. The STORED body is
                # still owed the current reader, so it joins the re-read set.
                prior = existing_by_id.get(row["source_job_id"])
                if outcome["needs_parse"] and prior:
                    reread.append((dict(prior, content_hash=outcome["content_hash"]),
                                   str(row.get("title") or "")))
                continue
            if outcome["needs_parse"] and description:
                # Parse-once across the whole inventory: if this exact body was
                # already extracted (same req on a second board, or an edit that
                # reverted), reuse it instead of re-extracting.
                reusable = inv.find_parsed_requirements(outcome["content_hash"])
                if reusable:
                    if inv.mark_requirements_parsed(
                        src, row["source_job_id"], outcome["content_hash"],
                        reusable, now=now,
                    ):
                        counts["parsed_reused"] += 1
                        continue
                # Deterministic extraction, HERE, in the crawl. This is the
                # change that lets the request path score without ever loading a
                # JD body: `fit_score.extract_requirements` is pure regex over
                # the text, memoised in-process, and costs no Bedrock tokens, so
                # there is no reason to defer it to a queue. The LLM extractor
                # below stays an OPTIONAL enrichment rather than a prerequisite.
                if _persist_requirements(src, row["source_job_id"],
                                         outcome["content_hash"], description,
                                         row.get("title") or "", now=now):
                    counts["parsed_deterministic"] += 1
                elif REQUIREMENTS_ENABLED:
                    parse_queue.append({
                        "source": src,
                        "source_job_id": row["source_job_id"],
                        "content_hash": outcome["content_hash"],
                    })

        # Rows we never got to (budget) are simply not written. The next tick
        # picks them up; nothing is lost because the watermark only advances
        # over what we DID write.
        counts["parse_queued"] += len(parse_queue)
        if reread:
            _reread_stored(src, reread, deadline=deadline, stop=stop, counts=counts, now=now)

        # --- 7. progress -----------------------------------------------------
        if watermark is not None:
            inv.advance_watermark(src, shard_id, owner, watermark,
                                  checkpoint={"members_listed": len(listed_keys),
                                              "rows": len(rows)}, now=now)
        closed = _close_stale_in_shard(src, censused_keys, cutoff_seen=now,
                                       fresh_cutoff=fresh_cutoff, run_id=run_id,
                                       now=now, early_cutoff=list_cutoff,
                                       observed_ids={r["source_job_id"] for _, r in rows})
        counts["closed"] += closed

        if members and not listed_keys and not backlog_only and ingest_shutdown.requested():
            # Stopped before any board answered. Not the shard's fault, so no
            # failure and no backoff: it stays due and runs after the restart.
            inv.bump_run_counts(run_id, **{k: int(v) for k, v in counts.items()})
            finish("interrupted")
            result.update({"counts": dict(counts), "skipped": "shutting_down",
                           "duration_ms": int((time.monotonic() - started) * 1000)})
            return result
        if members and not listed_keys and not backlog_only:
            # Every member failed: that is a shard failure, and it must back off
            # rather than hammer the same dead hosts every tick.
            raise RuntimeError(
                f"all {len(members)} members failed to list "
                f"(tripped hosts: {len(policy.tripped)})"
            )

        if deep:
            counts["deep-listing"] = 1
        inv.bump_run_counts(run_id, **{k: int(v) for k, v in counts.items()})
        finish("succeeded")
        inv.record_success(src, shard_id, owner=owner, now=now)
        if deep:
            inv.mark_deep_listed(src, shard_id, now=now)
        result.update({
            "counts": dict(counts),
            "listed_members": len(listed_keys),
            "censused_members": len(censused_keys),
            "parse_queue": parse_queue,
            "tripped_hosts": sorted(policy.tripped),
            "duration_ms": int((time.monotonic() - started) * 1000),
        })
        return result

    except Exception as exc:
        # Failure isolation: with no DLQ (ADR-003), backoff + the run record IS
        # the mechanism. One bad shard must never take down the tick, so this
        # returns rather than propagates.
        logger.error("ingest %s/%s failed: %s", src, shard_id, exc, exc_info=True)
        inv.bump_run_counts(run_id, **{k: int(v) for k, v in counts.items()})
        inv.record_run_failure(run_id, str(exc), item=shard_id)
        finish("failed")
        inv.record_failure(src, shard_id, str(exc), owner=owner, now=now)
        result.update({"counts": dict(counts), "error": str(exc)[:300],
                       "duration_ms": int((time.monotonic() - started) * 1000)})
        return result

    finally:
        stop.set()
        ingest_shutdown.unregister(stop)
        inv.release_lease(src, shard_id, owner)


# ---------------------------------------------------------------------------
# Dispatch: EventBridge tick -> N shard jobs
# ---------------------------------------------------------------------------

def ensure_shard_state(source: str, *, now: Optional[datetime] = None) -> int:
    """Register every shard of a source in `job_source_state`.

    `ensure_source_state` is `$setOnInsert` only, so this is safe to call on
    every tick: it never disturbs a live lease, watermark or backoff.
    """
    src = normalize_source(source)
    shards = all_shards(src)
    for shard in shards:
        inv.ensure_source_state(src, shard, now=now)
    return len(shards)


def dispatch_due_shards(source: Optional[str] = None, *,
                        limit: int = MAX_SHARDS_PER_TICK,
                        now: Optional[datetime] = None,
                        enqueue: Optional[Callable[[str, Dict[str, Any]], str]] = None,
                        ) -> Dict[str, Any]:
    """Pick due shards and enqueue one async job each.

    This is the queue-receive replacement. `inv.due_shards` excludes shards that
    are LEASED or in BACKOFF, which gives real backpressure with no queue: if
    the previous tick's shards are still running, this tick enqueues fewer. The
    per-tick `limit` is the hard concurrency ceiling on self-invoked ingest
    Lambdas.

    Ordering is oldest-success-first so coverage is fair and deterministic
    rather than whatever Mongo returns, which is what made the old fan-out reach
    a nondeterministic 9% of tenants.
    """
    sources = [normalize_source(source)] if source else list(SOURCES)
    now = now or _utcnow()
    known: Dict[str, set] = {}
    for src in sources:
        ensure_shard_state(src, now=now)
        known[src] = set(all_shards(src))

    candidates: List[Dict[str, Any]] = []
    for src in sources:
        for state in inv.due_shards(src, limit=max(1, int(limit)) * 8, now=now):
            if state.get("shard") in known[src]:
                candidates.append(state)

    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)

    def _sort_key(state: Dict[str, Any]):
        last = state.get("last_success_at")
        if isinstance(last, datetime):
            last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)
        else:
            last = epoch
        return (last, state.get("source", ""), state.get("shard", ""))

    candidates.sort(key=_sort_key)
    selected = candidates[:max(0, int(limit))]

    if enqueue is None:
        def enqueue(job_type: str, payload: Dict[str, Any]) -> str:
            from services.resume_service import ResumeService, get_resume_service
            job_id = get_resume_service().create_job(job_type, payload, SYSTEM_ACTOR)
            ResumeService.invoke_async(job_id, job_type, payload)
            return job_id

    enqueued: List[Dict[str, str]] = []
    for state in selected:
        payload = {"source": state["source"], "shard": state["shard"]}
        try:
            job_id = enqueue("job_ingest_shard", payload)
        except Exception as exc:
            logger.error("ingest dispatch failed for %s/%s: %s",
                         state.get("source"), state.get("shard"), exc)
            continue
        enqueued.append({**payload, "job_id": job_id})
    return {"sources": sources, "due": len(candidates), "enqueued": enqueued,
            "count": len(enqueued)}


# ---------------------------------------------------------------------------
# Maintenance + requirement extraction
# ---------------------------------------------------------------------------

def _persist_requirements(source: str, source_job_id: str, content_hash: str,
                          description: str, title: str, *,
                          now: Optional[datetime] = None) -> bool:
    """Extract and store the deterministic requirement profile for one posting.

    Best effort by design: a posting whose profile fails to store is still a
    perfectly good inventory row, it just costs a live extraction the first time
    somebody scores against it (`fit_score.score` falls back automatically).
    """
    try:
        from services import fit_score

        profile = fit_score.extract_requirements(description, title)
        if not profile:
            return False
        return inv.mark_requirements_parsed(source, source_job_id, content_hash,
                                            profile, now=now)
    except Exception as exc:  # pragma: no cover - never break a crawl
        logger.warning("ingest: requirement extraction failed for %s: %s",
                       str(source_job_id)[:40], type(exc).__name__)
        return False


#: Rows one maintenance tick may expire / purge.
#:
#: These were 5,000 each, which is LESS THAN A DAY of ingest: the crawl adds
#: ~21,000 postings a day, so a daily sweep at 5,000 fell ~16,000 rows behind
#: every time it ran and the collection grew without bound no matter how
#: reliably it fired. Measured 2026-09-15, the backlog that produced was
#: 344,235 aged-out active postings and 14,281 closed-but-never-purged rows -
#: 2.5 GiB of documents and 814 MiB of indexes, the whole of the cluster's 4 GB.
#:
#: 50,000 is ~2.5 days of ingest, so a single missed tick is recovered by the
#: next one instead of becoming permanent debt. It is affordable now because
#: `expire_aged_postings` closes in bulk rather than one `update_one` per row,
#: and `purge_expired` already deletes in chunks of 500.
#:
#: The EC2 runner does not read these: `Runner.MAINTENANCE_*_LIMIT` passes its
#: own 50,000 explicitly and wins. These are the numbers every OTHER caller
#: gets - the Lambda `job_ingest_maintenance` branch, a script, a REPL - and
#: they were the odd ones out at 5,000. Keep the two in step; a caller that
#: passes nothing should not sweep an order of magnitude less than the one
#: that does.
MAINTENANCE_EXPIRE_LIMIT = _env_int("JOB_INGEST_EXPIRE_LIMIT", 50_000)
MAINTENANCE_PURGE_LIMIT = _env_int("JOB_INGEST_PURGE_LIMIT", 50_000)


def run_maintenance(*, now: Optional[datetime] = None,
                    purge_limit: int = MAINTENANCE_PURGE_LIMIT,
                    expire_limit: int = MAINTENANCE_EXPIRE_LIMIT,
                    verify_limit: int = 0,
                    probe_limit: int = 0,
                    probe_budget_seconds: float = 60.0) -> Dict[str, Any]:
    """Daily housekeeping: age out, close, purge, and re-verify.

    Order matters. Expiry closes first so the rows it closes are purge-eligible
    in the SAME sweep (they are stamped with zero retention days), which is what
    keeps the collection at a true rolling 7-day window instead of a 7-day
    window plus a growing tail of closed-but-not-yet-purged rows.

    `purge_expired` only deletes docs that are BOTH closed and past `purge_at`,
    and `purge_at` is only ever stamped by `close_posting`, so a live posting
    cannot be reached from here. Pinned postings are archived to S3 and verified
    present before deletion.
    """
    now = now or _utcnow()
    expired = inv.expire_aged_postings(limit=expire_limit, now=now)
    purged = inv.purge_expired(limit=purge_limit, now=now)
    result: Dict[str, Any] = {
        "expired": expired,
        "purged": purged.get("deleted", 0),
        "archived": purged.get("archived", 0),
        "retained_unarchived": purged.get("retained_unarchived", 0),
        "registry": registry_stats(),
    }
    if verify_limit:
        result["verified"] = verify_liveness(limit=int(verify_limit), now=now)
    # Off unless a limit is passed, so enabling outbound probing of employer
    # infrastructure is always an explicit decision at the call site.
    if probe_limit:
        result["probed"] = probe_liveness(limit=int(probe_limit), now=now,
                                          budget_seconds=probe_budget_seconds)
    return result


# Postings whose liveness has not been reconfirmed in this long are closed.
# A full crawl cycle is ~1h per source, so 72h is roughly 70 missed chances.
# Deliberately NOT tuned close to the cycle time: a single ATS having a bad day
# would then close every posting from 686 Greenhouse companies at once. Three
# days inside a seven-day window is the honest trade - long enough to ride out
# an outage, short enough that "we cannot confirm this is still open" stops
# being shown as a live match.
VERIFY_STALE_HOURS = _env_int("JOB_INGEST_VERIFY_STALE_HOURS", 72)


#: `verify_liveness` closes nothing for a source whose listings in the last 24h
#: fell below this share of its usual day (the median of the six days before).
#: Not seeing a posting only means it is gone when the crawl is seeing the
#: boards at all: on 2026-11-16/17 Workday's bot wall cut listing rows from
#: ~3M a day to 37k, and this sweep closed ~13,800 open Workday postings.
VERIFY_MIN_LISTING_HEALTH = _env_float("JOB_INGEST_VERIFY_MIN_HEALTH", 0.5)


def _source_listing_health(source: str, now: datetime) -> Optional[float]:
    """Listing rows fetched in the last 24h over the median of the six 24h
    windows before it, from `job_ingestion_runs`. None when there is no usable
    history (a new source, or no run log), which the caller treats as healthy."""
    start = now - timedelta(days=7)
    days = [0] * 7   # index 0 = the last 24h
    try:
        cursor = inv._runs().find(
            {"source": source, "started_at": {"$gte": start}},
            {"_id": 0, "started_at": 1, "counts.fetched": 1})
        for run in cursor:
            started = _parse_iso(run.get("started_at"))
            if started is None:
                continue
            age = int((now - started).total_seconds() // 86400)
            if 0 <= age < 7:
                days[age] += int(((run.get("counts") or {}).get("fetched")) or 0)
    except Exception as exc:
        logger.warning("ingest %s: listing health unavailable (%s)", source, type(exc).__name__)
        return None
    baseline = sorted(days[1:])[3]   # median of 6 (upper middle)
    if baseline <= 0:
        return None
    return days[0] / baseline


def verify_liveness(*, limit: int = 200, now: Optional[datetime] = None,
                    health: Optional[Callable[[str, datetime], Optional[float]]] = None
                    ) -> Dict[str, Any]:
    """Close postings the crawl has stopped seeing.

    `_close_stale_in_shard` already does this per shard, but only for shards that
    actually ran. A shard stuck in backoff (a board that is down, an ATS that
    rate-limited us) leaves its postings looking live indefinitely, and a dead
    link in a guest's top five is exactly the trust failure the freshness work
    exists to prevent. This is the backstop that does not depend on the shard
    making progress.
    """
    now = now or _utcnow()
    cutoff = now - timedelta(hours=max(1, VERIFY_STALE_HOURS))
    out: Dict[str, Any] = {"checked": 0, "closed": 0, "skipped_sources": {}}
    per_source = max(1, int(limit) // max(1, len(SOURCES)))
    health = health or _source_listing_health
    for src in SOURCES:
        ratio = health(src, now)
        if ratio is not None and ratio < VERIFY_MIN_LISTING_HEALTH:
            # The crawl is not seeing this source's boards (a bot wall, an
            # outage): "not re-seen in 72h" is a fact about us, not the jobs.
            out["skipped_sources"][src] = round(ratio, 3)
            logger.warning("verify_liveness: %s listing at %.0f%% of its usual day, "
                           "closing nothing", src, 100 * ratio)
            continue
        rows = inv.find_stale_for_verification(src, older_than=cutoff, limit=per_source)
        out["checked"] += len(rows)
        for row in rows:
            if inv.close_posting(src, row.get("source_job_id") or "",
                                 reason="unverified", now=now):
                out["closed"] += 1
    return out


# Only these mean "this posting is gone". Everything else - 200, any 3xx, 403
# (bot-walled), 429 (throttled), any 5xx, any network error - is inconclusive
# and closes nothing. An ATS that blocks us is a fact about us, not about the
# requisition.
PROBE_DEAD_STATUSES = (404, 410)
# Consecutive dead readings before closing. Two, not one: closing a live
# posting costs a candidate an application they would have made, while carrying
# a dead one for an extra maintenance tick costs one wasted click. A CDN or
# regional blip that 404s once does not survive two sweeps.
PROBE_STRIKES_TO_CLOSE = _env_int("JOB_INGEST_PROBE_STRIKES", 2)
# Circuit breaker for the CONCLUSION, not the connection. If most of what a host
# returns in one sweep reads dead, the likelier explanation is that the host
# changed its URL scheme or is serving 404 under load - not that every employer
# on it closed at once. This is the same worry that keeps VERIFY_STALE_HOURS
# far from the crawl cycle time, applied to a signal that acts much faster.
PROBE_MAX_DEAD_RATIO = _env_float("JOB_INGEST_PROBE_MAX_DEAD_RATIO", 0.5)
PROBE_MIN_HOST_SAMPLE = _env_int("JOB_INGEST_PROBE_MIN_HOST_SAMPLE", 8)
# Postings younger than this are never probed: several ATSs publish to their
# list API before the public detail page propagates, so a fresh posting can be
# genuinely 404 for minutes while being perfectly real.
PROBE_GRACE_HOURS = _env_int("JOB_INGEST_PROBE_GRACE_HOURS", 6)
PROBE_INTERVAL_HOURS = _env_int("JOB_INGEST_PROBE_INTERVAL_HOURS", 24)


def probe_liveness(*, limit: int = 200, now: Optional[datetime] = None,
                   budget_seconds: float = 60.0,
                   stop: Optional[threading.Event] = None) -> Dict[str, int]:
    """Ask apply URLs directly whether they still exist, and close the dead.

    Everything else in this module infers death from ABSENCE: `_close_stale_in_shard`
    when a listing stops returning a posting, `verify_liveness` when no crawl has
    confirmed one for days. Both are blind to the common case where an ATS keeps
    a requisition in its list API after the detail page has closed - the posting
    looks perfectly live to us and dead to the candidate who clicks it.

    Bounded on purpose: a slice per sweep, least-recently-probed first, inside a
    wall-clock budget and behind the same per-host spacing the crawl uses. This
    runs against employer infrastructure, so it stays polite before it stays
    fast.

    LEAVE THIS OFF - measured 2026-08-05
    ------------------------------------
    It was built on the assumption that employers routinely keep a CLOSED
    requisition on their list endpoint, so the posting looks live to the crawl
    and dead to whoever clicks Apply. That assumption was tested rather than
    trusted, against jobs the boards were listing at the time:

        Airbnb (greenhouse)          30 checked   0 dead
        State of Washington (neogov) 28 checked   0 dead
        City of Seattle (neogov)     29 checked   0 dead
        Workday, 40 tenants          35 checked   0 dead
        -----------------------------------------------
        TOTAL                       122 checked   0 dead

    Zero of 122 bounds the true rate below roughly 2.5%, and probably far
    lower. The existing signals - a posting vanishing from the list, and the
    72h `verify_liveness` backstop - are evidently catching closures already.

    Turning this on would therefore spend thousands of nightly requests against
    employer infrastructure to find almost nothing, which is a real cost paid
    for an imagined problem. It stays in the tree because it is also the
    instrument that produced the table above: if dead links are ever actually
    reported, run it on a sample and get a number before changing anything.

    Re-measure before enabling. Do not enable on the strength of this docstring.
    """
    now = now or _utcnow()
    deadline = time.monotonic() + max(1.0, float(budget_seconds))
    policy = HostPolicy()
    out = {"probed": 0, "dead": 0, "closed": 0, "inconclusive": 0, "skipped_host": 0}

    grace = now - timedelta(hours=max(0, PROBE_GRACE_HOURS))
    due = now - timedelta(hours=max(1, PROBE_INTERVAL_HOURS))
    per_source = max(1, int(limit) // max(1, len(SOURCES)))

    for src in SOURCES:
        try:
            rows = inv.find_for_liveness_probe(
                src, limit=per_source, first_seen_before=grace, probed_before=due)
        except Exception as exc:  # pragma: no cover - never break maintenance
            logger.warning("probe: selection failed for %s: %s", src, type(exc).__name__)
            continue

        # Decide per host only after the whole sweep, so the ratio guard sees a
        # sample instead of reacting to the first reading.
        pending: List[Tuple[str, str, str]] = []   # (host, source_job_id, url)
        dead_by_host: Dict[str, int] = defaultdict(int)
        seen_by_host: Dict[str, int] = defaultdict(int)

        for row in rows:
            if (stop is not None and stop.is_set()) or time.monotonic() >= deadline:
                break
            url = str(row.get("canonical_url") or "")
            sjid = str(row.get("source_job_id") or "")
            if not url or not sjid:
                continue
            host = HostPolicy.host_of(url)
            try:
                status = http_probe_status(src, url, policy, deadline=deadline, stop=stop)
            except ValueError:
                # Not probe-allowlisted (or SSRF-refused). Says nothing about
                # the posting, so it must not count as a reading.
                continue
            out["probed"] += 1
            seen_by_host[host] += 1
            if status is None:
                out["inconclusive"] += 1
                continue
            if status in PROBE_DEAD_STATUSES:
                out["dead"] += 1
                dead_by_host[host] += 1
                pending.append((host, sjid, url))
            else:
                # A live reading is worth recording immediately: it resets any
                # strikes this posting had accumulated.
                inv.record_liveness_probe(src, sjid, alive=True, now=now)

        for host, sjid, url in pending:
            seen = seen_by_host.get(host, 0)
            ratio = dead_by_host.get(host, 0) / seen if seen else 0.0
            if seen >= PROBE_MIN_HOST_SAMPLE and ratio > PROBE_MAX_DEAD_RATIO:
                # Systemic, not per-posting. Record nothing - not even a strike -
                # because a strike here would close everything on this host on
                # the next sweep, which is precisely the outcome being avoided.
                out["skipped_host"] += 1
                logger.warning("probe: %s looks systemically dead (%d/%d), closing nothing",
                               host, dead_by_host.get(host, 0), seen)
                continue
            strikes = inv.record_liveness_probe(src, sjid, alive=False, now=now)
            if strikes >= PROBE_STRIKES_TO_CLOSE:
                if inv.close_posting(src, sjid, reason=inv.CLOSED_REASON_LINK_DEAD, now=now):
                    out["closed"] += 1
    return out


_REQUIREMENTS_SCHEMA = {
    "type": "object",
    "properties": {
        "required_skills": {"type": "array", "items": {"type": "string"}},
        "preferred_skills": {"type": "array", "items": {"type": "string"}},
        "min_years_experience": {"type": ["number", "null"]},
        "education": {"type": "string"},
    },
    "required": ["required_skills", "preferred_skills"],
}

_REQUIREMENTS_SYSTEM = (
    "You extract hiring requirements from a job description. Return ONLY what "
    "the posting states. Never infer, never generalize, never add a skill the "
    "text does not mention. If the posting does not state a years-of-experience "
    "minimum, return null."
)


def extract_requirements(job_ids: Sequence[Dict[str, str]], *,
                         now: Optional[datetime] = None,
                         limit: int = REQUIREMENTS_BATCH) -> Dict[str, Any]:
    """Requirement extraction, ONE call per distinct changed content_hash.

    ADR-002 allows this to run asynchronously, cached by content hash. It is
    never called from listing or detail: those paths only queue hashes. Three
    layers keep the spend bounded:

    * dedupe by content_hash within the batch, so a req posted by 30 tenants
      costs one call;
    * `find_parsed_requirements` first, so a hash already extracted anywhere in
      inventory costs zero calls;
    * `mark_requirements_parsed` carries the hash in its FILTER, so an
      extraction that lands after the JD changed again is discarded rather than
      stamped onto fresh text.

    Off unless `JOB_INGEST_REQUIREMENTS_ENABLED` is set: it is the only part of
    ingestion that spends Bedrock tokens.
    """
    now = now or _utcnow()
    if not REQUIREMENTS_ENABLED:
        return {"skipped": "requirements_disabled", "parsed": 0, "reused": 0}

    by_hash: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    for item in list(job_ids or [])[: max(1, int(limit)) * 20]:
        content_hash = str((item or {}).get("content_hash") or "")
        source = str((item or {}).get("source") or "")
        source_job_id = str((item or {}).get("source_job_id") or "")
        if content_hash and source and source_job_id:
            by_hash[content_hash].append({"source": source,
                                          "source_job_id": source_job_id})

    parsed = reused = failed = 0
    for content_hash in list(by_hash)[: max(1, int(limit))]:
        targets = by_hash[content_hash]
        requirements = inv.find_parsed_requirements(content_hash)
        if requirements is None:
            docs = inv.find_by_content_hash(content_hash, limit=1)
            body = ""
            if docs:
                full = inv.get_posting(docs[0]["source"], docs[0]["source_job_id"])
                body = str((full or {}).get("description_text") or "")
            if not body:
                continue
            try:
                from services.claude_client import CLAUDE_FLASH, claude_json

                requirements = claude_json(
                    prompt=(
                        "Extract the stated hiring requirements from this job "
                        "description.\n\n<job_description>\n"
                        f"{body[:20000]}\n</job_description>"
                    ),
                    system=_REQUIREMENTS_SYSTEM,
                    schema=_REQUIREMENTS_SCHEMA,
                    model=CLAUDE_FLASH,
                    max_tokens=1500,
                    temperature=0.0,
                )
            except Exception as exc:
                failed += 1
                logger.warning("ingest requirements extraction failed: %s",
                               type(exc).__name__)
                continue
            if not isinstance(requirements, dict):
                failed += 1
                continue
            parsed += 1
        else:
            reused += 1
        for target in targets:
            inv.mark_requirements_parsed(target["source"], target["source_job_id"],
                                         content_hash, requirements, now=now)
    return {"parsed": parsed, "reused": reused, "failed": failed,
            "hashes": len(by_hash)}
