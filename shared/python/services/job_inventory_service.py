"""Canonical job inventory - the single stable identity for a job posting.

ADR-003 (docs/decisions/ADR-000-guest-discovery-freshness-and-fit.md) records the
context: today there are FIVE mutually-unaware per-query caches (`jobs_cache`,
`workday_jobs_cache`, `career_pages_cache`, `mnc_pages_cache`,
`apify_actor_cache`). The same posting is stored once per distinct query hash,
keyed on search terms that include resume-derived skills, so the key is
effectively resume-specific and almost never collides between two users. There
is no stable job identity anywhere in the system.

This module is that identity. Four collections:

* ``job_postings``       - one doc per (source, source_job_id). UNIQUE.
* ``job_source_state``   - one doc per (source, shard): watermark, cursor/ETag,
                           lease, retry/backoff.
* ``job_ingestion_runs`` - one doc per shard run: counts, duration, failures.
* ``job_match_snapshots``- ALREADY EXISTS (guest_service, spec 1.4). We only ADD
                           references here; nothing existing is redesigned.

Why leases and watermarks live in Mongo and not in a queue
----------------------------------------------------------
ADR-003 deliberately schedules ingestion on the EXISTING EventBridge rules
(`infra/terraform/schedulers.tf:12-36`, `local.scheduled_jobs` -> resume
Lambda) rather than introducing SQS, because infra cost must not increase.
There is therefore no visibility timeout, no DLQ and no partial-batch response.
Bounded concurrency, at-most-one-worker-per-shard, ordered progress and
at-least-once safety are implemented HERE, in `job_source_state`:

* concurrency bound  -> ``acquire_lease`` (guarded ``find_one_and_update``)
* ordered progress   -> ``advance_watermark`` (monotonic, never moves backward)
* at-least-once      -> ``upsert_posting`` is idempotent on (source,
                        source_job_id); duplicate delivery is a no-op update
* failure isolation  -> ``record_failure`` + exponential backoff in
                        ``next_attempt_at``, plus a `job_ingestion_runs` row

Parse-once semantics
--------------------
``content_hash`` is a digest of the fields that change what the posting MEANS
(employer, title, description, locations, employment type). Expensive
requirement extraction (ADR-002: "Expensive requirement extraction may run
asynchronously once per changed JD, cached by content hash") runs only when
``requirements.source_content_hash != content_hash`` or the extractor version
moved. ``mark_requirements_parsed`` carries the hash it parsed IN THE FILTER, so
a slow parse that lands after the JD changed again cannot overwrite fresh data.

Retention invariant
-------------------
``purge_at`` is NEVER set on a live posting. It is stamped by ``close_posting``
only, i.e. after the posting has actually transitioned out of ``active``, and it
is UNSET again if the posting is later re-observed as live. ``set_purge_at``
raises rather than stamping an active doc. The matching index is deliberately
NOT a TTL index - see scripts/migrate_indexes.py for the reasoning.

Raw PyMongo only, no ORM. Every untrusted value passes InputSanitizer before it
reaches a Mongo filter (CLAUDE.md invariant 4), and every counter uses atomic
``$inc`` / ``find_one_and_update`` rather than read-modify-write, because
several Lambdas may run the same shard concurrently.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from services import salary_normalizer, us_geo
from utils.db_connect import DBConnect
from utils.security import InputSanitizer

logger = logging.getLogger(__name__)

# --- versions ---------------------------------------------------------------
# Bumped when the normalizer below changes meaning. Stored on every doc so a
# re-normalization pass can find stale docs with an indexed equality filter.
#
# v2: postings carry registry provenance (`industry`, `ats`, `tenant`) so the
# feed tabs can filter on them. Without a bump, `_listing_implies_same_content`
# treats every already-stored posting as unchanged and only refreshes
# `last_seen_at`, so the ~18k rows written before this change would never gain
# the new fields and would be invisible to an industry or company filter
# forever. The bump makes them all look stale exactly once, and the next pass
# over each shard rewrites them.
# v3: postings carry `compensation` (annualized, currency-aware). Salary was
# never stored at all, so every row already in the inventory has no band and
# `_listing_implies_same_content` would keep refreshing only `last_seen_at`,
# leaving them permanently invisible to a salary filter. The bump makes them
# look stale exactly once so the next pass over each shard rewrites them.
NORMALIZATION_VERSION = 4
# The requirement extractor's contract version (ADR-002). A bump re-parses.
#
# v2: the role taxonomy gained ~180 phrases and a `hardware_engineering` family,
# and the body fallback window widened from 800 to 3000 characters. Stored
# profiles carry the OLD classification, and `needs_requirements_parse` is what
# makes the crawler redo them, so without this bump every posting already in the
# inventory would keep its stale (usually absent) role_family forever.
#
# v3: `fit_score.classify_role` gained the physical-qualifier veto, so titles
# like "Corrosion Reliability Engineer", "Staff Hardware Reliability Engineer"
# and "Power Systems Engineer III - Generator/Plant Testing" now classify as
# `hardware_engineering` instead of `devops`/`software_engineering`. 30 of the
# 565 postings stored in the `devops` family were mechanical roles of that
# shape, and because RETRIEVAL filters on the stored `role_family`, they would
# keep being pulled into a software candidate's feed forever without a bump.
# The re-parse is pure regex over the JD body (no Bedrock spend) and is picked
# up per shard by `needs_requirements_parse` on the next crawl.
#
# v4: `fit_score._CLEARANCE_JD` and `_WORKAUTH_JD` were widened (fit-v2.2).
# Measured over 4,000 live JD bodies, `clearance_required` goes 410 -> 475 and
# `work_authorization_restricted` 261 -> 503 (+93%), with nothing lost. Those
# two flags are STORED on the posting, and `work_authorization.py` is the feed
# policy that reads them to demote postings an employer has said it will not
# sponsor — so without this bump that feature runs against 261 postings instead
# of 503 and silently under-protects exactly the candidates it exists for.
# The widened patterns are also narrower where it counts: a bare "clearance
# required" is a FORM LABEL more often than a statement ("government clearance
# required? no"), and that alternative was removed after it produced 97 false
# flags from one employer. Re-extraction is what applies both directions.
#
# v5: `fit_score._required_years` reads the HEADLINE requirement instead of the
# smallest number in the body, and `level_from_signals` lets stated years raise
# a title's band (fit-v2.3). Live 2026-10-02: 41,845 active postings were filed
# `entry`, among them "Software Engineer II" (3+ years), "Program Manager 2"
# (6-8 years) and "Private Client Advisor II" (12+ years), and a two-year
# candidate scored 98 against a "6+ years" posting. `mark_requirements_parsed`
# now carries the corrected level onto `seniority` and `tech.seniority` as well.
# `scripts/rederive_posting_levels.py` applies it from stored bodies at once;
# this bump makes the crawl finish any row it does not reach.
#
# v6: `fit_score._norm` decodes HTML entities (Workday serves "8&#43; years";
# 62% of sampled Workday bodies were encoded and the years reading moved for
# 22% of Workday postings), "8+ overall years" is read, and engineering
# managers are senior. Live trigger: NVIDIA "Software Engineering Manager"
# (8+ years, 3+ leading teams) shown on an Entry + Mid board. Safe to bump
# since 3c60c1d: a deferred listing-only row no longer erases its body.
#
# v7: employer level codes ("Software Engineer (L5)" at Netflix is senior,
# "E4" at Meta mid, "ICT3" at Apple mid) and the lead AFTER the discipline
# ("Site Reliability Engineering Lead", "Tech Lead") change stored levels.
#
# v8: engineering managers and leads outrank a rung ("Engineering Manager II",
# "Test Engineering Manager 2", "Site Reliability Engineering (SRE) Manager",
# "Engineering Team Lead", "Software Engineer, Lead") - all read `mid` and
# showed on Entry+Mid boards (live, 2026-10-03). Postings with NO stored body
# are re-levelled from the title by `relevel_from_title`; the v7 re-derive
# skipped all 55,901 of them and left 247 whose own title says senior at
# entry or mid.
#
# v9: every profile gains the `jd` block (`services/jd_profile.py`), and
# `required_degree_level` stops reading "ms" inside "systems". Pure regex over
# stored bodies, so the re-parse costs no model calls.
#
# v10: `jd-1.1.0`. Work mode and employment type are read from statements, years
# from spelled-out numbers, and the block gains `additional_skills` and
# `preferred_years`. Regex again, so no model calls.
#
# v11: `jd-1.2.0`. Employment type no longer reads ordinary lines ("regular
# bending, lifting") as statements, negated work mode wording reads as negated,
# and the skills vocabulary grew to 570 phrases.
#
# v12: `jd-1.3.0`. `additional_skills` comes from `jd_skill_model`, about 30 ms a
# posting and no model calls. Match scores do not change: they read the lexicon.
#
# v13: `jd-1.4.0`. `required_years` and `work_mode` take a second opinion from
# `jd_field_model`, so both can change on a stored posting and scores with them.
#
# v14: skill-dict-1.0 (`fit-v2.10`). The shared skill dictionary reads Spring
# Boot, FastAPI, Django, LangChain, S3/EC2 ... in JD text, so `required_skills`
# and `preferred_skills` change on stored postings. Ship ONLY with the stored-
# body re-read (`job_ingest_worker._reread_stored`): without it a bump waits on
# a detail fetch for every unchanged posting, which for Workday is never.
#
# v15: `jd.level_hint` - a LIKELY senior band read from duty wording ("you will
# mentor junior engineers", "lead the design of") on postings that state no
# years. Display only (`level_estimate` on the card); it never sets `seniority`
# and never filters.
#
# The no-level audit's reader fixes (v16, below) - glued
# "in lieu of a degree 1+ years" bullets, "(u.s. or foreign equivalent)",
# "Qualifications: N+ years in <field>", an experience-for-degree aside, the
# body saying the level in words ("looking for a senior SDET", "this
# early-career role", an "Entry Level" field) and "Mid-Level"/"Intermediate"
# titles. `required_years` and `seniority` move on those postings only
# (`tests/test_level_statements.py`, `scripts/eval_level_hints.py`).
#
# v16: the no-level audit's reader fixes above shipped AFTER v15 went live
# (PR #44 merged with only the level hint), so postings already re-read under
# v15 need one more pass to pick them up.
#
# v17: `_safe_jd_block` now STORES `jd.level_hint`. v15 and v16 read it on
# every posting and the storage allowlist dropped it, so the card's
# `level_estimate` was never shown. One more stored-body re-read fills it in.
# v18: explicit level fields and parenthesized programming experience.
# v19: physical engineering, prior internships, export rules and section boundaries.
# v20: sales duties and registrations, physical engineering specialties.
# v21: exclude years given in lieu of an education requirement.
# v22: distinguish integration architecture, cloud networking and store occupations.
# v23: specialist evidence, enrollment checks, abbreviated minimums and scope hints.
# v24: occupation evidence, engineering context and lists of alternative skills.
# v25: flattened qualification headings, legal footers and longer skill choices.
# v26: clinical triage, engineering duties and degree/experience alternatives.
EXTRACTOR_VERSION = 27
# The fit-score engine version a stored score belongs to (ADR-002 makes this
# mandatory on every stored and served score).
SCORING_VERSION = 1

# --- vocabularies -----------------------------------------------------------
STATUS_ACTIVE = "active"
STATUS_CLOSED = "closed"
STATUS_EXPIRED = "expired"
CLOSED_STATUSES = (STATUS_CLOSED, STATUS_EXPIRED)

# Closure reasons. Slug form, because `close_posting` runs them through
# `_safe_key` (which rewrites "_" to "-"); named here so callers and tests
# never have to guess which form landed in the document.
CLOSED_REASON_NOT_SEEN = "not-seen"      # the board stopped listing it
CLOSED_REASON_AGED_OUT = "aged-out"      # older than the servable window
CLOSED_REASON_UNVERIFIED = "unverified"  # no crawl has confirmed it in days
# The apply URL itself answered 404/410. Distinct from `not-seen` on purpose:
# that one infers death from ABSENCE in a listing, this one is the posting
# saying so directly. ATSs routinely keep a requisition in the listing JSON
# after its detail page has closed, which is the case nothing else catches.
CLOSED_REASON_LINK_DEAD = "link-dead"

COST_CLASS_FREE = "free"    # direct ATS - guest-eligible (ADR-004)
COST_CLASS_PAID = "paid"    # metered aggregator - NEVER on the guest path
COST_CLASSES = (COST_CLASS_FREE, COST_CLASS_PAID)

WORK_MODE_REMOTE = "remote"
WORK_MODE_HYBRID = "hybrid"
WORK_MODE_ONSITE = "onsite"
WORK_MODE_UNKNOWN = "unknown"

# posted_at trust levels. ADR-001: an unknown date is NEVER replaced with now().
CONFIDENCE_EXACT = "exact"        # source published a real posting date
CONFIDENCE_RELATIVE = "relative"  # derived from "today" / "3 days ago"
CONFIDENCE_UNKNOWN = "unknown"    # no usable date - excluded from guest reads

def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, "")).strip() or default)
    except (TypeError, ValueError):
        return default


# --- operational tunables ---------------------------------------------------
LEASE_TTL_SECONDS = 900           # 15 min: > the 110s fetch budget, < a schedule tick
# Retention. The guest contract is a 7-day window (ADR-001), so a posting older
# than that is not servable and only costs storage. Closed postings get a short
# grace so a board that flickers does not lose its rows, then go too.
MAX_INVENTORY_AGE_DAYS = _env_int("JOB_INVENTORY_MAX_AGE_DAYS", 7)
#: Intern and entry postings are kept 30 days, everything else 7 (product
#: decision 2026-10-02). Cross-matching an early-career candidate against 100
#: entry-level roles taken straight from employers' boards, 93 were missing:
#: still open, but published more than 7 days earlier. New-grad roles stay
#: open for weeks; the 7-day window was cutting most of them.
EARLY_CAREER_LEVELS = frozenset({"intern", "entry"})
EARLY_CAREER_MAX_AGE_DAYS = _env_int("JOB_INVENTORY_EARLY_CAREER_MAX_AGE_DAYS", 30)


def max_age_days_for(seniority: Any, *, origin: Any = None) -> int:
    """Muse supplies full descriptions. Keep them for the longer board window."""
    if origin == "muse" or str(seniority or "").strip().lower() in EARLY_CAREER_LEVELS:
        return max(EARLY_CAREER_MAX_AGE_DAYS, MAX_INVENTORY_AGE_DAYS)
    return MAX_INVENTORY_AGE_DAYS
RETENTION_DAYS_AFTER_CLOSE = _env_int("JOB_INVENTORY_RETENTION_DAYS", 2)
#: Rows closed per `update_many` in `expire_aged_postings`. Bounded so one
#: statement cannot sit on the collection for an unbounded stretch; the sweep
#: loops until its own `limit` is reached.
_EXPIRE_BATCH = 5000
#: A posting first seen when it is ALREADY older than the window - a board that
#: keeps listing a requisition it opened a month ago - is kept this long anyway.
#: Its natural expiry is in the past, so without a floor the TTL monitor would
#: delete it within a minute and the next crawl would insert it again: a JD
#: fetch, an S3 write and a parse on every crawl cycle, for a row nobody can be
#: shown. A day bounds that to one re-insert a day, which is what the old daily
#: sweep did, at the cost of holding at most one day of such rows.
RELISTED_MIN_LIFETIME_HOURS = _env_int("JOB_INVENTORY_RELISTED_MIN_HOURS", 24)
#: How long the identity of a deleted posting is remembered (`posting_sightings`).
#: The posting row itself is deleted by the retention TTL while the board may
#: still be listing it; this is what lets the NEXT crawl recognise it. Longer
#: than any retention window, refreshed on every re-insert.
SIGHTING_RETENTION_DAYS = _env_int("JOB_INVENTORY_SIGHTING_DAYS", 120)
SIGHTINGS_INDEX_NAME = "ttl_sighting_expire_at"
# `job_ingestion_runs` log retention. One row per shard run, and the shard
# count is high enough (48 Workday + 64 career-pages + 48 Oracle + 96 iCIMS)
# that 30 days accumulated 172,414 rows / 78 MiB purely to answer "what did the
# crawler do". Two weeks still covers every debugging question anyone has
# actually asked of it - a shard that has been failing longer than that is a
# standing problem, not something reconstructed from a run log.
RUN_RETENTION_DAYS = _env_int("JOB_INGEST_RUN_RETENTION_DAYS", 14)
# How much JD text stays in Mongo once the body is safely in S3. Zero by
# default: the scorer reads `requirements`, and tailoring resolves the body
# from object storage, so an inline copy buys nothing and costs a lot.
INVENTORY_DESCRIPTION_CHARS = _env_int("JOB_INVENTORY_DESCRIPTION_CHARS", 0)
BACKOFF_BASE_SECONDS = 60
BACKOFF_MAX_SECONDS = 6 * 3600

_MAX_DESCRIPTION_CHARS = 40000
_MAX_TITLE_CHARS = 300
_HEX_RE = re.compile(r"^[0-9a-f]{8,64}$")


# ---------------------------------------------------------------------------
# Collections (module scope client reuse via the DBConnect singleton)
# ---------------------------------------------------------------------------

def _db():
    return DBConnect().get_db()


def _postings():
    return _db().job_postings


def _sightings():
    return _db().posting_sightings


def _source_state():
    return _db().job_source_state


def _runs():
    return _db().job_ingestion_runs


def _snapshots():
    return _db().job_match_snapshots


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ---------------------------------------------------------------------------
# Sanitization helpers - nothing untrusted reaches a filter unfiltered
# ---------------------------------------------------------------------------

def _safe_str(value: Any, max_length: int = 500) -> str:
    """Equality-position guard. Non-strings collapse to "" so a dict can never
    smuggle a Mongo operator into a filter, and $-prefixes are stripped."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return InputSanitizer.sanitize_mongo_query(str(value))[:max_length]


def _safe_key(value: Any, max_length: int = 200) -> str:
    """Slug form used for identity/lookup keys (source, employer_id, ...).
    Only [a-z0-9-] survives, so no key can carry a "." (dotted field path) or
    a "$" (operator position)."""
    raw = _safe_str(value, max_length).lower()
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", raw)).strip("-")


def _safe_family(value: Any, max_length: int = 40) -> str:
    """Equality-position guard for taxonomy values (`role_family`, `seniority`).

    Separate from `_safe_key` because `_safe_key` rewrites "_" to "-", and the
    scorer's vocabulary is underscored ("software_engineering",
    "data_engineering", "customer_support"). Passing a family through
    `_safe_key` on ONE side of the query silently stored
    "software-engineering" while retrieval asked for the same string re-mangled
    from a different input, so multi-word families could never match. The
    injection posture is unchanged: "." and "$" still cannot survive, so no
    value here can reach an operator position or a dotted field path.
    """
    raw = _safe_str(value, max_length).lower()
    return re.sub(r"_+", "_", re.sub(r"[^a-z0-9_]+", "_", raw)).strip("_")


def _safe_display(value: Any, max_length: int = 200) -> str:
    """Guard for fields that are DISPLAYED, never filtered on.

    Critically NOT `_safe_str`. That routes through
    `InputSanitizer.sanitize_mongo_query`, which rewrites "." to "_" to stop
    dotted-field-path traversal. That is exactly right for a value heading into
    a query filter and actively destructive for content:

        "Acme, Inc."           -> "Acme, Inc_"
        "Sr. Software Engineer"-> "Sr_ Software Engineer"

    Control characters and length are still bounded, which is the whole threat
    surface for a value that only ever gets stored and rendered.
    """
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return InputSanitizer.sanitize_string(str(value), max_length)


def _safe_url(value: Any, max_length: int = 2000) -> str:
    """http(s) links, dots intact.

    The same "." to "_" rewrite turned every apply link into a dead host
    ("https://boards.greenhouse.io/..." -> "https://boards_greenhouse_io/..."),
    which would have shipped a broken Apply button on every single job card.
    Scheme is whitelisted here so a stored URL can never be javascript: or
    data:, mirroring `guest_service._safe_job_url` on the render side.
    """
    url = _safe_display(value, max_length).strip()
    if not url:
        return ""
    return url if url.lower().startswith(("http://", "https://")) else ""


def _safe_version(value: Any, max_length: int = 40) -> str:
    """Version strings keep their dots. Stored, compared for equality by the
    scorer, never placed in a Mongo filter - so the guard is a charset
    whitelist rather than the dotted-path stripper."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return re.sub(r"[^a-zA-Z0-9._\-]+", "", str(value))[:max_length]


def _safe_text(value: Any, max_length: int = _MAX_DESCRIPTION_CHARS) -> str:
    """Body text: stored, never used in an equality filter, so only length and
    control characters are bounded."""
    if value is None or isinstance(value, (dict, list, tuple, set)):
        return ""
    return InputSanitizer.sanitize_string(str(value), max_length)


def _safe_dt(value: Any) -> Optional[datetime]:
    if not isinstance(value, datetime):
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _safe_skills(values: Any, limit: int = 60) -> List[str]:
    from services.fit_score import canonical_stored_skill
    out: List[str] = []
    for v in (values or [])[:limit] if isinstance(values, (list, tuple)) else []:
        s = canonical_stored_skill(_safe_str(v, 80).lower().strip())
        if s and s not in out:
            out.append(s)
    return out


def _secondary_fields(payload):
    from services import opportunity_recall as recall
    out = {}
    for key, allowed in (("duty_families", recall.FAMILIES), ("duty_tracks", recall.TRACKS),
                         ("mandatory_checks", recall.CHECKS)):
        values = payload.get(key)
        if isinstance(values, list):
            clean = sorted({v for v in values[:24] if isinstance(v, str) and v in allowed})
            if clean:
                out[key] = clean
    return out


def _safe_jd_block(block: Any) -> Dict[str, Any]:
    """`jd_profile.read_fields` output, rebuilt key by key for storage.

    Nothing here reaches a filter, so `evidence` keeps its punctuation (the
    query sanitizer would strip the dots from "U.S."). Only the sponsorship
    quote is stored: this runs on every posting and the cluster is small, and
    the other quotes can be re-read from the body by `jd_profile.build`.
    """
    jd = block if isinstance(block, dict) else {}
    if not jd:
        return {}
    sponsorship = jd.get("sponsorship") if isinstance(jd.get("sponsorship"), dict) else {}
    authorization = jd.get("authorization") if isinstance(jd.get("authorization"), dict) else {}
    education = jd.get("education") if isinstance(jd.get("education"), dict) else {}
    experience = jd.get("experience") if isinstance(jd.get("experience"), dict) else {}
    groups = jd.get("skill_alternatives")
    hint = jd.get("level_hint") if isinstance(jd.get("level_hint"), dict) else {}
    hint_level = _safe_family(hint.get("level"), 20)
    return {
        "v": _safe_version(jd.get("v")),
        "sponsorship": {"status": _safe_family(sponsorship.get("status"), 20),
                        "evidence": str(sponsorship.get("evidence") or "")[:200]},
        "authorization": {"requirement": _safe_family(authorization.get("requirement"), 40)},
        "education": {
            "min_level": int(education.get("min_level") or 0),
            **({"masters_waives_years": True} if education.get("masters_waives_years") is True else {}),
            "preferred_level": int(education.get("preferred_level") or 0),
            "fields": _safe_skills(education.get("fields"), limit=6),
            "equivalent_experience_accepted":
                bool(education.get("equivalent_experience_accepted")),
        },
        "experience": {"min_years": experience.get("min_years"),
                       "max_years": experience.get("max_years"),
                       "preferred_years": experience.get("preferred_years")},
        "clearance_level": _safe_family(jd.get("clearance_level"), 20),
        "certifications": _safe_skills(jd.get("certifications"), limit=10),
        "additional_skills": _safe_skills(jd.get("additional_skills"), limit=20),
        "employment_type": _safe_family(jd.get("employment_type"), 20),
        "skill_alternatives": [_safe_skills(g, limit=10)
                               for g in (groups if isinstance(groups, list) else [])[:8]],
        # Read since v15 but never STORED until v17: this allowlist rebuilt the
        # block without it, so not one of 39,229 board cards (2026-11-17) ever
        # carried the "Likely Senior" estimate the reader found.
        "level_hint": ({"level": hint_level, "basis": str(hint.get("basis") or "")[:200]}
                       if hint_level else None),
    }


# ---------------------------------------------------------------------------
# Normalization
# ---------------------------------------------------------------------------

def normalize_title(title: Any) -> str:
    """Lowercased, de-noised title used for grouping and equality lookups."""
    t = _safe_str(title, _MAX_TITLE_CHARS).lower()
    t = re.sub(r"\(.*?\)", " ", t)                  # trailing "(Remote)" etc.
    t = re.sub(r"[^a-z0-9+#/ .-]+", " ", t)
    t = re.sub(r"\b(job|req|requisition)?\s*id[:# ]*\w+\b", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def role_family_of(title: Any) -> str:
    """Role family, from the SAME taxonomy the scorer uses.

    This deliberately does NOT use `pipeline_intel_service._role_family`. That
    taxonomy has 13 families and is tech-only ("swe", "backend", "cloud_devops",
    else "other"), while `fit_score.ROLE_FAMILIES` has 31 and covers the whole
    labour market ("nursing", "teaching", "skilled_trades", "accounting", ...).

    Writing one vocabulary and reading with the other is not a style question,
    it is a silent zero-results bug in both directions:

      * the scorer classifies a resume as `software_engineering` while the
        inventory stamped the posting `swe`, so an equality filter matches
        NOTHING; and
      * every non-technical posting is stamped `other`, so nurses, teachers and
        accountants never see a single result no matter how well they match.

    `fit_score.classify_role` also refuses to guess: it returns None rather than
    defaulting an unrecognised title into an engineering family, which is why
    "other" here means genuinely unclassified and is never used to exclude a
    posting from retrieval.
    """
    try:
        from services import fit_score
        family = fit_score.classify_role(normalize_title(title))
        # `normalize_title` strips the punctuation that separates a role from
        # the TEAM it sits on, and that separator is what tells "Software
        # Engineer, Test Frameworks & Tooling" (software) from "Tooling
        # Engineer" (a plant). So when the normalized title was vetoed into
        # hardware, the RAW title gets the casting vote - and only then, so
        # every other title is classified exactly as before.
        if family == "hardware_engineering":
            raw_family = fit_score.classify_role(title)
            if raw_family in fit_score._SOFTWARE_FAMILIES:
                family = raw_family
        return family or "other"
    except Exception:  # pragma: no cover - taxonomy unavailable
        return "other"


# `fit_score.LEVELS`, plus the "no marker anywhere" default. Read from
# fit_score rather than restated, because a band this module knows and the
# scorer does not (or the reverse) is a filter that silently matches nothing -
# which is exactly what "Junior" was until `fit_score.normalize_level` existed.
def _levels() -> Tuple[str, ...]:
    try:
        from services import fit_score
        return tuple(fit_score.LEVELS)
    except Exception:  # pragma: no cover - taxonomy unavailable
        return ("intern", "entry", "mid", "senior", "staff", "director",
                "executive")


SENIORITY_LEVELS = _levels()
# Not a level. The honest answer for a posting that states none.
SENIORITY_UNKNOWN = "unknown"


def seniority_of(title: Any, *, description: Any = "",
                 required_years: Any = None, employer: Any = None) -> str:
    """Seniority band, from `fit_score` so writer and reader agree.

    Reads the TITLE first, then the description, then the years the posting
    asks for - `fit_score.level_from_signals` owns that order. The title alone
    used to be the only input, and it left 134,467 of 284,416 live postings
    (47%) at `unknown` while `requirements.required_years` sat extracted on the
    very same document. "Minimum 2 years of experience" is the employer's own
    statement of the band; declining to read it is not caution, it is throwing
    away an answer we already have.

    Unmarked postings still return `unknown`, NOT `mid`. "Software Engineer"
    with no body and no stated years genuinely states no level, and defaulting
    it made two silent claims at once: it asserted a band the posting never
    stated, and - because RETRIEVAL filters on the stored value - it meant a
    candidate filtering for `entry` never saw a single unmarked posting while
    `mid` quietly absorbed everything unclassified.

    This is the same rule `role_family_of` documents for `other`: unknown means
    genuinely unclassified, and unknown is never used to exclude a posting from
    retrieval (`find_active_fresh` always ORs it in).
    """
    try:
        from services import fit_score, jd_level_evidence
        # Grouping strips accents, which can erase a stated rank ("sénior").
        raw = _safe_str(title, _MAX_TITLE_CHARS)
        use_raw = not raw.isascii() and jd_level_evidence.localized_title_level(raw.lower())
        level = fit_score.level_from_signals(
            raw if use_raw else normalize_title(raw), description=description,
            required_years=required_years)
        # The employer's own level code ("(L5)") is read off the RAW title:
        # `normalize_title` drops the parenthetical that carries it.
        if employer:
            years = fit_score._max_known(
                required_years,
                fit_score._required_years(fit_score._norm(description)) if description else None)
            level = fit_score.level_with_employer(level, title, employer, years)
        return level or SENIORITY_UNKNOWN
    except Exception:  # pragma: no cover
        return SENIORITY_UNKNOWN


def employer_id_of(name: Any) -> str:
    """Stable employer key. Legal suffixes are dropped so "Acme, Inc." and
    "Acme" collapse; this is identity for grouping, not a legal entity."""
    slug = _safe_key(name, 120)
    slug = re.sub(r"-(inc|llc|ltd|limited|corp|corporation|gmbh|plc|co)$", "", slug)
    return slug.strip("-")


#: Country spellings -> ISO 3166-1 alpha-2. Providers write whatever they
#: like: "USA", "United States", "US", "U.S.A.", "United States of America".
#: Storing the spelling and filtering on it means a country filter matches
#: the spelling the user's client happened to send and nothing else - which is
#: exactly why `{"locations.country": {"$in": ["usa"]}}` matched ZERO of the
#: 217,019 located postings: the request is lowercased and the stored value is
#: not. Normalising to a code fixes both halves at once.
_COUNTRY_ALIASES: Dict[str, str] = {}


def _fold(value: Any) -> str:
    """Lowercase, strip diacritics, keep only [a-z0-9].

    Location strings are international: "Türkiye", "München", "São Paulo",
    "Québec". Stripping non-ASCII without folding turns "türkiye" into
    "trkiye", which matches nothing - so the country of every accented
    spelling was unrecognisable.
    """
    import unicodedata
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^a-z0-9]+", "", text.lower())


def _alias(code: str, *names: str) -> None:
    _COUNTRY_ALIASES[code.lower()] = code
    for n in names:
        _COUNTRY_ALIASES[_fold(n)] = code


_alias("US", "usa", "u.s.", "u.s.a.", "united states", "united states of america",
       "america", "us of a")
_alias("CA", "canada", "can")
_alias("GB", "uk", "u.k.", "united kingdom", "great britain", "britain",
       "england", "scotland", "wales", "northern ireland", "gbr")
_alias("IE", "ireland", "republic of ireland", "irl")
_alias("DE", "germany", "deutschland", "deu", "ger")
_alias("FR", "france", "fra")
_alias("ES", "spain", "espana", "esp")
_alias("PT", "portugal", "prt")
_alias("IT", "italy", "italia", "ita")
_alias("NL", "netherlands", "the netherlands", "holland", "nld")
_alias("BE", "belgium", "bel")
_alias("CH", "switzerland", "che")
_alias("AT", "austria", "aut")
_alias("SE", "sweden", "swe")
_alias("NO", "norway", "nor")
_alias("DK", "denmark", "dnk")
_alias("FI", "finland", "fin")
_alias("PL", "poland", "pol")
_alias("CZ", "czechia", "czech republic", "cze")
_alias("RO", "romania", "rou")
_alias("HU", "hungary", "hun")
_alias("GR", "greece", "grc")
_alias("IN", "india", "ind", "bharat")
_alias("CN", "china", "prc", "chn", "peoples republic of china")
_alias("JP", "japan", "jpn")
_alias("KR", "south korea", "korea", "republic of korea", "kor")
_alias("SG", "singapore", "sgp")
_alias("MY", "malaysia", "mys")
_alias("TH", "thailand", "tha")
_alias("VN", "vietnam", "viet nam", "vnm")
_alias("PH", "philippines", "phl")
_alias("ID", "indonesia", "idn")
_alias("TW", "taiwan", "twn")
_alias("HK", "hong kong", "hkg")
_alias("AU", "australia", "aus")
_alias("NZ", "new zealand", "nzl")
_alias("IL", "israel", "isr")
_alias("AE", "uae", "united arab emirates", "are")
_alias("SA", "saudi arabia", "sau")
_alias("TR", "turkey", "turkiye", "tur")
_alias("ZA", "south africa", "zaf")
_alias("EG", "egypt", "egy")
_alias("NG", "nigeria", "nga")
_alias("KE", "kenya", "ken")
_alias("BR", "brazil", "brasil", "bra")
_alias("MX", "mexico", "mex")
_alias("AR", "argentina", "arg")
_alias("CL", "chile", "chl")
_alias("CO", "colombia", "col")
_alias("PE", "peru", "per")
_alias("CR", "costa rica", "cri")
_alias("UY", "uruguay", "ury")
_alias("UA", "ukraine", "ukr")
_alias("RS", "serbia", "srb")
_alias("BG", "bulgaria", "bgr")
_alias("HR", "croatia", "hrv")
_alias("EE", "estonia", "est")
_alias("LV", "latvia", "lva")
_alias("LT", "lithuania", "ltu")
_alias("PK", "pakistan", "pak")
_alias("BD", "bangladesh", "bgd")
_alias("LK", "sri lanka", "lka")


#: Region tokens `normalize_location` must not promote to a country - every US
#: state code, plus "in" (Indiana or India; see the comment at the use).
_STATE_LIKE_REGIONS = frozenset(us_geo._STATE_CODES) | {"in"}


#: Separators between several places written in one location string.
_MULTI_PLACE_SPLIT = re.compile(r"\s*(?:;|\||\u2022|\s/\s)\s*")


def _is_state_or_province(value: Any) -> bool:
    v = str(value or "").strip().lower()
    if v in _STATE_LIKE_REGIONS:
        return True
    try:
        from services import location_country as lcm
        # Codes AND names: "Toronto, Ontario, CA" is Canada exactly as
        # "Toronto, ON, CA" is. Checking codes alone moved it to California.
        # Both patterns expect the name to FOLLOW a separator.
        padded = f", {v}"
        return (v in lcm._CA_PROVINCE_CODES
                or bool(lcm._CA_PROVINCE_NAME_RE.search(padded))
                or bool(us_geo._US_STATE_NAME_RE.search(padded)))
    except Exception:  # pragma: no cover
        return False


def normalize_country(value: Any) -> str:
    """Any country spelling -> ISO 3166-1 alpha-2, or "" when unrecognised.

    Returning "" for an unknown value is deliberate: inventing a code would
    put postings in a country they are not in, and an unrecognised country is
    a normalisation gap we can measure, not a fact about the job.
    """
    key = _fold(value)
    if not key:
        return ""
    return _COUNTRY_ALIASES.get(key, "")


def normalize_location(loc: Any) -> Dict[str, str]:
    """One location entry -> {raw, city, region, country, country_code, key}.

    `key` is the indexed equality form; `raw` preserves what the source
    actually said; `country_code` is the only field a country filter should
    ever read.
    """
    if isinstance(loc, dict):
        raw = _safe_display(loc.get("raw") or loc.get("name") or loc.get("text"), 200)
        city = _safe_display(loc.get("city"), 80)
        region = _safe_display(loc.get("region") or loc.get("state"), 80)
        country = _safe_display(loc.get("country"), 80)
    else:
        raw = _safe_display(loc, 200)
        city = region = country = ""
    # A board that lists several offices in ONE string - "San Francisco, CA;
    # Mountain View, CA", "Menlo Park, CA | New York, NY" - is read by its
    # FIRST place. Split on commas alone, the last piece ("CA") landed in the
    # country slot and the posting was filed in Canada (live, 2026-10-06: 15
    # of 128 roles missing from users' boards, Waymo and DoorDash among them).
    places = [p.strip() for p in _MULTI_PLACE_SPLIT.split(raw) if p.strip()] if raw else []
    if len(places) > 1 and not isinstance(loc, dict):
        # Prefer a US place when the list has one: "Toronto, ON; San
        # Francisco, CA" is a role a US candidate can take, and a US-only feed
        # that reads only "Toronto" hides it. Otherwise the first place.
        read = [normalize_location(p) for p in places[:6]]
        chosen = next((r for r in read if r["country_code"] == "US"), read[0])
        return {**chosen, "raw": raw}
    first = places[0] if places else raw
    if raw and not city:
        parts = [p.strip() for p in first.split(",") if p.strip()]
        if parts:
            city = _safe_display(parts[0], 80)
        if len(parts) > 1:
            region = region or _safe_display(parts[1], 80)
        if len(parts) > 2:
            last = parts[-1]
            # "Building 5, Santa Clara, CA" ends in a STATE. It is a country
            # only when the piece before it is itself a state or province
            # ("Toronto, ON, CA").
            if last.lower() in _STATE_LIKE_REGIONS \
                    and not _is_state_or_province(parts[-2]):
                region = _safe_display(last, 80)
            else:
                country = country or _safe_display(last, 80)
    # "Berlin, Germany" and "Remote, USA" are two-part strings whose SECOND
    # part is the country, not a region. Parsing them positionally filed the
    # country under `region` and left `country` empty, so every non-US
    # two-part location was uncountable.
    # A two-letter US STATE code is never promoted, even when it is also a
    # country code: "San Francisco, CA" is California, not Canada. Promoting
    # it filed 5,653 live US postings under CA/IL/CO/DE/ID/AR (2026-10-03) and
    # hid every one from US-only feeds. Left as a region, it reaches the
    # resolver below, which proves US first and still reads "Pune, IN" as
    # India from its foreign-city gazetteer. "in" joins the state list here
    # for the same reason `us_geo` keeps it out of its own: it is ambiguous,
    # and only the resolver has the evidence to settle it.
    if not country and region and normalize_country(region) \
            and region.strip().lower() not in _STATE_LIKE_REGIONS:
        country, region = region, ""
    code = normalize_country(country)
    # When the positional split left `country` empty — "CDMX", "Bangkok MSG
    # Headquarters", "DE-CELLE-…-STRASSE 1" — fall through to the evidence-
    # first resolver. Never invents a US default; returns "" when unresolved.
    if not code:
        from services import location_country as lcm
        code, _basis = lcm.resolve(
            {"raw": first or raw, "city": city, "region": region,
             "country": country, "country_code": ""})
    key = _safe_key("-".join(p for p in (city, region, country) if p), 160)
    return {"raw": raw, "city": city, "region": region, "country": country,
            "country_code": code, "key": key}


def normalize_locations(values: Any, limit: int = 12) -> List[Dict[str, str]]:
    """Bounded on purpose: a posting listing 400 offices must not grow an
    unbounded array inside the doc."""
    items = values if isinstance(values, (list, tuple)) else ([values] if values else [])
    out: List[Dict[str, str]] = []
    seen = set()
    for item in list(items)[: limit * 3]:
        norm = normalize_location(item)
        if not norm["raw"]:
            continue
        if norm["key"] in seen:
            continue
        seen.add(norm["key"])
        out.append(norm)
        if len(out) >= limit:
            break
    return out


#: Closed employment-type vocabulary. Everything else is `unknown`.
EMPLOYMENT_FULL_TIME = "full_time"
EMPLOYMENT_PART_TIME = "part_time"
EMPLOYMENT_CONTRACT = "contract"
EMPLOYMENT_TEMPORARY = "temporary"
EMPLOYMENT_INTERNSHIP = "internship"
EMPLOYMENT_VOLUNTEER = "volunteer"
EMPLOYMENT_UNKNOWN = "unknown"

EMPLOYMENT_TYPES: Tuple[str, ...] = (
    EMPLOYMENT_FULL_TIME, EMPLOYMENT_PART_TIME, EMPLOYMENT_CONTRACT,
    EMPLOYMENT_TEMPORARY, EMPLOYMENT_INTERNSHIP, EMPLOYMENT_VOLUNTEER,
    EMPLOYMENT_UNKNOWN,
)

#: Ordered longest-first at match time. Every pattern below is derived from a
#: value the LIVE inventory actually carries: 174,563 rows blank plus a tail of
#: 61+ distinct spellings — `fulltime`, `regular-full-time`, `ft-hourly-w-bn`,
#: `cdi` (contrat à durée indéterminée), `foh` (front of house), `sm`,
#: `career-service-exec`. An equality filter over that is not a filter.
_EMPLOYMENT_RULES: Tuple[Tuple[str, str], ...] = (
    (EMPLOYMENT_INTERNSHIP, r"intern(ship)?|co[\s\-]?op|apprentice|trainee|"
                            r"working student|werkstudent|praktikum|stage"),
    (EMPLOYMENT_VOLUNTEER, r"volunteer|unpaid|pro[\s\-]?bono"),
    (EMPLOYMENT_TEMPORARY, r"temp(orary)?|seasonal|casual|fixed[\s\-]?term|"
                           r"limited[\s\-]?duration|\bprn\b|per[\s\-]?diem|"
                           r"on[\s\-]?call|relief|\bcdd\b|befristet|interim|"
                           r"non[\s\-]?permanent|supplemental"),
    (EMPLOYMENT_CONTRACT, r"contract(or)?|freelance|consultant|c2c|corp[\s\-]?to|"
                          r"\bw2\b|1099|agency|\bsow\b|contingent"),
    (EMPLOYMENT_PART_TIME, r"part[\s\-]?time|\bpt\b|teilzeit|halftime|"
                           r"half[\s\-]?time|reduced hours"),
    (EMPLOYMENT_FULL_TIME, r"full[\s\-]?time|\bft\b|permanent|regular|\bcdi\b|"
                           r"festanstellung|vollzeit|salaried|salary|exempt|"
                           r"employee|staff position|indeterminate|"
                           r"ind[\s\-]?termin"),
)

_EMPLOYMENT_PATTERNS = tuple(
    (label, re.compile(pattern, re.IGNORECASE)) for label, pattern in _EMPLOYMENT_RULES)


def normalize_employment_type(value: Any, *, title: Any = None) -> str:
    """Provider spelling -> one of `EMPLOYMENT_TYPES`.

    Order matters and is INTENT-first, not frequency-first: "Temporary
    Full-Time" is temporary, "Full-Time Internship" is an internship, and
    "Full-Time Permanent Contract" is a contract. Reading the full-time token
    first would collapse all three into the same bucket.

    An unrecognised spelling returns `unknown` rather than a guess. `foh`,
    `sm` and `career-service-exec` are department and grade codes that name no
    employment type at all, and inventing one for them would put a filter in
    front of a user that quietly excludes real jobs.
    """
    blob = f"{value or ''} {title or ''}"
    if not blob.strip():
        return EMPLOYMENT_UNKNOWN
    for label, pattern in _EMPLOYMENT_PATTERNS:
        if pattern.search(blob):
            return label
    return EMPLOYMENT_UNKNOWN


def normalize_work_mode(value: Any, *, title: Any = None, locations: Any = None,
                        description: Any = None) -> str:
    """Provider signal -> remote / hybrid / onsite / unknown.

    `description` is read LAST and only for explicit phrases, because 96.1% of
    the live inventory states no work mode and the gap is ours, not the
    employer's. Widening the signal is the right fix; guessing "onsite"
    because a posting names a city is not — a posting can be remote and still
    name the office it reports to.
    """
    blob = " ".join(
        str(x or "") for x in (value, title, locations if isinstance(locations, str) else "")
    ).lower()
    if "hybrid" in blob or "flex office" in blob or "flexible office" in blob:
        return WORK_MODE_HYBRID
    if ("remote" in blob or "work from home" in blob or "wfh" in blob
            or "telework" in blob or "telecommut" in blob or "distributed" in blob
            or "anywhere" in blob or "home based" in blob or "home-based" in blob):
        return WORK_MODE_REMOTE
    if ("on-site" in blob or "onsite" in blob or "on site" in blob
            or "in office" in blob or "in-office" in blob or "in person" in blob
            or "in-person" in blob):
        return WORK_MODE_ONSITE

    body = str(description or "")[:6000].lower()
    if body:
        if re.search(r"\bhybrid\b"
                     r"|\d\s*days?\s*(?:per|a)\s*week\s*in\s*(?:the\s*)?office"
                     r"|in\s*(?:the\s*)?office\s*\d\s*days?"
                     r"|days?\s*(?:per|a)?\s*week\s*(?:in|on)[\s-]?site"
                     r"|days? in office", body):
            return WORK_MODE_HYBRID
        if re.search(r"\b(fully|100%|entirely)\s+remote\b|\bremote[- ]first\b|"
                     r"\bwork from home\b|\bthis (?:is|role is) a remote\b|"
                     r"\bremote (?:position|role|opportunity)\b", body):
            return WORK_MODE_REMOTE
        if re.search(r"\b(?:fully )?on[- ]?site\b|\bin[- ]office (?:role|position)\b|"
                     r"\bthis role is on[- ]?site\b|\brequires? (?:you to be )?on[- ]?site\b",
                     body):
            return WORK_MODE_ONSITE
    return WORK_MODE_UNKNOWN


def compute_content_hash(
    *,
    employer_id: str,
    title_normalized: str,
    description_text: str,
    locations: Optional[List[Dict[str, str]]] = None,
    employment_type: str = "",
) -> str:
    """Digest of everything that changes what the posting MEANS.

    Deliberately EXCLUDES last_seen_at, posted_at and any counter, so
    re-observing an unchanged posting produces the same hash and does not
    trigger a re-parse. Whitespace is collapsed so cosmetic re-rendering by an
    ATS does not read as a content change."""
    loc_key = "|".join(sorted((l or {}).get("key", "") for l in (locations or [])))
    body = re.sub(r"\s+", " ", (description_text or "")).strip().lower()
    payload = "\x1f".join([
        (employer_id or "").strip().lower(),
        (title_normalized or "").strip().lower(),
        (employment_type or "").strip().lower(),
        loc_key,
        body,
    ])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def apply_url_key(url: Any) -> str:
    """Normalized ORIGINAL application URL - see `posting_identity.apply_url_key`.

    Lives beside `canonical_url_key` so every URL rule in the inventory has one
    home; the implementation is the pure, import-light shared module so the
    daily pipeline and the feeds can use it without pulling in pymongo.
    """
    from services.posting_identity import apply_url_key as _key
    return _key(url)


def canonical_url_key(url: Any) -> str:
    """A URL reduced to what identifies the POSTING, not the click.

    Two rows are the same opening when they point at the same requisition, and
    they routinely differ only by a tracking parameter, a scheme, a `www.`, a
    trailing slash, or host case. Comparing raw `canonical_url` therefore
    under-counts duplicates: measured on live inventory, 733 exact-URL
    duplicate groups exist even before normalization, and normalizing finds
    more.

    `gh_jid` USED to be stripped here as tracking. It is the Greenhouse job id
    on an employer-hosted board (`acme.com/careers?gh_jid=123`), so every job
    on such a board shared ONE key and therefore one `dedupe_group_id`, and the
    served dedupe showed one of them. It is now kept, as are `ashby_jid`,
    `token` and every other functional id; `jr_id` (an aggregator click id) is
    dropped. A URL that names no specific job - a generic portal such as
    `jobdiva.com/portal/?a=<company>` - returns "" for the same reason a
    partial key does: it would collapse unrelated postings.

    Returns "" when there is no usable URL - never a partial key.
    """
    key = apply_url_key(url)
    return f"https://{key}" if key else ""


def _title_group_key(title: Any) -> str:
    """Title reduced for VARIANT grouping (same role, many cities/reqs)."""
    t = str(title or "").lower()
    t = re.sub(r"[\(\[][^)\]]*[\)\]]", " ", t)
    t = re.sub(r"\b(?:req|job|requisition)\s*(?:id|#|no\.?)?\s*[:#]?\s*[a-z]{0,4}[-_]?\d{3,}\b",
               " ", t)
    t = re.sub(r"\b\d{3,}\b", " ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _hash_key(*parts: Any) -> str:
    blob = "|".join(str(p or "") for p in parts)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()[:24]


def compute_dedupe_identity(
    *,
    employer_id: str,
    ats: str,
    source: str,
    source_job_id: str,
    canonical_url: str,
    content_hash: str,
    title_normalized: str,
) -> Dict[str, str]:
    """`{dedupe_group_id, variant_group_id, canonical_url_key}`.

    The feed used to dedupe CLIENT-SIDE on `(employer_id, title_key,
    location_key)` computed from display strings, and it DROPPED the losers -
    so the same requisition reached through two sources lost the provenance of
    whichever copy sorted second, and a genuinely multi-city role lost every
    city but one with no record that it had them.

    Two ids, because they answer different questions:

    * `dedupe_group_id` - "is this the SAME posting?"  Strongest available
      identity wins, in this order:
        1. normalized canonical URL   - a requisition URL is the employer's
           own identifier for it
        2. (employer, ats, source requisition id) - the ATS's identifier
      Content (same employer, title, locations, body) is NOT identity: it
      fills `possible_duplicate_group_id`, a review hint, and never merges.
      A row with none of these gets its own group (its `job_id`), which is the
      safe default: failing to merge shows a duplicate, wrongly merging hides
      a real job.

    * `variant_group_id` - "is this the same ROLE at the same employer?"
      `(employer_id, title group key)`. This is what the location rollup
      collapses, and the members are kept as variants rather than deleted.
    """
    url_key = canonical_url_key(canonical_url)
    possible = ""
    if url_key:
        group = _hash_key("url", url_key)
    elif source_job_id:
        group = _hash_key("req", employer_id, ats or source, source_job_id)
    else:
        # Content alone is SUPPORTING evidence (identity-1.0.0): two postings
        # with the same employer, title, locations and body but no URL or
        # requisition id may be one job or two evergreen requisitions. They
        # are flagged for review, never merged.
        group = ""
        possible = _hash_key("content", content_hash) if content_hash else ""
    return {
        "dedupe_group_id": group,
        "possible_duplicate_group_id": possible,
        "variant_group_id": _hash_key("variant", employer_id,
                                      _title_group_key(title_normalized)),
        "canonical_url_key": url_key,
    }


def _board_kind_of(raw: Dict[str, Any]) -> str:
    """`"marketplace"` for a third-party aggregator board, else `"employer"`.

    A marketplace lists MANY employers' roles under one board, so the board's
    owner is not the job's employer. Getting this wrong is an
    employer-attribution error, not a cosmetic one: Jobgether alone carries
    1,806 core-tech postings that belong to other companies.
    """
    stated = str(raw.get("board_kind") or "").strip().lower()
    if stated in ("marketplace", "employer"):
        return stated
    try:
        from services.career_pages_catalog import is_marketplace_board
        if is_marketplace_board(raw):
            return "marketplace"
    except Exception:      # pragma: no cover - a catalog import must not break ingest
        pass
    return "employer"


def normalize_posting(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Fetcher payload -> canonical `job_postings` shape (no DB access).

    Every field is defaulted defensively: this collection has no schema
    enforcement, so the normalizer IS the schema.
    """
    raw = raw if isinstance(raw, dict) else {}
    source = _safe_key(raw.get("source"), 60)
    source_job_id = _safe_str(raw.get("source_job_id") or raw.get("job_id"), 200)
    employer_name = _safe_display(raw.get("employer_name") or raw.get("company"), 200)
    title_raw = _safe_display(raw.get("title") or raw.get("title_raw"), _MAX_TITLE_CHARS)
    title_normalized = normalize_title(title_raw)
    locations = normalize_locations(raw.get("locations") or raw.get("location"))
    description_text = _safe_text(raw.get("description_text") or raw.get("description"))
    employment_type = _safe_key(raw.get("employment_type"), 40)
    employer_id = _safe_key(raw.get("employer_id"), 120) or employer_id_of(employer_name)

    posted_at = _safe_dt(raw.get("posted_at"))
    confidence = _safe_key(raw.get("posted_at_confidence"), 20)
    if confidence not in (CONFIDENCE_EXACT, CONFIDENCE_RELATIVE, CONFIDENCE_UNKNOWN):
        confidence = CONFIDENCE_EXACT if posted_at else CONFIDENCE_UNKNOWN
    if posted_at is None:
        # ADR-001: never substitute now() for an unknown posting date.
        confidence = CONFIDENCE_UNKNOWN

    cost_class = _safe_key(raw.get("cost_class"), 10)
    if cost_class not in COST_CLASSES:
        cost_class = COST_CLASS_PAID  # fail CLOSED: unknown sources are not guest-eligible

    # The hash is ALWAYS over the full body, never the stored excerpt, so
    # offloading the text cannot change a posting's identity or spuriously
    # report a content change on the next crawl.
    content_hash = compute_content_hash(
        employer_id=employer_id,
        title_normalized=title_normalized,
        description_text=description_text,
        locations=locations,
        employment_type=employment_type,
    )

    doc = {
        "source": source,
        "source_job_id": source_job_id,
        "canonical_url": _safe_url(raw.get("canonical_url") or raw.get("url")),
        "employer_id": employer_id,
        "employer_name": employer_name,
        "title_raw": title_raw,
        "title_normalized": title_normalized,
        "role_family": _safe_family(raw.get("role_family")) or role_family_of(title_raw),
        "seniority": (_safe_family(raw.get("seniority"), 20)
                      or seniority_of(title_raw,
                                      description=description_text,
                                      required_years=(raw.get("requirements") or {}).get(
                                          "required_years")
                                      if isinstance(raw.get("requirements"), dict) else None,
                                      employer=employer_name)),
        "locations": locations,
        "work_mode": normalize_work_mode(
            raw.get("work_mode"), title=title_raw,
            locations=" ".join(l["raw"] for l in locations),
            description=description_text,
        ),
        "employment_type": employment_type,
        # The filterable form. `employment_type` keeps the provider's own
        # spelling because `compute_content_hash` digests it - rewriting it in
        # place would change every hash at once and re-parse the whole
        # inventory for a normalisation that changes no meaning.
        "employment_type_normalized": normalize_employment_type(
            employment_type, title=title_raw),
        "posted_at": posted_at,
        "raw_posted_text": _safe_display(raw.get("raw_posted_text") or raw.get("posted_text"), 120),
        "posted_at_confidence": confidence,
        "source_quality": _safe_key(raw.get("source_quality"), 20) or "unknown",
        "cost_class": cost_class,
        # Registry provenance, denormalized onto the posting so the feed tabs
        # can filter by industry / ATS / company without re-joining the
        # catalogs. Slug-safe: all three land in equality filters.
        "industry": _safe_key(raw.get("industry"), 40) or "other",
        "ats": _safe_key(raw.get("ats"), 30),
        "tenant": _safe_key(raw.get("tenant"), 120),
        # First-party employer board or third-party marketplace. The catalogs
        # have carried this since Jobgether was added and `_PROJECTION` has
        # always asked for it, but nothing on the write path ever stored it -
        # so it was None on all 225,095 active postings and every reader that
        # trusted the field alone saw a marketplace repost as an employer's own
        # posting. Derived from the row when the source did not say.
        "board_kind": _board_kind_of(raw),
        # Compensation, or absent. The description is offered as a fallback but
        # the result carries `confidence`, so a caller can tell an employer's
        # stated band from a number scraped out of prose. Absent is a real and
        # common answer - most postings do not disclose - and it is stored as a
        # missing field rather than a zero, because a zero would read as "this
        # job pays nothing" to every comparison downstream.
        "compensation": salary_normalizer.normalize(
            raw.get("compensation") or raw.get("salary") or raw.get("pay"),
            text=description_text,
        ),
        "normalization_version": NORMALIZATION_VERSION,
        "scoring_version": SCORING_VERSION,
        "content_hash": content_hash,
        "description_chars": len(description_text),
    }
    if doc["compensation"] is None:
        doc.pop("compensation")
    # Where the body is fetched from (a provider's detail URL, or an id). Kept
    # so a posting the listing no longer shows can still be fetched
    # (`job_ingest_worker._owed_backlog`). Absent = not told.
    # NOT `_safe_str`: that is the FILTER guard and turns "." into "_", which
    # stored "https://listings.jobs.gmu.edu/..." as "https://listings_jobs_gmu_edu/..."
    # (live, 2026-11-05). This value is stored and never reaches a filter.
    ref_raw = str(raw.get("detail_ref") or "")
    detail_ref = (_safe_url(ref_raw, 600) if ref_raw.lower().startswith(("http://", "https://"))
                  else _safe_display(ref_raw, 600))
    if detail_ref:
        doc["detail_ref"] = detail_ref

    # Provenance (CLAUDE-PROMPT D). Stored only when the provider SUPPLIED it -
    # absent means "not told", and an empty string on 400k rows would say
    # nothing while costing a field on every document.
    for field, aliases in (("source_url", ("source_url",)),
                           ("original_job_url", ("original_job_url",)),
                           ("canonical_apply_url", ("canonical_apply_url", "apply_url")),
                           ("requisition_id", ("requisition_id", "employer_requisition_id",
                                               "req_id"))):
        for alias in aliases:
            value = raw.get(alias)
            if value:
                doc[field] = (_safe_url(value) if field != "requisition_id"
                              else _safe_str(value, 120))
                break
        if field in doc and not doc[field]:
            doc.pop(field)
    # The normalized ORIGINAL application link (identity-1.0.0). What a
    # dismissal / an application is matched on when the same requisition comes
    # back under a different job_id. "" for a generic portal, by design.
    url_key = apply_url_key(doc.get("canonical_apply_url") or doc.get("original_job_url")
                            or doc["canonical_url"])
    if url_key:
        doc["apply_url_key"] = url_key

    # Body offload. The matching path scores off `requirements`, never the raw
    # text, so a JD in Mongo is dead weight on a shared-tier cluster. Push it to
    # S3 under its content hash and keep only a pointer. If S3 is unavailable
    # (local dev, or a transient failure) we keep the body inline instead: a
    # bigger document is strictly better than a posting that can never be
    # tailored against.
    stored_body = description_text[:INVENTORY_DESCRIPTION_CHARS] \
        if INVENTORY_DESCRIPTION_CHARS > 0 else ""
    ref = None
    if description_text:
        try:
            from services import job_content_store
            ref = job_content_store.put_jd(content_hash, description_text)
        except Exception as exc:  # pragma: no cover - storage must not break ingest
            logger.warning("normalize_posting: JD offload failed (%s); keeping inline",
                           type(exc).__name__)
            ref = None
    doc["description_ref"] = ref
    doc["description_text"] = stored_body if ref else description_text

    # Canonical dedupe identity. Computed here so every reader agrees, rather
    # than each surface re-deriving it from display strings.
    doc.update(compute_dedupe_identity(
        employer_id=employer_id,
        ats=doc["ats"], source=source, source_job_id=source_job_id,
        canonical_url=doc["canonical_url"], content_hash=content_hash,
        title_normalized=title_raw,
    ))

    # Tech-occupation classification (ADR-005). Stored ALONGSIDE the legacy
    # `role_family` rather than replacing it: every existing index and read
    # path uses the old key, and a same-day cutover would take the feed down.
    # Full body, because the ambiguous titles this exists to resolve
    # ("Technology Analyst", "Member of Technical Staff") are resolvable only
    # from the description - and the body is available HERE and nowhere
    # downstream, since it is offloaded to S3 on the next line.
    try:
        from services import tech_taxonomy
        doc["tech"] = tech_taxonomy.classify(
            title_raw,
            description=description_text,
            department=raw.get("department") or raw.get("category") or "",
            skills=(raw.get("requirements") or {}).get("skills")
            if isinstance(raw.get("requirements"), dict) else None,
            requirements=raw.get("requirements")
            if isinstance(raw.get("requirements"), dict) else None,
        ).to_doc()
    except Exception as exc:  # pragma: no cover - ingest must never fail on this
        logger.warning("normalize_posting: tech classification failed (%s)",
                       type(exc).__name__)
        doc["tech"] = {"tech_scope": "unknown",
                       "taxonomy_version": "error",
                       "classification_confidence": 0.0}
    from services import posting_level_evidence
    evidence = posting_level_evidence.read(doc, description_text)
    if evidence and raw.get("seniority") in (None, "", SENIORITY_UNKNOWN):
        doc["level_evidence"] = evidence
        doc["seniority"] = evidence["level"]
        if evidence["years"] is not None:
            doc["tech"]["required_years_min"] = evidence["years"]
    # ONE level per posting: the card reads `tech.seniority`, the filter reads
    # `seniority`. `seniority` is the better-informed of the two here (it
    # knows the employer's own level codes), so the card mirrors it.
    if isinstance(doc.get("tech"), dict) and doc.get("seniority") not in (None, "", SENIORITY_UNKNOWN):
        doc["tech"]["seniority"] = doc["seniority"]
    # employer-policy-1.0.0: client-placement / task / talent-community
    # wording read from the FULL body here, because the body is offloaded to
    # S3 above and serve time never fetches it. Codes only, never prose.
    try:
        from services import posting_profile
        doc["posting_signals"] = posting_profile.signals_from_text(title_raw, description_text)
    except Exception as exc:  # pragma: no cover - ingest must never fail on this
        logger.warning("normalize_posting: posting signals failed (%s)", type(exc).__name__)
    return doc


# ---------------------------------------------------------------------------
# job_postings - idempotent write path
# ---------------------------------------------------------------------------

# Fields that identify the doc; never overwritten after insert.
_IDENTITY_FIELDS = ("source", "source_job_id")

#: Bound on `change_history` (first sighting, material content changes and
#: reposts, newest last). Older entries are dropped by `$slice`.
CHANGE_HISTORY_LIMIT = 10

#: A provider date that moves FORWARD by more than this is a repost, not a
#: re-render of the same date in another timezone.
REPOST_TOLERANCE = timedelta(hours=36)


def upsert_posting(
    raw: Dict[str, Any],
    *,
    run_id: Optional[str] = None,
    now: Optional[datetime] = None,
    muse_delivery: bool = False,
) -> Dict[str, Any]:
    """Idempotent upsert keyed on (source, source_job_id) - the ONE stable
    identity for a posting.

    At-least-once delivery is assumed (ADR-003: Lambda self-invocation), so
    delivering the same posting twice must be indistinguishable from delivering
    it once. It is: the second call finds the same content_hash, refreshes
    last_seen_at / last_verified_at, and reports ``content_changed=False`` so
    the caller does not re-parse.

    Returns ``{job_id, created, content_changed, needs_parse, content_hash,
    reopened}``. ``needs_parse`` is the ONLY signal a caller should use to
    decide whether to spend an LLM extraction on this JD.
    """
    now = now or _now()
    doc = normalize_posting(raw)
    if not doc["source"] or not doc["source_job_id"]:
        raise ValueError("upsert_posting requires both source and source_job_id")

    key = {"source": doc["source"], "source_job_id": doc["source_job_id"]}

    # A LISTING-ONLY write never erases a stored description. Workday and
    # Greenhouse listings carry no body; a detail fetch over the per-shard cap
    # is deferred and the row arrives here with an empty one. `$set` used to
    # write that emptiness over the stored body - and over everything read
    # from it: the level, the work mode, the content hash the requirements are
    # guarded by. Measured 2026-10-02: 59,454 active postings had lost their
    # description this way, because every version bump sends the whole
    # inventory through the deferred path at once. A posting we already know
    # is only refreshed as still live; the next detail fetch replaces it.
    #
    # The same holds for a listing TEASER arriving over a fetched body. A
    # version bump defers most detail fetches at once, and the teaser those
    # rows carry is a real, non-empty string - it would replace a 6,000
    # character description with a 130 character one and nothing would notice.
    body_state = raw.get("body_state") if raw.get("body_state") in ("full", "teaser") else None
    teaser = body_state == "teaser"
    if not _has_body(doc) or teaser:
        existing = _postings().find_one(
            key, {"job_id": 1, "content_hash": 1, "status": 1, "purge_at": 1,
                  "description_ref": 1, "description_text": 1, "requirements": 1,
                  "body_state": 1, "description_chars": 1})
        # "Longer" covers bodies fetched before `body_state` was recorded.
        if existing and _has_body(existing) and (
                not _has_body(doc)
                or existing.get("body_state") == "full"
                or int(existing.get("description_chars") or 0)
                > int(doc.get("description_chars") or 0)):
            reopened = bool(existing.get("status") in CLOSED_STATUSES
                            or existing.get("purge_at") is not None)
            seen = {"status": STATUS_ACTIVE, "active": True, "last_seen_at": now,
                    "last_verified_at": now, "updated_at": now}
            if run_id:
                seen["last_ingest_run_id"] = _safe_str(run_id, 64)
            _postings().update_one(key, {"$set": seen, "$unset": {"purge_at": ""}})
            prev_req = existing.get("requirements") or {}
            return {
                "job_id": existing.get("job_id"),
                "created": False,
                "content_changed": False,
                "needs_parse": bool(
                    not prev_req
                    or prev_req.get("source_content_hash") != existing.get("content_hash")
                    or prev_req.get("extractor_version") != EXTRACTOR_VERSION),
                "reopened": reopened,
                "content_hash": existing.get("content_hash"),
                "kept_stored_body": True,
            }

    mutable = {k: v for k, v in doc.items() if k not in _IDENTITY_FIELDS}
    # Set provenance atomically so a crash cannot leave a Muse-supplied body
    # eligible for an outbound probe. Never accept this flag from a payload.
    if muse_delivery and doc["source"] == "workday":
        doc["origin"] = mutable["origin"] = "muse"
    # A write that knows no date must not erase one we know (ADR-001 says an
    # unknown date is never INVENTED; it must not be invented as "unknown"
    # either). Undated: the date fields are set on insert only.
    undated_on_insert: Dict[str, Any] = {}
    if doc.get("posted_at") is None:
        for field in ("posted_at", "posted_at_confidence", "raw_posted_text"):
            undated_on_insert[field] = mutable.pop(field, None)
    if body_state:
        mutable["body_state"] = body_state
    mutable.update({
        "status": STATUS_ACTIVE,
        "active": True,
        "last_seen_at": now,
        "last_verified_at": now,
        "updated_at": now,
    })
    if run_id:
        mutable["last_ingest_run_id"] = _safe_str(run_id, 64)

    # The canonical employer, when — and ONLY when — the board carries
    # owner-verified evidence naming one employer. `employer_id` above is
    # untouched: it is the slug three production indexes key on, and the whole
    # point of the canonical field is that it can be absent without breaking a
    # single existing reader. An unattributable board actively CLEARS the
    # field, because a stale attribution the evidence no longer supports is
    # worse than none. See `services/canonical_employer.py`.
    unset = {"purge_at": ""}
    try:
        from services import canonical_employer as _ce
        stamp, clear = _ce.stamp_fields(doc)
        mutable.update(stamp)
        for field in clear:
            unset[field] = ""
    except Exception as exc:      # pragma: no cover - attribution is additive
        logger.debug("upsert_posting: canonical attribution unavailable: %s", exc)

    update = {
        "$set": mutable,
        "$setOnInsert": {
            **undated_on_insert,
            "change_history": [{"event": "first_seen", "content_hash": doc["content_hash"],
                                "seen_at": now}],
            "job_id": posting_job_id(doc["source"], doc["source_job_id"]),
            "first_seen_at": now,
            "requirements": None,
            "closed_at": None,
            "closed_reason": None,
            # ON INSERT ONLY. In `$set` a re-crawl would hand a pinned posting
            # its expiry back, and the TTL index would delete a job somebody
            # applied to. See `retention_expiry`.
            "expire_at": retention_expiry(doc.get("posted_at"), now, doc.get("seniority"),
                                          origin=doc.get("origin")),
        },
        # A posting re-observed as live must NOT keep a retention stamp.
        # (purge_at is absent from $set, so there is no operator conflict.)
        "$unset": unset,
    }
    if teaser and raw.get("detail_attempted"):
        # Counted so a detail that never arrives stops being asked for - under
        # the route revision it was asked by (`AtsProvider.detail_revision`).
        if raw.get("detail_misses_restart"):
            # The first miss under a FIXED route: the old count was the old
            # route's, so this one starts a new count rather than adding to it.
            update["$set"]["detail_misses"] = 1
        else:
            update["$inc"] = {"detail_misses": 1}
        try:
            update["$set"]["detail_revision"] = max(1, int(raw.get("detail_revision") or 1))
        except (TypeError, ValueError):
            update["$set"]["detail_revision"] = 1
        retry_at = _safe_dt(raw.get("detail_next_at"))
        if retry_at is not None:
            update["$set"]["detail_next_at"] = retry_at
    elif body_state == "full":
        # A body arrived: nothing is owed, so nothing is scheduled - and the
        # posting is plainly not gone.
        update["$unset"]["detail_next_at"] = ""
        update["$unset"]["detail_gone_at"] = ""

    try:
        before = _postings().find_one_and_update(
            key, update, upsert=True, return_document=ReturnDocument.BEFORE
        )
    except DuplicateKeyError:
        # Concurrent first-insert for the same key: the unique index did its
        # job. Retry once WITHOUT upsert - the doc now exists.
        before = _postings().find_one_and_update(
            key, update, return_document=ReturnDocument.BEFORE
        )

    created = before is None
    prev_hash = (before or {}).get("content_hash")
    content_changed = bool(created or prev_hash != doc["content_hash"])
    reopened = bool(before and (before.get("status") in CLOSED_STATUSES
                                or before.get("purge_at") is not None))

    if created:
        job_id = _postings().find_one(key, {"job_id": 1}).get("job_id")
        job_id = _resume_sighting(key, job_id, doc, now) or job_id
    else:
        job_id = before.get("job_id")
        _keep_publication_and_record_changes(key, before, doc, now, content_changed)

    prev_req = (before or {}).get("requirements") or {}
    needs_parse = bool(
        content_changed
        or not prev_req
        or prev_req.get("source_content_hash") != doc["content_hash"]
        or prev_req.get("extractor_version") != EXTRACTOR_VERSION
    )

    # The unchanged listing can be less informative than its full parse.
    # No parser will run again here, so restore the filter and card fields
    # only if this body, its parsed band and the unknown listing still match.
    if before and before.get("level_evidence") and not doc.get("level_evidence"):
        from services import posting_level_evidence
        evidence = posting_level_evidence.current({**doc, "level_evidence": before["level_evidence"]})
        guard = {**key, "content_hash": doc["content_hash"], "level_evidence": before["level_evidence"]}
        if not evidence:
            # A URL or title change need not change a normalized content hash.
            # Discard the old enriched profile only if no newer parse arrived.
            needs_parse = True
            _postings().update_one(
                {**guard, "requirements": before.get("requirements"),
                 "canonical_url": doc["canonical_url"], "title_raw": doc["title_raw"]},
                {"$unset": {"level_evidence": ""}, "$set": {"requirements": None}},
            )
        elif doc["seniority"] == SENIORITY_UNKNOWN:
            # A teaser can have verified qualifications even before it has
            # a stored description and a requirements profile.
            restore = {"seniority": evidence["level"], "tech.seniority": evidence["level"]}
            if evidence["years"] is not None:
                restore["tech.required_years_min"] = evidence["years"]
            _postings().update_one({**guard, "seniority": SENIORITY_UNKNOWN}, {"$set": restore})
    level = prev_req.get("job_level")
    if not needs_parse and doc.get("seniority") == SENIORITY_UNKNOWN and level in SENIORITY_LEVELS:
        recovered = {"seniority": level}
        if isinstance(doc.get("tech"), dict):
            recovered["tech.seniority"] = level
            if prev_req.get("required_years") is not None:
                recovered["tech.required_years_min"] = prev_req["required_years"]
        _postings().update_one(
            {**key, "content_hash": doc["content_hash"], "seniority": SENIORITY_UNKNOWN,
             "requirements.source_content_hash": doc["content_hash"],
             "requirements.extractor_version": EXTRACTOR_VERSION,
             "requirements.job_level": level,
             "requirements.required_years": prev_req.get("required_years")},
            {"$set": recovered},
        )

    return {
        "job_id": job_id,
        "created": created,
        "content_changed": content_changed,
        "needs_parse": needs_parse,
        "reopened": reopened,
        "content_hash": doc["content_hash"],
    }


def _keep_publication_and_record_changes(key: Dict[str, Any], before: Dict[str, Any],
                                         doc: Dict[str, Any], now: datetime,
                                         content_changed: bool) -> None:
    """Second, rare write after an update of an EXISTING posting.

    * A provider date that moved FORWARD is a repost: the original
      publication date is restored and the new one kept as `reposted_at`,
      unless the stored date was only an estimate (relative / unknown) and
      the new one is exact - then the exact date is the better fact.
    * A material content change or a repost appends to `change_history`
      (bounded to `CHANGE_HISTORY_LIMIT`).

    Only runs a write when one of those happened, so an unchanged re-crawl
    costs nothing extra. Best-effort: a failure leaves the main upsert intact.
    """
    restore: Dict[str, Any] = {}
    events: List[Dict[str, Any]] = []
    old_at = _safe_dt(before.get("posted_at"))
    new_at = doc.get("posted_at")
    if old_at is not None and new_at is not None:
        if old_at.tzinfo is None:
            old_at = old_at.replace(tzinfo=timezone.utc)
        if new_at.tzinfo is None:
            new_at = new_at.replace(tzinfo=timezone.utc)
        old_conf = before.get("posted_at_confidence")
        upgraded = (old_conf != CONFIDENCE_EXACT
                    and doc.get("posted_at_confidence") == CONFIDENCE_EXACT)
        if new_at - old_at > REPOST_TOLERANCE and not upgraded:
            restore = {"posted_at": old_at,
                       "posted_at_confidence": old_conf or CONFIDENCE_EXACT,
                       "reposted_at": new_at}
            events.append({"event": "reposted", "content_hash": doc["content_hash"],
                           "seen_at": now, "reported_posted_at": new_at})
    if content_changed:
        events.append({"event": "content_changed", "content_hash": doc["content_hash"],
                       "seen_at": now})
    if not (restore or events):
        return
    update: Dict[str, Any] = {}
    if restore:
        update["$set"] = restore
    if events:
        update["$push"] = {"change_history": {"$each": events,
                                              "$slice": -CHANGE_HISTORY_LIMIT}}
    try:
        _postings().update_one(key, update)
    except Exception as exc:      # pragma: no cover - history is additive
        logger.debug("upsert_posting: publication/history write failed: %s", exc)


def posting_job_id(source: str, source_job_id: str) -> str:
    """The `job_id` a posting is inserted with: a function of its identity.

    It was `uuid4()`, so a posting deleted by the retention TTL while its board
    still listed it came back on the next crawl as a DIFFERENT job: Rippling,
    JazzHR, iCIMS and Atlassian publish no date on the listing, an undated row
    expires `max_age_days_for` after it was first seen, and a requisition open
    for three weeks was reborn twice with a new id and "First seen today". The
    user saw it again under Today, and every reference held by the old id - a
    hidden card, a dismissal, an un-pinned save - no longer matched it.
    Same 32 hex characters as before, so no reader can tell the difference.
    """
    digest = hashlib.sha1(f"{source}\x1f{source_job_id}".encode("utf-8"))
    return digest.hexdigest()[:32]


def _resume_sighting(key: Dict[str, Any], job_id: str, doc: Dict[str, Any],
                     now: datetime) -> Optional[str]:
    """Remember a newly inserted posting; restore it if it was seen before.

    `posting_sightings` holds one tiny row per `(source, source_job_id)` that
    outlives the posting row. On a re-insert it gives back the ORIGINAL
    `first_seen_at` (so an undated requisition is not presented as new and its
    retention clock does not restart) and the ORIGINAL `job_id` (rows inserted
    before `posting_job_id` carry a random one). Returns the job id the row now
    has, or None when nothing changed. Best-effort: a failure here leaves the
    posting exactly as it was inserted, which is the old behaviour.
    """
    try:
        sid = f"{key['source']}\x1f{key['source_job_id']}"
        prior = _sightings().find_one_and_update(
            {"_id": sid},
            {"$setOnInsert": {"first_seen_at": now, "job_id": job_id},
             "$set": {"expire_at": now + timedelta(days=SIGHTING_RETENTION_DAYS),
                      "last_inserted_at": now}},
            upsert=True, return_document=ReturnDocument.BEFORE)
    except Exception as exc:      # pragma: no cover - identity memory is additive
        logger.debug("upsert_posting: sighting unavailable: %s", exc)
        return None
    if not prior:
        return None
    restore: Dict[str, Any] = {}
    first = _safe_dt(prior.get("first_seen_at"))
    if first is not None and first < now:
        restore["first_seen_at"] = first
        restore["expire_at"] = retention_expiry(
            doc.get("posted_at"), now, doc.get("seniority"), first_seen=first, origin=doc.get("origin"))
    old_id = _safe_str(prior.get("job_id"), 64)
    if old_id and old_id != job_id and not _postings().find_one(
            {"job_id": old_id}, {"_id": 1}):
        restore["job_id"] = old_id
    if not restore:
        return None
    try:
        _postings().update_one(dict(key, pinned={"$ne": True}), {"$set": restore})
    except Exception as exc:      # pragma: no cover
        logger.debug("upsert_posting: sighting restore failed: %s", exc)
        return None
    return restore.get("job_id")


def ensure_sightings_index() -> str:
    """TTL on `posting_sightings.expire_at`. Idempotent; see the watchdog."""
    return _sightings().create_index(
        [("expire_at", 1)], name=SIGHTINGS_INDEX_NAME, expireAfterSeconds=0)


def _has_body(doc: Dict[str, Any]) -> bool:
    """A stored or offloaded description, inline or by reference."""
    return bool((doc or {}).get("description_ref")
                or str((doc or {}).get("description_text") or "").strip())


OWED_DETAIL_INDEX = "owed_detail_backlog"
_OWED_INDEXED = False
#: What `job_ingest_worker._row_from_stored` needs to rebuild a listing row.
_OWED_PROJECTION = {
    "_id": 0, "source": 1, "source_job_id": 1, "title_raw": 1, "canonical_url": 1,
    "locations": 1, "posted_at": 1, "posted_at_confidence": 1, "raw_posted_text": 1,
    "employment_type": 1, "seniority": 1, "description_text": 1, "detail_ref": 1,
    "detail_misses": 1, "detail_revision": 1, "tenant": 1, "first_seen_at": 1,
    "detail_gone_at": 1,
}


def ensure_owed_detail_index() -> None:
    """Partial index over open postings still owed a body - a few thousand
    rows, not the inventory. Every query below names `status: active` and
    `body_state: teaser` by equality, which is what lets the planner PROVE it
    may use a partial index (see the note on partial filters in CLAUDE.md)."""
    global _OWED_INDEXED
    if _OWED_INDEXED:
        return
    try:
        _postings().create_index(
            [("source", 1), ("tenant", 1), ("first_seen_at", 1)],
            name=OWED_DETAIL_INDEX,
            partialFilterExpression={"status": STATUS_ACTIVE, "body_state": "teaser"})
    except Exception as exc:  # pragma: no cover - an index is an optimisation
        logger.warning("owed-detail index ensure failed: %s", type(exc).__name__)
    _OWED_INDEXED = True


def find_owed_details(source: str, tenants: List[str], *, now: datetime,
                      limit: int, member_keys: Optional[List[str]] = None
                      ) -> List[Dict[str, Any]]:
    """Open postings of these boards whose body is still owed and whose retry
    window has passed, OLDEST first - the ones the newest-first listing budget
    would otherwise never reach.

    `member_keys` narrows to postings whose id starts with one of them. A
    tenant alone is not a board: two members can share one (a Workday tenant
    with two sites, in two shards), and a shard that selects the other's
    postings skips them - and, oldest first, keeps selecting them, so they
    starved every newer posting behind them (2026-11-05: The Children's Place
    and Sea Mar, 270 owed postings never once attempted)."""
    if limit <= 0 or not tenants:
        return []
    ensure_owed_detail_index()
    query = {
        "status": STATUS_ACTIVE,
        "body_state": "teaser",
        "source": _safe_key(source, 60),
        "tenant": {"$in": [_safe_key(t, 120) for t in tenants[:2000] if t]},
        "$or": [{"detail_next_at": None}, {"detail_next_at": {"$lte": now}}],
    }
    keys = [str(k) for k in (member_keys or []) if k]
    if keys:
        query["source_job_id"] = {
            "$regex": "^(?:" + "|".join(re.escape(k) for k in keys[:500]) + "):"}
    return list(_postings().find(query, _OWED_PROJECTION)
                .sort("first_seen_at", 1).limit(int(limit)))


def defer_owed_details(source: str, source_job_ids: List[str], *, until: datetime,
                       reason: str, now: Optional[datetime] = None) -> int:
    """Move owed postings the backlog cannot work on out of its way until
    `until`. Oldest first, a posting that is selected and then skipped is
    selected again on every run and starves everything behind it."""
    ids = [_safe_str(i, 200) for i in source_job_ids if i]
    if not ids:
        return 0
    res = _postings().update_many(
        {"source": _safe_key(source, 60), "source_job_id": {"$in": ids}, "body_state": "teaser"},
        {"$set": {"detail_next_at": until, "detail_deferred_reason": _safe_key(reason, 40),
                  "detail_last_attempt_at": now or _now()}})
    return int(res.modified_count)


def record_detail_gone(source: str, source_job_id: str, *, first_seen: datetime,
                       recheck_at: datetime, now: Optional[datetime] = None) -> bool:
    """The posting's own page answered 404/410 - the FIRST strike. Keeps when
    the streak began (`detail_gone_at`) and asks again at `recheck_at`; the
    second strike closes it (`job_ingest_worker._record_backlog_gone`)."""
    res = _postings().update_one(
        {"source": _safe_key(source, 60), "source_job_id": _safe_str(source_job_id, 200),
         "body_state": "teaser", "status": STATUS_ACTIVE},
        {"$set": {"detail_gone_at": first_seen, "detail_next_at": recheck_at,
                  "detail_last_attempt_at": now or _now()}})
    return bool(res.matched_count)


def record_detail_miss(source: str, source_job_id: str, *, misses: int, revision: int,
                       next_at: datetime, now: Optional[datetime] = None) -> bool:
    """A detail fetch for a posting the listing did not show found nothing.

    Records the miss and the next try and NOTHING else: no `last_seen_at`, no
    status, because a failed fetch is not evidence the posting is live."""
    now = now or _now()
    res = _postings().update_one(
        {"source": _safe_key(source, 60), "source_job_id": _safe_str(source_job_id, 200),
         "body_state": "teaser"},
        {"$set": {"detail_misses": max(1, int(misses)), "detail_revision": max(1, int(revision)),
                  "detail_next_at": next_at, "detail_last_attempt_at": now},
         # Any answer but "gone" breaks a gone streak: closing needs two in a row.
         "$unset": {"detail_gone_at": ""}})
    return bool(res.matched_count)


#: Targets the watchdog holds the crawler to (`description_health`).
DESCRIPTION_SLO_ACTIVE = 0.98      # open postings with a body
DESCRIPTION_SLO_NEW = 0.99         # postings first seen 2-26 h ago with a body
#: A board this size with this share of open postings owed a body is reported
#: by name: at that rate it is our route that is broken, not their postings.
BROKEN_BOARD_MIN_POSTINGS = 20
BROKEN_BOARD_SHARE = 0.5


def description_health(now: Optional[datetime] = None, *, boards: int = 12) -> Dict[str, Any]:
    """How much of the open inventory still lacks its job description.

    `owed` is what the crawler itself knows it lacks (`body_state: teaser`); a
    posting whose vendor publishes no body at all is not owed one. Read-only."""
    now = now or _now()
    coll = _postings()
    by_source: Dict[str, Dict[str, int]] = {}
    for row in coll.aggregate([
            {"$match": {"status": STATUS_ACTIVE}},
            {"$group": {"_id": "$source", "active": {"$sum": 1},
                        "owed": {"$sum": {"$cond": [{"$eq": ["$body_state", "teaser"]}, 1, 0]}}}}]):
        by_source[str(row["_id"])] = {"active": int(row["active"]), "owed": int(row["owed"])}
    active = sum(v["active"] for v in by_source.values())
    owed = sum(v["owed"] for v in by_source.values())
    oldest = coll.find_one({"status": STATUS_ACTIVE, "body_state": "teaser"},
                           {"first_seen_at": 1}, sort=[("first_seen_at", 1)])
    oldest_at = _safe_dt((oldest or {}).get("first_seen_at"))
    broken = []
    for row in coll.aggregate([
            {"$match": {"status": STATUS_ACTIVE}},
            {"$group": {"_id": {"ats": "$ats", "tenant": "$tenant"}, "active": {"$sum": 1},
                        "owed": {"$sum": {"$cond": [{"$eq": ["$body_state", "teaser"]}, 1, 0]}},
                        "name": {"$first": "$employer_name"}}},
            {"$match": {"active": {"$gte": BROKEN_BOARD_MIN_POSTINGS}, "owed": {"$gte": 1}}}]):
        if row["owed"] / max(1, row["active"]) >= BROKEN_BOARD_SHARE:
            broken.append({"ats": row["_id"].get("ats"), "tenant": row["_id"].get("tenant"),
                           "employer": row.get("name"), "active": row["active"],
                           "owed": row["owed"]})
    broken.sort(key=lambda b: -b["owed"])
    broken_keys = {(b["ats"], b["tenant"]) for b in broken}
    # New postings, by board. The "falling behind" target reads only boards
    # whose route WORKS: a board missing most of its bodies is a broken route
    # (named in `broken_boards`), not a backlog, and counting it here turned
    # the watchdog red on 2026-11-05 at 98.95% - printed as "99.0% (target
    # 99%)" - for a handful of boards the report already listed by name.
    new_total = new_owed = new_total_all = new_owed_all = 0
    for row in coll.aggregate([
            {"$match": {"status": STATUS_ACTIVE, "first_seen_at": {
                "$gte": now - timedelta(hours=26), "$lt": now - timedelta(hours=2)}}},
            {"$group": {"_id": {"ats": "$ats", "tenant": "$tenant"}, "n": {"$sum": 1},
                        "owed": {"$sum": {"$cond": [{"$eq": ["$body_state", "teaser"]}, 1, 0]}}}}]):
        new_total_all += row["n"]
        new_owed_all += row["owed"]
        if (row["_id"].get("ats"), row["_id"].get("tenant")) not in broken_keys:
            new_total += row["n"]
            new_owed += row["owed"]
    with_body = 1 - owed / max(1, active)
    new_with_body = 1 - new_owed / max(1, new_total)
    return {
        "measured_at": now, "active": active, "owed": owed,
        "with_body": round(with_body, 4), "by_source": by_source,
        "new_total": new_total, "new_owed": new_owed, "new_with_body": round(new_with_body, 4),
        "new_total_all": new_total_all, "new_owed_all": new_owed_all,
        "new_with_body_all": round(1 - new_owed_all / max(1, new_total_all), 4),
        "oldest_owed_hours": (round((now - oldest_at).total_seconds() / 3600, 1)
                              if oldest_at else None),
        "broken_boards": broken[:boards],
        "meets_slo": with_body >= DESCRIPTION_SLO_ACTIVE and new_with_body >= DESCRIPTION_SLO_NEW,
    }


def stored_description(source: str, doc: Dict[str, Any]) -> str:
    """The full stored JD body of a posting, or "".

    The offloaded copy (`description_ref`, keyed by content hash) is the full
    body; the inline `description_text` beside a ref is only a prefix, so it is
    read only when nothing was offloaded."""
    doc = doc or {}
    ref = doc.get("description_ref")
    if ref:
        try:
            from services import job_content_store
            return job_content_store.get_jd(ref) or ""
        except Exception:  # pragma: no cover - a storage miss is just "no body"
            return ""
    text = doc.get("description_text")
    if text is None and doc.get("source_job_id"):
        row = _postings().find_one(
            {"source": _safe_key(source, 60), "source_job_id": _safe_str(doc["source_job_id"], 200)},
            {"_id": 0, "description_text": 1})
        text = (row or {}).get("description_text")
    return str(text or "")


def touch_seen(source: str, source_job_ids: Iterable[str],
               *, now: Optional[datetime] = None) -> int:
    """Cheap liveness refresh for postings re-observed in a listing page whose
    content we did not re-fetch. Bounded batch; no read-modify-write."""
    now = now or _now()
    ids = [_safe_str(i, 200) for i in list(source_job_ids or [])[:1000]]
    ids = [i for i in ids if i]
    if not ids:
        return 0
    res = _postings().update_many(
        {"source": _safe_key(source, 60), "source_job_id": {"$in": ids}},
        {"$set": {"last_seen_at": now, "last_verified_at": now, "updated_at": now}},
    )
    return int(res.modified_count or 0)


def mark_requirements_parsed(
    source: str,
    source_job_id: str,
    content_hash: str,
    requirements: Dict[str, Any],
    *,
    now: Optional[datetime] = None,
) -> bool:
    """Store extracted requirements, guarded by the hash they were parsed FROM.

    ADR-002 makes the required-skill denominator come from the JD, so this is
    the write that makes fit scoring possible - and it must never regress. The
    content_hash sits IN THE FILTER: if the JD changed while the extraction was
    in flight, this update matches nothing and returns False rather than
    stamping stale requirements onto fresh text.

    The stored shape is `fit_score.extract_requirements`' OWN output, verbatim
    plus guard fields. That is deliberate: the read path feeds this straight
    back into `fit_score.score()`, so any reshaping here would be a second,
    drifting schema. An earlier revision persisted a four-field subset, which
    dropped `required_years`, `licenses`, `clearance_required`,
    `work_authorization_restricted`, `industries`, `work_mode` and `job_level` -
    every hard-constraint input the scorer has. A profile missing those does not
    score low, it scores HIGH (absent requirements earn neutral credit), so that
    failure would have surfaced as confidently wrong matches, not as an error.
    """
    now = now or _now()
    ch = _safe_str(content_hash, 64)
    if not _HEX_RE.match(ch):
        return False
    payload = requirements if isinstance(requirements, dict) else {}
    if not payload:
        return False

    licenses = payload.get("licenses")
    stored = {
        # --- fit_score-native profile (exactly what score() consumes) ------
        # NOT _safe_str: the mongo-query sanitizer strips "." (dotted field
        # paths), which rewrote "fit-v2.0" to "fit-v2_0". The scorer compares
        # this against FIT_SCORE_VERSION exactly, so the mangled value would
        # never match and every stored profile would be silently rejected -
        # correct results, but the JD-free fast path would never once engage.
        # This is a stored value that never reaches a filter, so a plain
        # charset whitelist is the right guard.
        "score_version": _safe_version(payload.get("score_version")),
        "requirements_source": _safe_key(payload.get("requirements_source"), 30),
        **_secondary_fields(payload),
        "required_skills": _safe_skills(payload.get("required_skills")),
        "preferred_skills": _safe_skills(payload.get("preferred_skills")),
        "required_years": payload.get("required_years"),
        "required_degree_level": int(payload.get("required_degree_level") or 0),
        "role_family": _safe_family(payload.get("role_family")) or None,
        "focus_area": _safe_family(payload.get("focus_area")) or None,
        "citizenship_required": payload.get("citizenship_required") is True,
        "enrollment_required": payload.get("enrollment_required") is True,
        "engineering_specialty": _safe_family(payload.get("engineering_specialty")) or None,
        "job_level": _safe_family(payload.get("job_level"), 20) or None,
        "industries": _safe_skills(payload.get("industries"), limit=20),
        "work_mode": _safe_key(payload.get("work_mode"), 20),
        "licenses": [
            {"key": _safe_family(l.get("key"), 40), "label": _safe_str(l.get("label"), 80)}
            for l in (licenses if isinstance(licenses, list) else [])[:10]
            if isinstance(l, dict)
        ],
        "clearance_required": bool(payload.get("clearance_required")),
        "work_authorization_restricted": bool(payload.get("work_authorization_restricted")),
        "text_length": int(payload.get("text_length") or 0),
        "jd": _safe_jd_block(payload.get("jd")),
        "content_hash": _safe_str(payload.get("content_hash"), 64),
        # --- guards (parse-once + never-regress) ---------------------------
        "source_content_hash": ch,
        "extractor_version": EXTRACTOR_VERSION,
        "extracted_at": now,
    }
    update: Dict[str, Any] = {"requirements": stored, "updated_at": now}

    # Role-family upgrade. `role_family` is stamped from the TITLE alone at
    # upsert time, and `classify_role` deliberately refuses to guess, so titles
    # like "Sr. Forward Deployed Engineer" or "Partner Engineer: Partner
    # Intelligence" land in "other" - unreachable by role-family retrieval even
    # though the body says plainly what the job is. The extractor re-runs
    # classification over the JD text, so when the title was unclassifiable and
    # the body is not, adopt the body's answer.
    #
    # Strictly an upgrade: a family derived from the title is never overwritten
    # by one derived from the body. A title is the employer's own summary and a
    # body can mention many roles ("you will partner with our nursing staff").
    body_family = _safe_family(payload.get("role_family"))
    level_expiry: Optional[datetime] = None
    doc = _postings().find_one(
        {"source": _safe_key(source, 60),
         "source_job_id": _safe_str(source_job_id, 200)},
        {"_id": 0, "role_family": 1, "tech": 1, "seniority": 1, "origin": 1,
         "posted_at": 1, "first_seen_at": 1, "title_raw": 1, "employer_name": 1,
         "level_evidence": 1, "source_job_id": 1, "canonical_url": 1, "content_hash": 1},
    ) or {}
    from services import posting_level_evidence
    posting_level_evidence.enrich_profile(doc, stored)
    # The extractor sees title and body but not the EMPLOYER, whose own level
    # code ("Software Engineer (L5)" at Netflix) is the stated level.
    from services import fit_score as _fs
    stored["job_level"] = _safe_family(_fs.level_with_employer(
        stored["job_level"], doc.get("title_raw"), doc.get("employer_name"),
        stored["required_years"]), 20) or None
    job_level = stored["job_level"]
    # Also repair old title classifications on a hash-guarded stored-body
    # re-read. A body-only family still cannot replace a title classification.
    if stored["engineering_specialty"] and body_family in {"hardware_engineering", "software_engineering"}:
        from services import tech_taxonomy
        if doc.get("role_family") in {"software_engineering", "hardware_engineering", "other"}:
            update["role_family"] = body_family
        tech = tech_taxonomy.classify(doc.get("title_raw"), requirements=stored).to_doc()
        for field in ("tech_scope", "role_family", "role_families", "role_specialties",
                      "occupation_codes", "classification_confidence",
                      "classification_evidence", "taxonomy_version"):
            update["tech." + field] = tech[field]
    elif (body_family == "hardware_engineering" and doc.get("role_family") == "software_engineering"
            and _fs.classify_role(doc.get("title_raw")) == body_family):
        update["role_family"] = body_family
    if body_family or job_level:
        # Previously a title the old reader missed inherited the body's family
        # forever. Only a new reading confirmed independently by the title wins.
        if (body_family and doc.get("role_family") not in {None, "other", body_family}
                and role_family_of(doc.get("title_raw")) == body_family and body_family != "other"):
            update["role_family"] = body_family
        if body_family and doc and (doc.get("role_family") or "other") == "other" \
                and not _technical_title_given_a_non_technical_family(
                    doc.get("title_raw"), body_family) \
                and (body_family not in ENGINEERING_FAMILIES
                     or title_admits_body_family(
                         doc.get("title_raw"),
                         (doc.get("tech") or {}).get("tech_scope")
                         if isinstance(doc.get("tech"), dict) else None)):
            update["role_family"] = body_family
        # The level, too. `job_level` is read from the title AND the full body
        # AND the years the posting states - the most informed reading there
        # is - but this write used to store it only inside `requirements`.
        # `seniority` (what the feed FILTERS on) and `tech.seniority` (what the
        # card SHOWS) kept their upsert-time answers, so a re-extraction could
        # correct the scorer while every filter and label stayed wrong. Live
        # 2026-10-02: "Software Engineer II" (3+ years) and "Program Manager 2"
        # (6-8 years) were filed `entry`. A None level is "not stated" and never
        # blanks a level the posting already carries.
        if job_level:
            update["seniority"] = job_level
            if job_level != doc.get("seniority"):
                # The retention window follows the level (`max_age_days_for`).
                # Applied as its own write, below, guarded so a PINNED posting
                # - which carries no `expire_at` by design - is never given one.
                level_expiry = retention_expiry(
                    doc.get("posted_at") or doc.get("first_seen_at"), now, job_level, origin=doc.get("origin"))
            if isinstance(doc.get("tech"), dict):
                update["tech.seniority"] = job_level
                if stored["required_years"] is not None:
                    update["tech.required_years_min"] = stored["required_years"]

    key = {"source": _safe_key(source, 60),
           "source_job_id": _safe_str(source_job_id, 200)}
    res = _postings().update_one({**key, "content_hash": ch}, {"$set": update})
    if res.matched_count and level_expiry is not None:
        _postings().update_one(
            {**key, "expire_at": {"$exists": True}, "pinned": {"$ne": True}},
            {"$set": {"expire_at": level_expiry}})
    return bool(res.matched_count)


#: Legacy role families that mean "an engineering job". Only these are gated
#: by `title_admits_body_family`: a nursing body under a title that names no
#: family is still a nursing job.
ENGINEERING_FAMILIES = frozenset({"software_engineering", "devops", "security", "qa",
                                  "data_engineering", "data_science"})


#: An engineering role noun, abbreviations included ("Sr Advanced Cyb Sec
#: Archt/Engr"). Deliberately NOT manager/specialist/consultant/lead: those
#: name every occupation, which is how "Social Impact Manager" got in.
_ENGINEERING_ROLE_NOUN = re.compile(
    r"(?<![a-z])(engineers?|engr|developers?|programmers?|architects?|archt|"
    r"administrators?|admin|analysts?|scientists?|testers?|testing|sre|dba)(?![a-z])")


#: Families a title that names a technical domain may take from its body.
_TECHNICAL_BODY_FAMILIES = ENGINEERING_FAMILIES | frozenset({
    "hardware_engineering", "data_analysis", "it_support", "product",
    "project_management", "design"})


def _technical_title_given_a_non_technical_family(title: Any, body_family: str) -> bool:
    """The mirror of `title_admits_body_family`. A posting's body is mostly
    about the COMPANY and its hiring process, so "Software Engineering Intern,
    Android" was filed `hr`, "Software Engineering Winter Internship"
    `teaching` and "PhD Intern, Data Science" `design` - and every one left
    the software and data feeds (live, 2026-10-06). A title that names a
    technical domain keeps `other` rather than borrow a family that
    contradicts it."""
    if body_family in _TECHNICAL_BODY_FAMILIES:
        return False
    try:
        from services import tech_taxonomy
        return bool(tech_taxonomy._TITLE_TECH_TOKEN_RE.search(
            tech_taxonomy._norm(str(title or ""))))
    except Exception:  # pragma: no cover
        return False


def title_admits_body_family(title: Any, stored_scope: Any = None) -> bool:
    """May a posting whose TITLE names no role family take its body's
    ENGINEERING family?

    Yes when the title itself is technical: it names a technical domain
    ("Technology Analyst", "Member of Technical Staff"), or the occupation
    classifier reads the title alone as core or adjacent tech ("Forward
    Deployed Engineer", "Customer Engineer"), or it carries an engineering
    role noun AND the posting's own classification (title + body) is core
    ("Microservices Engineer", "System Engineer", "Lead Engineer").

    A body describes the COMPANY as much as the job, so without this GitLab's
    "Social Impact Manager" became a DevOps role, Oscar Health's "Provider
    Network Associate" a software one, and both landed on a backend engineer's
    board (live, 2026-10-03).
    """
    try:
        from services import tech_taxonomy
        t = str(title or "")
        norm = tech_taxonomy._norm(t)
        if tech_taxonomy._TITLE_TECH_TOKEN_RE.search(norm):
            return True
        if stored_scope == "core":
            from services import fit_score
            # An engineering role noun, an engineering manager ("Manager,
            # Engineering"), or a title in a script these rules cannot read
            # ("对日软件开发实习生") - each with the posting's own core reading.
            if _ENGINEERING_ROLE_NOUN.search(norm) \
                    or re.search(fit_score._ENGINEERING_MANAGER, norm) \
                    or not re.search(r"[a-z]", norm):
                return True
        return tech_taxonomy.classify(t).to_doc().get("tech_scope") in ("core", "adjacent")
    except Exception:  # pragma: no cover - classification must never fail a write
        return False


def relevel_from_title(source: str, source_job_id: str, *,
                       now: Optional[datetime] = None) -> Optional[Tuple[str, str]]:
    """Re-read a posting's level from its title (and any years already
    extracted) when there is no body to re-parse. `(old, new)` when it moved.

    The body re-derive (`scripts/rederive_posting_levels.py`) can only reach
    postings whose description we hold; the rest kept whatever level the title
    rules of the day gave them at insert. Same rules as insert
    (`seniority_of`), same side effects as a re-parse (`seniority`,
    `tech.seniority`, and the retention window), and like a re-parse it never
    blanks a level: a title that states none leaves the posting as it was.
    """
    now = now or _now()
    key = {"source": _safe_key(source, 60),
           "source_job_id": _safe_str(source_job_id, 200)}
    doc = _postings().find_one(key, {
        "_id": 0, "title_raw": 1, "employer_name": 1, "seniority": 1, "tech": 1,
        "posted_at": 1, "first_seen_at": 1, "origin": 1, "requirements.required_years": 1}) or {}
    if not doc:
        return None
    old = doc.get("seniority") or SENIORITY_UNKNOWN
    new = seniority_of(doc.get("title_raw") or "",
                       required_years=(doc.get("requirements") or {}).get("required_years"),
                       employer=doc.get("employer_name"))
    if new in (SENIORITY_UNKNOWN, old):
        return None
    update: Dict[str, Any] = {"seniority": new, "updated_at": now}
    if isinstance(doc.get("tech"), dict):
        update["tech.seniority"] = new
    _postings().update_one(key, {"$set": update})
    _postings().update_one(
        {**key, "expire_at": {"$exists": True}, "pinned": {"$ne": True}},
        {"$set": {"expire_at": retention_expiry(
            doc.get("posted_at") or doc.get("first_seen_at"), now, new, origin=doc.get("origin"))}})
    return old, new


def needs_requirements_parse(doc: Dict[str, Any]) -> bool:
    """Read-path default for the parse-once rule. Safe on docs written before
    `requirements` existed (schema-on-read: absent means unparsed)."""
    if not isinstance(doc, dict):
        return False
    req = doc.get("requirements") or {}
    return (
        not req
        or req.get("source_content_hash") != doc.get("content_hash")
        or req.get("extractor_version") != EXTRACTOR_VERSION
    )


# ---------------------------------------------------------------------------
# job_postings - closure and retention
# ---------------------------------------------------------------------------

def close_posting(
    source: str,
    source_job_id: str,
    *,
    reason: str = "not_seen",
    status: str = STATUS_CLOSED,
    retention_days: int = RETENTION_DAYS_AFTER_CLOSE,
    now: Optional[datetime] = None,
) -> bool:
    """The ONLY path that stamps purge_at.

    Closure and the retention stamp happen in ONE update, so there is no window
    in which a doc is active-with-purge_at. The filter requires the doc to still
    be active, which makes a repeated close a no-op instead of pushing purge_at
    further out on every sweep.
    """
    now = now or _now()
    if status not in CLOSED_STATUSES:
        raise ValueError(f"close_posting status must be one of {CLOSED_STATUSES}")
    res = _postings().update_one(
        {
            "source": _safe_key(source, 60),
            "source_job_id": _safe_str(source_job_id, 200),
            "status": STATUS_ACTIVE,
        },
        {"$set": {
            "status": status,
            "active": False,
            "closed_at": now,
            "closed_reason": _safe_key(reason, 40),
            "purge_at": now + timedelta(days=max(0, int(retention_days))),
            "updated_at": now,
        }},
    )
    return bool(res.modified_count)


def close_unseen(
    source: str,
    *,
    seen_before: datetime,
    reason: str = "not_seen",
    limit: int = 5000,
    now: Optional[datetime] = None,
) -> int:
    """Close postings from ``source`` not re-observed since ``seen_before``.

    This is the closure half of a full-shard sweep: the run refreshes
    last_seen_at for everything it saw, then everything older is gone from the
    board. Bounded by ``limit`` so a single scheduled invocation stays inside
    the Lambda budget and is safely resumable on the next tick.
    """
    now = now or _now()
    cutoff = _safe_dt(seen_before)
    if cutoff is None:
        raise ValueError("close_unseen requires a timezone-aware seen_before")
    ids = [
        d["source_job_id"]
        for d in _postings().find(
            {"source": _safe_key(source, 60), "status": STATUS_ACTIVE,
             "last_seen_at": {"$lt": cutoff}},
            {"source_job_id": 1, "_id": 0},
        ).limit(max(1, int(limit)))
    ]
    closed = 0
    for sjid in ids:
        if close_posting(source, sjid, reason=reason, now=now):
            closed += 1
    return closed


def set_purge_at(source: str, source_job_id: str, when: datetime) -> bool:
    """Explicit retention stamp. Refuses to touch a live posting - the guard is
    the whole point of this function existing separately from close_posting."""
    doc = get_posting(source, source_job_id)
    if not doc:
        return False
    if doc.get("status") == STATUS_ACTIVE or doc.get("active"):
        raise ValueError(
            "refusing to set purge_at on an active posting "
            f"({doc.get('source')}/{doc.get('source_job_id')}); close it first"
        )
    res = _postings().update_one(
        {"source": _safe_key(source, 60), "source_job_id": _safe_str(source_job_id, 200),
         "status": {"$in": list(CLOSED_STATUSES)}},
        {"$set": {"purge_at": _safe_dt(when) or _now(), "updated_at": _now()}},
    )
    return bool(res.modified_count)


# ---------------------------------------------------------------------------
# Pinning - "a user is attached to this posting, it must never be lost"
# ---------------------------------------------------------------------------

PIN_REASONS = ("applied", "saved", "tailored", "snapshot", "manual")


def pin_posting(job_id: str, *, reason: str = "applied",
                now: Optional[datetime] = None) -> bool:
    """Mark a posting as user-attached AND archive it to S3 in the same call.

    Retention deletes anything past the 7-day window. That is correct for the
    other 99.9% of the inventory and catastrophic for the posting somebody
    applied to: the application row in `applications` would outlive the job it
    points at, and the user's own history would render as a dead reference.

    Pinning resolves that WITHOUT re-growing Mongo. The durable copy goes to S3
    (unbounded, cheap, exactly the right storage class for a cold immutable
    record); the Mongo row keeps a `pinned` flag so the purge path knows to
    verify the archive before deleting. After the purge the posting is still
    fully resolvable through `resolve_jd` - it just no longer occupies the hot
    collection.

    Idempotent: pinning twice re-archives (cheap, and it refreshes the snapshot
    if the posting changed) and adds the reason to the set.
    """
    now = now or _now()
    jid = _safe_str(job_id, 64)
    if not jid:
        return False
    doc = _postings().find_one({"job_id": jid})
    if not doc:
        # Already purged. If the archive exists the pin already did its job.
        try:
            from services import job_content_store
            return job_content_store.archive_exists(jid)
        except Exception:  # pragma: no cover
            return False

    archived = False
    try:
        from services import job_content_store
        archived = job_content_store.archive_posting(doc, reason=reason)
    except Exception as exc:  # pragma: no cover
        logger.error("pin_posting: archive raised for %s: %s", jid[:12], type(exc).__name__)

    safe_reason = _safe_key(reason, 20) or "manual"
    update: Dict[str, Any] = {
        "$set": {"pinned": True, "pinned_at": now, "updated_at": now},
        "$addToSet": {"pin_reasons": safe_reason},
        # In the SAME update as the flag: the TTL index ignores a document
        # without `expire_at`, so this is what makes a pinned row undeletable.
        # There is no window in which a row is pinned but still expiring.
        "$unset": {"expire_at": ""},
    }
    if archived:
        update["$set"]["archived_at"] = now
    _postings().update_one({"job_id": jid}, update)

    if not archived:
        # The flag still lands, so the purge guard will refuse to delete this
        # row until a later sweep manages to archive it. Loud, because a
        # persistent failure here means retention is silently blocked.
        logger.error(
            "pin_posting: job %s pinned but NOT archived - it will be retained "
            "in Mongo until the archive succeeds", jid[:12]
        )
    return archived


def is_pinned(job_id: str) -> bool:
    doc = _postings().find_one({"job_id": _safe_str(job_id, 64)}, {"pinned": 1, "_id": 0})
    return bool((doc or {}).get("pinned"))


# ---------------------------------------------------------------------------
# Retention
# ---------------------------------------------------------------------------
#
# Retention is ENFORCED BY MONGODB. Every posting carries `expire_at` from the
# moment it is inserted and a TTL index (`ttl_expire_at`) deletes it once that
# passes; the server's TTL monitor runs every 60 seconds whether or not anything
# of ours is running.
#
# That replaced a daily sweep as the mechanism, and the reason is measured, not
# stylistic. The sweep's last `aged-out` closure was 2026-09-02 05:20 UTC, the
# day the crawl moved from Lambda to the EC2 runner. The runner schedules it,
# receives every deploy, and did not complete it once in the following three
# weeks; nothing errored anywhere a person would see, and the cluster climbed
# back to ~4 GB. A retention policy that needs one process on one box to hit one
# minute a day is a policy that can stop without anyone noticing. This one
# cannot stop.
#
# Why a TTL is safe HERE when `purge_expired`'s docstring argues against one:
# that argument is about a TTL on `purge_at`, a field code stamps LATER, where a
# bug that stamped a live row would silently delete it. `expire_at` is written
# once, on insert, from the posting's own date, so no later write can bring it
# forward; and a pinned row has no `expire_at` at all, which a TTL index treats
# as "never". `expire_aged_postings` / `purge_expired` still exist and still
# run - they are now the belt, and they own the early purge of postings a board
# has CLOSED, which dates alone cannot see.

def retention_expiry(posted_at: Any, now: datetime, seniority: Any = None,
                     *, first_seen: Optional[datetime] = None, origin: Any = None) -> datetime:
    """When a posting first seen at ``now`` stops being worth storing.

    Anchored on the posting's own date, never later than ``now``: a board that
    publishes a future date (2027-01-01 was on live data) cannot buy a longer
    life. An UNDATED posting is anchored on when it was first seen, which is
    ``now`` unless `posting_sightings` remembers an earlier sighting. Floored at
    ``RELISTED_MIN_LIFETIME_HOURS`` for a posting that arrives already past the
    window - see that constant.
    """
    anchor = now
    posted = _safe_dt(posted_at)
    seen = _safe_dt(first_seen)
    if posted is not None and posted < now:
        anchor = posted
    elif posted is None and seen is not None and seen < now:
        anchor = seen
    return max(anchor + timedelta(days=max_age_days_for(seniority, origin=origin)),
               now + timedelta(hours=RELISTED_MIN_LIFETIME_HOURS))


RETENTION_INDEX_NAME = "ttl_expire_at"


def ensure_retention_index() -> str:
    """Create the TTL index that enforces retention. Idempotent.

    Called by `scripts/retention_watchdog.py` on every run, so an index dropped
    by hand (or never created on a new cluster) is back within a day rather
    than silently absent.
    """
    return _postings().create_index(
        [("expire_at", 1)], name=RETENTION_INDEX_NAME, expireAfterSeconds=0)


def _ceil_hour(value: datetime) -> datetime:
    floor = value.replace(minute=0, second=0, microsecond=0)
    return floor if floor == value else floor + timedelta(hours=1)


def backfill_retention_expiry(*, batch: int = 5000) -> int:
    """Give `expire_at` to every unpinned posting that lacks it.

    Two populations: rows inserted before the TTL existed, and rows inserted by
    a crawler running code older than this module (the EC2 box has run stale
    builds before). Applies NO floor: a row that has sat past the window is
    exactly what this is for, and the TTL monitor deletes it within a minute.

    A row with no date at all is left without the field, i.e. kept. No anchor
    means no honest expiry, and keeping one undated row is the safe mistake.

    Expiries are rounded UP to the hour so a page of rows collapses into a few
    `update_many` calls - one per distinct hour - instead of one write per row.
    Rounding up can only keep a row slightly longer, never delete it early. The
    pinned guard is re-applied inside each write, so a posting pinned between
    the read and the write is skipped rather than given an expiry.
    """
    missing = {"expire_at": {"$exists": False}, "pinned": {"$ne": True},
               "first_seen_at": {"$type": "date"}}
    written, last_id = 0, None
    while True:
        page = dict(missing)
        if last_id is not None:
            page["_id"] = {"$gt": last_id}
        rows = list(_postings().find(
            page, {"_id": 1, "posted_at": 1, "first_seen_at": 1, "seniority": 1, "origin": 1})
            .sort("_id", 1).limit(max(1, int(batch))))
        if not rows:
            return written
        last_id = rows[-1]["_id"]
        by_expiry: Dict[datetime, List[Any]] = {}
        for row in rows:
            first = _safe_dt(row.get("first_seen_at"))
            posted = _safe_dt(row.get("posted_at"))
            anchor = min(posted, first) if posted else first
            window = timedelta(days=max_age_days_for(row.get("seniority"), origin=row.get("origin")))
            by_expiry.setdefault(_ceil_hour(anchor + window), []).append(row["_id"])
        for expiry, ids in by_expiry.items():
            res = _postings().update_many({"_id": {"$in": ids}, **missing},
                                          {"$set": {"expire_at": expiry}})
            written += int(res.modified_count or 0)


def expire_aged_postings(
    *,
    max_age_days: Optional[int] = None,
    limit: int = 5000,
    now: Optional[datetime] = None,
) -> int:
    """Close every ACTIVE posting older than the servable window.

    Distinct from `close_unseen`, which handles "the board no longer lists it".
    This handles "it is still listed, but it is older than anything we will ever
    show".

    Retention days are 0 here: an aged-out posting has no audit value that the
    S3 archive does not already cover, and holding it for a grace period is what
    makes the collection grow without bound.

    Why this closes in ONE update_many
    ----------------------------------
    This used to call `close_posting` per row so that `purge_at` had exactly one
    writer. The guarantee was real; the cost was a round-trip per posting, and
    with ingest adding ~21,000 postings a day a sweep that closes rows one at a
    time cannot be given a limit big enough to keep pace inside a Lambda budget.
    Measured 2026-09-15, that is not hypothetical: 344,235 active postings had
    aged out and were still being served storage, because a 5,000-row-per-day
    ceiling fell 16,000 rows further behind every day it ran.

    The single-writer property is preserved, not traded away. This update writes
    exactly the field set `close_posting` writes, under a filter that likewise
    requires the doc to still be ACTIVE - so there is still no window in which a
    doc is active-with-purge_at, a repeated sweep is still a no-op rather than
    pushing `purge_at` further out, and `purge_at` is still stamped only as part
    of a transition out of `active`. What changed is the number of round-trips,
    not the invariant.
    """
    now = now or _now()

    def _older_than(days: int) -> Dict[str, Any]:
        cutoff = now - timedelta(days=max(0, int(days)))
        return {"$or": [
            {"posted_at": {"$lt": cutoff}},
            {"posted_at": None, "first_seen_at": {"$lt": cutoff}},
            {"posted_at": {"$exists": False}, "first_seen_at": {"$lt": cutoff}},
        ]}

    # A posting with NO `posted_at` ages out on `first_seen_at` instead.
    #
    # `posted_at < cutoff` never matches a null, so an undated posting could
    # only ever leave `active` if its board stopped listing it -- and a board
    # that lists an undated job indefinitely kept it here indefinitely.
    # Measured 2026-09-03: 18,460 active postings carried no `posted_at`, 7,874
    # of them first seen more than a week earlier. 96.1% of live postings state
    # no work mode and 43.3% no seniority, so "the provider omitted a field" is
    # the normal case here, not the exceptional one.
    if max_age_days is not None:
        aged = {"status": STATUS_ACTIVE, **_older_than(max_age_days)}
    else:
        # Match the Mongo TTL policy, including the longer Muse window.
        early = sorted(EARLY_CAREER_LEVELS)
        aged = {"status": STATUS_ACTIVE, "$or": [
            {"$and": [{"seniority": {"$nin": early}, "origin": {"$ne": "muse"}},
                      _older_than(max_age_days_for(None))]},
            _older_than(max_age_days_for("entry")),
        ]}
    closure = {"$set": {
        "status": STATUS_CLOSED,
        "active": False,
        "closed_at": now,
        "closed_reason": CLOSED_REASON_AGED_OUT,
        # retention_days=0 - purge-eligible in the SAME sweep, which is what
        # keeps this a true rolling window instead of a window plus a tail.
        "purge_at": now,
        "updated_at": now,
    }}

    # `update_many` takes no limit, so the bound is applied by selecting a
    # bounded slice of _ids first. The aged predicate is re-applied in the
    # update filter rather than trusting the ids: a posting re-observed as live
    # between the two calls has had `purge_at` unset by `upsert_posting`, and
    # closing it here on the strength of a stale read would take a live row out
    # of the feed.
    closed = 0
    remaining = max(1, int(limit))
    while remaining > 0:
        ids = [d["_id"] for d in _postings().find(aged, {"_id": 1})
               .limit(min(_EXPIRE_BATCH, remaining))]
        if not ids:
            break
        res = _postings().update_many({"$and": [{"_id": {"$in": ids}}, aged]},
                                      closure)
        closed += int(res.modified_count or 0)
        remaining -= len(ids)
        if len(ids) < _EXPIRE_BATCH:
            break
    return closed


def purge_expired(*, limit: int = 5000, now: Optional[datetime] = None
                  ) -> Dict[str, int]:
    """Retention sweeper. Deliberately explicit rather than a TTL index: a bug
    that stamped purge_at on a live posting would silently delete real
    inventory under a TTL, whereas this path is scheduled, bounded, logged, and
    double-checks the doc is not active.

    Pinned rows take the long way round. Before a pinned posting is deleted the
    S3 archive is VERIFIED to exist; if it does not, the row is left in place
    and re-archived on the next sweep. That check is the whole guarantee behind
    "a job you applied to is never lost", so it is a head request against object
    storage rather than trust in a flag.

    Returns counts rather than a bare int so the maintenance job can report
    what was retained and why.
    """
    now = now or _now()
    counts = {"deleted": 0, "archived": 0, "retained_unarchived": 0}

    candidates = list(
        _postings()
        .find({"purge_at": {"$lte": now}, "status": {"$in": list(CLOSED_STATUSES)}},
              {"_id": 0, "job_id": 1, "source": 1, "source_job_id": 1,
               "pinned": 1, "archived_at": 1})
        .limit(max(1, int(limit)))
    )
    if not candidates:
        return counts

    unpinned_ids = [d["job_id"] for d in candidates if not d.get("pinned") and d.get("job_id")]
    pinned = [d for d in candidates if d.get("pinned")]

    # Unpinned rows: nobody is attached, the 7-day window has passed, delete.
    for start in range(0, len(unpinned_ids), 500):
        res = _postings().delete_many({"job_id": {"$in": unpinned_ids[start:start + 500]}})
        counts["deleted"] += int(res.deleted_count or 0)

    if not pinned:
        return counts

    try:
        from services import job_content_store
    except Exception:  # pragma: no cover - without the store, retain everything
        counts["retained_unarchived"] += len(pinned)
        return counts

    for doc in pinned:
        jid = doc.get("job_id")
        if not jid:
            continue
        if not job_content_store.archive_exists(jid):
            full = _postings().find_one({"job_id": jid})
            if not (full and job_content_store.archive_posting(full, reason="retention")):
                counts["retained_unarchived"] += 1
                continue
            counts["archived"] += 1
        res = _postings().delete_one({"job_id": jid})
        counts["deleted"] += int(res.deleted_count or 0)

    if counts["retained_unarchived"]:
        logger.error(
            "purge_expired: %d pinned postings could not be archived and were "
            "RETAINED; inventory will not shrink until object storage recovers",
            counts["retained_unarchived"],
        )
    return counts


# ---------------------------------------------------------------------------
# job_postings - read paths
# ---------------------------------------------------------------------------

# Everything a job card and a fit score need, and nothing else. Notably ABSENT:
# `description_text`. Scoring reads the precomputed `requirements` profile
# (ADR-002 + `fit_score._precomputed_requirements`), so a 200-row candidate read
# moves ~200KB instead of ~800KB, and the JD body only leaves S3 when somebody
# actually tailors against the posting.
_CARD_PROJECTION = {
    "origin": 1,
    "_id": 0, "job_id": 1, "source": 1, "source_job_id": 1, "canonical_url": 1,
    "employer_id": 1, "employer_name": 1, "title_raw": 1, "title_normalized": 1,
    "role_family": 1, "seniority": 1, "locations": 1, "work_mode": 1,
    "employment_type": 1, "posted_at": 1, "posted_at_confidence": 1,
    "cost_class": 1, "source_quality": 1, "content_hash": 1, "requirements": 1,
    "status": 1, "last_verified_at": 1, "description_ref": 1,
    "description_chars": 1, "industry": 1, "ats": 1, "tenant": 1, "level_evidence": 1,
    # Whether the body is the full description or only a listing teaser, so a
    # card can say its score is provisional (`inventory_feed._row`).
    "body_state": 1,
    # A field stored but not projected is a field that does not exist as far as
    # every read path is concerned - the card renders from THIS shape, so an
    # omission here reads exactly like a normalizer that never captured it.
    "compensation": 1,
    # The freshness bound for a row that publishes no posting date. Without it
    # projected, `find_active_fresh(include_undated=True)` can admit a row that
    # the card builder then has nothing to date it by, and it gets dropped one
    # layer later - the exact shape of silent loss this projection's own
    # comment warns about.
    "first_seen_at": 1,
    # ADR-005: the tech-occupation verdict and the canonical dedupe identity.
    # Both are STORED at ingest; a surface that has to recompute them from the
    # projected card is a surface that will disagree with the index it just
    # queried.
    "tech": 1,
    "dedupe_group_id": 1, "variant_group_id": 1, "canonical_url_key": 1,
    # The canonical employer, so a card can be shown under the employer's name
    # rather than whatever legal entity the board stamped on the requisition.
    # `employer_id` is a SLUG of the printed name and differs across JPMorgan's
    # three CX sites ("JPMorgan Chase", "NUTMEG CONTAINER CORPORATION", "CHASE
    # FAMILY LIMITED PARTNERSHIP NO. 5"); the canonical id is the same for all
    # three. Not projected, it may as well not exist for any read path.
    "canonical_employer_id": 1,
    # employer-policy-1.0.0: what availability / relationship read.
    "last_seen_at": 1, "valid_through": 1, "closed_reason": 1,
    "board_kind": 1, "posting_signals": 1, "page_closed_at": 1,
}


def get_posting(source: str, source_job_id: str) -> Optional[Dict[str, Any]]:
    return _postings().find_one({
        "source": _safe_key(source, 60),
        "source_job_id": _safe_str(source_job_id, 200),
    })


def get_postings_map(source: str, source_job_ids: Iterable[str],
                     ) -> Dict[str, Dict[str, Any]]:
    """Bulk form of `get_posting`, keyed by source_job_id.

    The shard triage step ("has this posting changed since we last saw it?")
    runs once per listed row. Done one document at a time that is several
    hundred sequential round trips per shard, which on a 90s budget is the
    difference between a shard that ingests and a shard that times out doing
    bookkeeping. Batched in chunks so a large board cannot build an unbounded
    $in list.
    """
    src = _safe_key(source, 60)
    ids = [i for i in (_safe_str(v, 200) for v in (source_job_ids or [])) if i]
    out: Dict[str, Dict[str, Any]] = {}
    if not src or not ids:
        return out
    # Only the fields `_listing_implies_same_content` compares, so this stays a
    # small read even when a shard lists a few thousand postings.
    projection = {"_id": 0, "source_job_id": 1, "content_hash": 1, "status": 1,
                  "title_normalized": 1, "employment_type": 1, "locations": 1,
                  "description_chars": 1, "description_ref": 1,
                  "normalization_version": 1,
                  # Whether the stored body is the fetched one or only the
                  # listing teaser (`job_ingest_worker._owes_a_detail_fetch`).
                  "body_state": 1, "detail_misses": 1, "detail_revision": 1,
                  # `_admit_by_age` keeps an aged row the inventory already
                  # knows is early-career (see EARLY_CAREER_MAX_AGE_DAYS).
                  "seniority": 1,
                  # The fetch-once check reads requirements.extractor_version.
                  # Projected as the WHOLE subdocument rather than a dotted
                  # path: mongomock's dotted-projection support has varied
                  # across releases and the test dependency is unpinned
                  # (`mongomock>=4.1`), so a dotted projection here is a silent
                  # correctness risk - if it returned nothing, every posting
                  # would look unparsed and the whole registry would re-fetch
                  # every tick. The subdocument is ~1KB and this read happens
                  # once per shard.
                  "requirements": 1}
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        for doc in _postings().find({"source": src, "source_job_id": {"$in": chunk}},
                                    projection):
            out[doc["source_job_id"]] = doc
    return out


def get_by_job_id(job_id: str) -> Optional[Dict[str, Any]]:
    jid = _safe_str(job_id, 64)
    return _postings().find_one({"job_id": jid}) if jid else None


def find_by_content_hash(content_hash: str, *, limit: int = 25) -> List[Dict[str, Any]]:
    """All postings sharing a JD body - the cross-source dedup / parse-once
    lookup. Two boards carrying the same requisition hash identically, so the
    extraction is spent ONCE and reused."""
    ch = _safe_str(content_hash, 64)
    if not _HEX_RE.match(ch):
        return []
    return list(_postings().find({"content_hash": ch}, _CARD_PROJECTION).limit(int(limit)))


def find_parsed_requirements(content_hash: str) -> Optional[Dict[str, Any]]:
    """Requirements already extracted for this exact JD body, at the current
    extractor version. Returns None when a parse is genuinely needed."""
    ch = _safe_str(content_hash, 64)
    if not _HEX_RE.match(ch):
        return None
    doc = _postings().find_one(
        {"content_hash": ch, "normalization_version": NORMALIZATION_VERSION,
         "requirements.extractor_version": EXTRACTOR_VERSION,
         "requirements.source_content_hash": ch, "level_evidence": {"$exists": False}},
        {"_id": 0, "requirements": 1},
    )
    return (doc or {}).get("requirements")


MAX_TITLE_PATTERN = 8000


def find_active_fresh(
    *,
    role_family: Optional[str] = None,
    role_families: Optional[Iterable[str]] = None,
    max_age_days: int = 7,
    cost_classes: Optional[Iterable[str]] = None,
    location_key: Optional[str] = None,
    work_mode: Optional[str] = None,
    seniority: Optional[str] = None,
    seniorities: Optional[Iterable[str]] = None,
    posted_before: Optional[datetime] = None,
    source: Optional[str] = None,
    sources: Optional[Iterable[str]] = None,
    industries: Optional[Iterable[str]] = None,
    tenants: Optional[Iterable[str]] = None,
    projection: Optional[Dict[str, Any]] = None,
    limit: int = 60,
    include_undated: bool = False,
    title_pattern: Optional[str | List[str]] = None,
    role_specialties: Optional[Iterable[str]] = None,
    duty_families: Optional[Iterable[str]] = None,
    exclude_families: Optional[Iterable[str]] = None,
    senior_years_limit: Optional[int] = None,
    now: Optional[datetime] = None,
    inventory_view=None,
) -> List[Dict[str, Any]]:
    """THE retrieval path: active + fresh, optionally by role family.

    `title_pattern` is one or more case-insensitive regexes on `title_raw`, applied as a
    FILTER on top of the indexed shape below - pass it with `role_families`
    so the index still bounds what is examined (`inventory_feed._title_slice`
    builds it from re.escape()d phrases, so user text is never an operator).

    `seniorities` is an EXACT set of bands (no unknown ride-along) and
    `posted_before` an upper bound on `posted_at`. Together they are how a
    caller asks for "the postings at these levels OLDER than what I already
    hold" - see `inventory_feed._own_level_slice`.

    Query shape (this is what the compound indexes in migrate_indexes.py are
    built from - equality, then sort, then range):

        {status: "active", role_family: <eq>, cost_class: {$in: [...]},
         posted_at: {$gte: cutoff}}  sort: {posted_at: -1}

    ADR-001: postings with an unknown date are never assumed fresh - hence the
    explicit posted_at_confidence gate. `include_undated` does not weaken that;
    see below.
    ADR-004: callers on the guest path pass cost_classes=["free"], which is
    enforced structurally here, before any read, not by configuration.

    `include_undated`
    -----------------
    Some vendors publish no date in their LISTING at all - iCIMS is the whole
    of it in practice, because its search results are HTML with the date only
    on the detail page. Those rows are stored with `posted_at: None` and
    `posted_at_confidence: "unknown"`, and the two gates above then exclude
    every one of them from every read. Measured on live inventory
    (2026-08-27): **9,456 active postings, 7,725 of them iCIMS**, crawled,
    normalized, stored and structurally unreachable. Whole employers were
    affected - `uscareers-pepsico` had 275 openings that no user could ever be
    shown.

    Excluding them was right in spirit and wrong in mechanism. The rule that
    matters is "never CLAIM a date we do not have"; hiding the job is a
    different and much more expensive decision, and it is the same mistake
    this module already calls out for `role_family: other` and
    `seniority: unknown` - unknown must not be used to exclude.

    So `include_undated=True` admits them on a bound we DO have:
    `first_seen_at`, the moment the crawler observed the posting live. That is
    a real lower bound on freshness rather than an assumption, it is indexed
    (`active_cost_first_seen_at`), and the row still carries
    `posted_at_confidence: "unknown"` so the surface renders it as undated
    instead of inventing a posting date. Sorting on `posted_at` descending
    puts them AFTER every dated row, which is the correct ordering: a row we
    can date outranks one we cannot.

    It stays OFF by default, and the guest path leaves it off, because ADR-001
    gives anonymous users a strict seven-day freshness promise that a
    first-seen bound cannot make.

    The undated rows are fetched as their OWN bounded query rather than ORed
    into the main one. That is not a style choice: the result is sorted by
    `posted_at` descending, an undated row sorts last by construction, and the
    dated set alone already exceeds `limit` for every real family - so a single
    merged query returns exactly zero undated rows no matter how the filter is
    written. Measured before this split: `include_undated=True` changed the
    result set by 0 rows out of 1,500. A guaranteed slice is what actually
    makes them reachable.

    Normalized role/title/skill retrieval only. No Atlas Search, no vector
    index: nothing in this repo benchmarks a recall or latency win from one,
    and an unbenchmarked search index is a standing cost with an unproven
    benefit.
    """
    now = now or _now()
    cutoff = now - timedelta(days=max(0, int(max_age_days)))
    classes = [c for c in (cost_classes or COST_CLASSES) if c in COST_CLASSES]
    query: Dict[str, Any] = {
        "status": STATUS_ACTIVE,
        "cost_class": {"$in": classes} if len(classes) != 1 else classes[0],
    }
    query["posted_at"] = {"$gte": cutoff}
    query["posted_at_confidence"] = {"$ne": CONFIDENCE_UNKNOWN}
    # Role family accepts a SET, not just one value. A resume rarely maps to a
    # single family cleanly (a "Platform Engineer" is legitimately devops and
    # software_engineering; a "Data Engineer" overlaps data_engineering and
    # data_analysis), and an over-tight equality filter is indistinguishable
    # from an empty inventory from the user's side. The candidate set is widened
    # here and narrowed by the SCORER, which is the component that actually
    # knows how well the resume fits.
    families = [f for f in (
        _safe_family(f) for f in (list(role_families or []) + [role_family])
    ) if f]
    seen_f = []
    for f in families:
        if f not in seen_f:
            seen_f.append(f)
    if len(seen_f) == 1:
        query["role_family"] = seen_f[0]
    elif seen_f:
        query["role_family"] = {"$in": seen_f}
    elif exclude_families and (title_pattern or duty_families):
        excluded = [v for v in map(_safe_family, exclude_families) if v]
        if excluded:
            query["role_family"] = {"$nin": excluded}
    lk = _safe_key(location_key, 160)
    if lk:
        query["locations.key"] = lk
    wm = _safe_key(work_mode, 20)
    if wm:
        query["work_mode"] = wm
    sen = _safe_family(seniority, 20)
    if sen:
        # Unknown rides along with whatever band was asked for. Most postings do
        # not state a level, so an equality filter here would hide the majority
        # of the market behind a distinction the employer never drew. Widening
        # RETRIEVAL cannot lower precision - `fit_score` decides ordering, and
        # it is the component that actually knows how well the candidate fits -
        # which is the same argument `role_family` above is built on.
        query["seniority"] = ({"$in": [sen, SENIORITY_UNKNOWN]}
                              if sen != SENIORITY_UNKNOWN else sen)
    exact = [b for b in (_safe_family(b, 20) for b in (seniorities or [])) if b]
    if exact:
        query["seniority"] = {"$in": exact} if len(exact) > 1 else exact[0]
        if senior_years_limit is not None and "senior" not in exact:
            # Keep the ordinary band query intact for callers with no years.
            query["$or"] = [{"seniority": query.pop("seniority")},
                            {"seniority": "senior", "requirements.jd.experience.min_years":
                             {"$gte": 0, "$lte": min(4, senior_years_limit)}}]
    before = _safe_dt(posted_before) if posted_before is not None else None
    if before is not None:
        query["posted_at"] = {"$gte": cutoff, "$lt": before}

    # Feed-tab filters. The authenticated tabs let a user narrow to a source, an
    # industry set or a specific company; those used to be applied by choosing
    # which catalog rows to crawl, which is meaningless once the crawl is
    # scheduled rather than per-request. They are read filters now.
    srcs = [s for s in (_safe_key(s, 60) for s in (sources or [])) if s]
    if srcs:
        query["source"] = {"$in": srcs} if len(srcs) > 1 else srcs[0]
    else:
        src = _safe_key(source, 60)
        if src:
            query["source"] = src
    inds = [i for i in (_safe_key(i, 40) for i in (industries or [])) if i]
    if inds:
        query["industry"] = {"$in": inds} if len(inds) > 1 else inds[0]
    tens = [t for t in (_safe_key(t, 120) for t in (tenants or [])) if t]
    if tens:
        query["tenant"] = {"$in": tens} if len(tens) > 1 else tens[0]
    if role_specialties:
        specialties = [s for s in map(_safe_family, role_specialties) if s]
        if not specialties:
            return []
        query["tech.role_specialties"] = {"$in": specialties[:40]}
    if duty_families:
        query["requirements.duty_families"] = {
            "$exists": True, "$in": [_safe_family(f) for f in duty_families][:20]}
    if title_pattern:
        patterns = [title_pattern] if isinstance(title_pattern, str) else title_pattern
        if not isinstance(patterns, list) or not all(
                isinstance(p, str) and 0 < len(p) <= MAX_TITLE_PATTERN for p in patterns):
            raise ValueError("invalid inventory title pattern")
        choices = [{"title_raw": {"$regex": p, "$options": "i"}} for p in patterns]
        if len(choices) == 1:
            query.update(choices[0])
        else:
            # One ordered, limited read. An attainable seniority filter can
            # already have its own $or, which must remain in force.
            query["$and"] = [{"$or": choices}]

    proj = projection or _CARD_PROJECTION
    lim = max(1, int(limit))
    # Bound supplemental reads even during the first scheduled index build.
    options = {"max_time_ms": 3500} if duty_families else {}

    def ordered_slice(criteria, order, size):
        # On the multikey specialty and duty indexes a narrower projection
        # can change the query plan and the ordering of equal-date rows.
        if (inventory_view is not None and proj is _CARD_PROJECTION
                and not duty_families and not role_specialties):
            try:
                rows = inventory_view.read(criteria, proj, order, size, options)
                if rows is not None:
                    return rows
            except Exception as exc:
                logger.warning("inventory index read fallback reason=%s", type(exc).__name__)
        return list(_postings().find(criteria, proj, **options).sort(order, -1).limit(size))

    dated = ordered_slice(query, "posted_at", lim)
    if not include_undated:
        return dated

    # Their own slice, on their own bound and their own sort. Capped at a
    # fifth of the budget so a source that publishes no dates cannot crowd out
    # the dated market, and appended AFTER the dated rows so the caller's
    # ordering still prefers a posting we can date.
    undated_query = dict(query)
    undated_query.pop("posted_at", None)
    undated_query["posted_at_confidence"] = CONFIDENCE_UNKNOWN
    undated_query["first_seen_at"] = {"$gte": cutoff}
    undated = ordered_slice(undated_query, "first_seen_at", max(1, lim // 5))
    return dated + undated


def find_stale_for_verification(
    source: str, *, older_than: datetime, limit: int = 200
) -> List[Dict[str, Any]]:
    """Maintenance path: active postings whose liveness has not been confirmed
    recently. Query: {status, source, last_verified_at: {$lt}} sort ascending -
    the oldest unverified first, so the sweep makes progress every tick."""
    cutoff = _safe_dt(older_than)
    if cutoff is None:
        raise ValueError("find_stale_for_verification requires a tz-aware datetime")
    return list(
        _postings()
        .find({"status": STATUS_ACTIVE, "source": _safe_key(source, 60),
               "last_verified_at": {"$lt": cutoff}},
              {"_id": 0, "job_id": 1, "source": 1, "source_job_id": 1,
               "canonical_url": 1, "last_verified_at": 1})
        .sort("last_verified_at", 1)
        .limit(max(1, int(limit)))
    )


def find_for_liveness_probe(
    source: str, *, limit: int = 200, first_seen_before: Optional[datetime] = None,
    probed_before: Optional[datetime] = None,
) -> List[Dict[str, Any]]:
    """Active postings due an apply-URL probe, least-recently-probed first.

    Sorting on `liveness_probed_at` ascending with missing-first is what makes a
    bounded sweep cover the whole inventory over time instead of re-probing the
    same head every tick.

    `first_seen_before` is a grace period, and it is not optional in practice: a
    posting discovered minutes ago may not have a live detail page yet (several
    ATSs publish to their list API before the public page propagates), and
    probing it would close a job that was never dead.
    """
    query: Dict[str, Any] = {
        "status": STATUS_ACTIVE,
        "source": _safe_key(source, 60),
        # No URL, nothing to probe - and never let a missing field look dead.
        "canonical_url": {"$nin": [None, ""]},
        # Muse supplies Workday observations. Never probe these links here.
        "origin": {"$ne": "muse"},
    }
    if first_seen_before is not None:
        cutoff = _safe_dt(first_seen_before)
        if cutoff is None:
            raise ValueError("find_for_liveness_probe requires a tz-aware datetime")
        query["first_seen_at"] = {"$lt": cutoff}
    fields = {"_id": 0, "job_id": 1, "source": 1, "source_job_id": 1,
              "canonical_url": 1, "liveness_probed_at": 1,
              "liveness_dead_strikes": 1}
    cap = max(1, int(limit))

    # TWO passes, never-probed first, rather than one sort on `liveness_probed_at`.
    # A single ascending sort relies on where the driver ranks a MISSING field,
    # which is not something to bet a sweep on: real MongoDB orders missing
    # first, mongomock does not, so the "oldest first" guarantee would hold in
    # production and silently invert under test. Asking the two questions
    # separately is explicit and behaves identically everywhere.
    never = list(
        _postings()
        .find(dict(query, liveness_probed_at={"$exists": False}), fields)
        .limit(cap)
    )
    if len(never) >= cap or probed_before is None:
        return never[:cap]

    cutoff = _safe_dt(probed_before)
    if cutoff is None:
        raise ValueError("find_for_liveness_probe requires a tz-aware datetime")
    aged = list(
        _postings()
        .find(dict(query, liveness_probed_at={"$lt": cutoff}), fields)
        .sort("liveness_probed_at", 1)
        .limit(cap - len(never))
    )
    return never + aged


def record_liveness_probe(
    source: str, source_job_id: str, *, alive: bool,
    now: Optional[datetime] = None,
) -> int:
    """Stamp a probe result and return the CONSECUTIVE dead-reading count.

    A live reading resets the counter to zero rather than decrementing it, so
    the strikes only ever mean "dead this many times in a row". The caller
    closes on a threshold; this function never closes, so there is exactly one
    place (`close_posting`) that can move a posting out of `active`.
    """
    now = now or _now()
    key = {"source": _safe_key(source, 60),
           "source_job_id": _safe_str(source_job_id, 200),
           "status": STATUS_ACTIVE}

    if alive:
        # Nothing to read back: a live reading always means zero strikes.
        _postings().update_one(
            key, {"$set": {"liveness_probed_at": now, "liveness_dead_strikes": 0}})
        return 0

    # `update_one` + a projected read rather than one `find_one_and_update`.
    # The increment is still atomic, which is the part that matters with several
    # Lambdas on one shard; only the read-back is separate, and a strike counter
    # that is momentarily one behind cannot close anything early - the threshold
    # is checked against a value that only ever grows. The alternative returns
    # the WHOLE posting (no other `find_one_and_update` in this module passes a
    # projection either), and pulling a JD body per probe to read one integer is
    # not a trade worth making.
    result = _postings().update_one(
        key, {"$set": {"liveness_probed_at": now}, "$inc": {"liveness_dead_strikes": 1}})
    if not result.matched_count:
        return 0
    doc = _postings().find_one(key, {"_id": 0, "liveness_dead_strikes": 1}) or {}
    try:
        return int(doc.get("liveness_dead_strikes") or 0)
    except (TypeError, ValueError):
        return 0


def resolve_jd(job_id: str) -> Optional[Dict[str, Any]]:
    """Server-side JD resolution for tailoring. The JD text NEVER comes from
    the client (SSRF / injection posture, mirroring
    `guest_service.find_cached_match`) - it comes from inventory, fetched and
    parsed ONCE, keyed by content_hash.

    Three tiers, in order, because the body no longer lives in Mongo and the
    posting itself may have aged out of it:

      1. the live posting + its JD blob in S3 (the normal case);
      2. the S3 ARCHIVE, for a posting a user pinned that retention has since
         removed from Mongo - this is what makes "you applied to it, so it is
         still here" true after the 7-day window closes;
      3. nothing. A caller that gets None must not fall back to client-supplied
         JD text.
    """
    doc = get_by_job_id(job_id)

    try:
        from services import job_content_store
    except Exception:  # pragma: no cover
        job_content_store = None  # type: ignore

    if doc is None:
        if job_content_store is None:
            return None
        archived = job_content_store.get_archived(job_id)
        if not archived:
            return None
        return {
            "job_id": archived.get("job_id"),
            "title": archived.get("title_raw") or "",
            "company": archived.get("employer_name") or "",
            "jd_text": archived.get("description_text") or "",
            "url": archived.get("canonical_url") or "",
            "content_hash": archived.get("content_hash"),
            "requirements": archived.get("requirements"),
            "archived": True,
        }

    jd_text = doc.get("description_text") or ""
    ref = doc.get("description_ref")
    if not jd_text and ref and job_content_store is not None:
        jd_text = job_content_store.get_jd(ref) or ""
    return {
        "job_id": doc.get("job_id"),
        "title": doc.get("title_raw") or "",
        "company": doc.get("employer_name") or "",
        "jd_text": jd_text,
        "url": doc.get("canonical_url") or "",
        "content_hash": doc.get("content_hash"),
        "requirements": doc.get("requirements"),
        "archived": False,
    }


# ---------------------------------------------------------------------------
# job_source_state - leases, watermarks, backoff (the SQS replacement)
# ---------------------------------------------------------------------------

def _state_key(source: str, shard: str) -> Dict[str, str]:
    return {"source": _safe_key(source, 60), "shard": _safe_key(shard, 120) or "default"}


def ensure_source_state(source: str, shard: str,
                        *, now: Optional[datetime] = None) -> Dict[str, Any]:
    """Create the shard's state doc if absent. Idempotent: $setOnInsert only,
    so calling it on every tick never disturbs a live lease or watermark."""
    now = now or _now()
    key = _state_key(source, shard)
    _source_state().update_one(
        key,
        {"$setOnInsert": {
            **key,
            "watermark": None, "cursor": None, "etag": None, "checkpoint": None,
            "lease_owner": None, "lease_expiry": None, "lease_acquired_at": None,
            "last_success_at": None, "last_error": None, "last_error_at": None,
            "retry_count": 0, "next_attempt_at": None, "created_at": now,
        }},
        upsert=True,
    )
    return _source_state().find_one(key)


#: How often each shard lists back to the EARLY-CAREER window (a "deep"
#: run). Every tick did, in f7f0175, and Workday throughput halved: paged
#: sources read ~4x the pages to find a few older early-career roles. Once a
#: day still re-sees (and so can close) every aged early-career posting.
DEEP_LIST_INTERVAL_HOURS = _env_int("JOB_INGEST_DEEP_LIST_HOURS", 24)


def deep_listing_first_hour(source: str, shard: str) -> int:
    """The UTC hour a shard's FIRST deep run may start - spread by a stable
    hash so the fleet does not go deep together after a deploy."""
    return zlib.crc32(f"{source}:{shard}".encode("utf-8")) % 24


def deep_listing_due(state: Optional[Dict[str, Any]], now: datetime, *,
                     source: str = "", shard: str = "") -> bool:
    """Whether this run of the shard should list back to the early-career window."""
    last = _safe_dt((state or {}).get("deep_listed_at"))
    if last is not None:
        return now - last >= timedelta(hours=DEEP_LIST_INTERVAL_HOURS)
    src = source or str((state or {}).get("source") or "")
    shd = shard or str((state or {}).get("shard") or "")
    return now.hour == deep_listing_first_hour(src, shd)


def mark_deep_listed(source: str, shard: str, *, now: Optional[datetime] = None) -> None:
    _source_state().update_one(_state_key(source, shard),
                               {"$set": {"deep_listed_at": now or _now()}})


def acquire_lease(
    source: str,
    shard: str,
    owner: str,
    *,
    ttl_seconds: int = LEASE_TTL_SECONDS,
    respect_backoff: bool = True,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Bounded concurrency without a queue (ADR-003).

    One guarded ``find_one_and_update``: the doc is claimed only if the lease
    is free, already ours (re-entrant renewal), or EXPIRED - the expiry check
    lives in the filter, so a crashed worker's shard is stealable without any
    external reaper. Returns the state doc on success, None if another live
    owner holds it or the shard is still in backoff.

    Lease expiry is the visibility timeout SQS would have provided; because it
    can lapse mid-run, every write in the run must remain idempotent.
    """
    now = now or _now()
    owner_id = _safe_str(owner, 80)
    if not owner_id:
        raise ValueError("acquire_lease requires an owner id")
    key = _state_key(source, shard)
    ensure_source_state(key["source"], key["shard"], now=now)

    clauses: List[Dict[str, Any]] = [{
        "$or": [
            {"lease_owner": None},
            {"lease_owner": owner_id},
            {"lease_expiry": None},
            {"lease_expiry": {"$lte": now}},
        ]
    }]
    if respect_backoff:
        clauses.append({"$or": [{"next_attempt_at": None},
                                {"next_attempt_at": {"$lte": now}}]})

    return _source_state().find_one_and_update(
        {**key, "$and": clauses},
        {"$set": {
            "lease_owner": owner_id,
            "lease_expiry": now + timedelta(seconds=max(1, int(ttl_seconds))),
            "lease_acquired_at": now,
        }},
        return_document=ReturnDocument.AFTER,
    )


def renew_lease(source: str, shard: str, owner: str,
                *, ttl_seconds: int = LEASE_TTL_SECONDS,
                now: Optional[datetime] = None) -> bool:
    """Extend OUR lease only. A worker whose lease already lapsed and was
    stolen gets False and must stop writing shard-progress."""
    now = now or _now()
    res = _source_state().update_one(
        {**_state_key(source, shard), "lease_owner": _safe_str(owner, 80),
         "lease_expiry": {"$gt": now}},
        {"$set": {"lease_expiry": now + timedelta(seconds=max(1, int(ttl_seconds)))}},
    )
    return bool(res.modified_count)


def release_lease(source: str, shard: str, owner: str) -> bool:
    """Release guarded by ownership: a worker that lost its lease cannot free
    the shard out from under the worker that stole it."""
    res = _source_state().update_one(
        {**_state_key(source, shard), "lease_owner": _safe_str(owner, 80)},
        {"$set": {"lease_owner": None, "lease_expiry": None}},
    )
    return bool(res.modified_count)


def advance_watermark(
    source: str,
    shard: str,
    owner: str,
    watermark: datetime,
    *,
    cursor: Optional[str] = None,
    etag: Optional[str] = None,
    checkpoint: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
) -> Optional[Dict[str, Any]]:
    """Monotonic watermark advance, guarded by lease ownership.

    The "$lt current" clause is IN THE FILTER, so an out-of-order or replayed
    update matches nothing and returns None rather than rewinding the shard and
    causing a re-scan of already-ingested pages. This is the ordering guarantee
    a FIFO queue would have supplied.
    """
    now = now or _now()
    wm = _safe_dt(watermark)
    if wm is None:
        raise ValueError("advance_watermark requires a timezone-aware datetime")
    updates: Dict[str, Any] = {"watermark": wm, "watermark_updated_at": now}
    if cursor is not None:
        updates["cursor"] = _safe_str(cursor, 500)
    if etag is not None:
        updates["etag"] = _safe_str(etag, 200)
    if isinstance(checkpoint, dict):
        updates["checkpoint"] = checkpoint
    return _source_state().find_one_and_update(
        {**_state_key(source, shard),
         "lease_owner": _safe_str(owner, 80),
         "$or": [{"watermark": None}, {"watermark": {"$lt": wm}}]},
        {"$set": updates},
        return_document=ReturnDocument.AFTER,
    )


def _backoff_seconds(retry_count: int) -> int:
    """Exponential backoff, capped. With no DLQ (ADR-003), backoff plus the
    `job_ingestion_runs` record IS the failure-isolation mechanism."""
    n = max(1, int(retry_count))
    return int(min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** (n - 1))))


def record_failure(source: str, shard: str, error: Any,
                   *, owner: Optional[str] = None,
                   now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    """Atomic $inc of retry_count, then a backoff derived FROM the incremented
    value returned by the same operation - never a read-then-write."""
    now = now or _now()
    key = _state_key(source, shard)
    flt: Dict[str, Any] = dict(key)
    if owner:
        flt["lease_owner"] = _safe_str(owner, 80)
    doc = _source_state().find_one_and_update(
        flt,
        {"$inc": {"retry_count": 1},
         "$set": {"last_error": _safe_str(error, 500), "last_error_at": now}},
        return_document=ReturnDocument.AFTER,
    )
    if not doc:
        return None
    delay = _backoff_seconds(doc.get("retry_count") or 1)
    return _source_state().find_one_and_update(
        {**key, "retry_count": doc.get("retry_count")},
        {"$set": {"next_attempt_at": now + timedelta(seconds=delay),
                  "backoff_seconds": delay}},
        return_document=ReturnDocument.AFTER,
    ) or doc


def record_success(source: str, shard: str,
                   *, owner: Optional[str] = None,
                   now: Optional[datetime] = None) -> bool:
    now = now or _now()
    flt: Dict[str, Any] = dict(_state_key(source, shard))
    if owner:
        flt["lease_owner"] = _safe_str(owner, 80)
    res = _source_state().update_one(
        flt,
        {"$set": {"last_success_at": now, "last_error": None, "retry_count": 0,
                  "next_attempt_at": None, "backoff_seconds": 0}},
    )
    return bool(res.modified_count)


def get_source_state(source: str, shard: str) -> Optional[Dict[str, Any]]:
    return _source_state().find_one(_state_key(source, shard))


def due_shards(source: Optional[str] = None, *, limit: int = 50,
               now: Optional[datetime] = None) -> List[Dict[str, Any]]:
    """Shards eligible to run: not leased (or lease expired) and out of
    backoff. This is the scheduler's pick list, replacing a queue receive."""
    now = now or _now()
    query: Dict[str, Any] = {
        "$and": [
            {"$or": [{"lease_owner": None}, {"lease_expiry": None},
                     {"lease_expiry": {"$lte": now}}]},
            {"$or": [{"next_attempt_at": None}, {"next_attempt_at": {"$lte": now}}]},
        ]
    }
    src = _safe_key(source, 60)
    if src:
        query["source"] = src
    return list(_source_state().find(query).limit(max(1, int(limit))))


# ---------------------------------------------------------------------------
# job_ingestion_runs - observability (the DLQ we do not have)
# ---------------------------------------------------------------------------

def start_run(source: str, shard: str, *, trace_id: Optional[str] = None,
              now: Optional[datetime] = None) -> str:
    now = now or _now()
    run_id = uuid.uuid4().hex
    key = _state_key(source, shard)
    _runs().insert_one({
        "run_id": run_id,
        **key,
        "status": "running",
        "trace_id": _safe_str(trace_id, 80) or run_id,
        "started_at": now,
        "finished_at": None,
        "duration_ms": None,
        "counts": {"fetched": 0, "upserted": 0, "created": 0, "changed": 0,
                   "unchanged": 0, "closed": 0, "parsed": 0, "errors": 0},
        "failures": [],
        "expire_at": now + timedelta(days=RUN_RETENTION_DAYS),
    })
    return run_id


def bump_run_counts(run_id: str, **counts: int) -> None:
    """Atomic $inc per counter. Several Lambdas may contribute to one run;
    read-modify-write here would silently lose increments."""
    rid = _safe_str(run_id, 64)
    inc = {f"counts.{_safe_key(k, 40)}": int(v)
           for k, v in (counts or {}).items() if isinstance(v, int)}
    if not rid or not inc:
        return
    _runs().update_one({"run_id": rid}, {"$inc": inc})


def record_run_failure(run_id: str, message: Any, *, item: Any = None) -> None:
    """Bounded failure list: $push with $slice keeps the doc from growing
    without limit when a shard fails thousands of items."""
    rid = _safe_str(run_id, 64)
    if not rid:
        return
    _runs().update_one(
        {"run_id": rid},
        {"$push": {"failures": {"$each": [{
            "message": _safe_str(message, 300),
            "item": _safe_str(item, 200),
            "at": _now(),
        }], "$slice": -50}},
         "$inc": {"counts.errors": 1}},
    )


def finish_run(run_id: str, *, status: str = "succeeded",
               now: Optional[datetime] = None) -> Optional[Dict[str, Any]]:
    now = now or _now()
    rid = _safe_str(run_id, 64)
    doc = _runs().find_one({"run_id": rid}, {"started_at": 1})
    duration = None
    started = _safe_dt((doc or {}).get("started_at"))
    if started:
        duration = int((now - started).total_seconds() * 1000)
    return _runs().find_one_and_update(
        {"run_id": rid},
        {"$set": {"status": _safe_key(status, 20) or "succeeded",
                  "finished_at": now, "duration_ms": duration}},
        return_document=ReturnDocument.AFTER,
    )


def recent_runs(source: Optional[str] = None, *, limit: int = 20) -> List[Dict[str, Any]]:
    query: Dict[str, Any] = {}
    src = _safe_key(source, 60)
    if src:
        query["source"] = src
    return list(_runs().find(query, {"_id": 0}).sort("started_at", -1).limit(int(limit)))


# ---------------------------------------------------------------------------
# job_match_snapshots bridge (ADDITIVE ONLY - the existing path keeps working)
# ---------------------------------------------------------------------------

def link_snapshot_jobs(snapshot_id: str, match_to_job: Dict[str, str]) -> int:
    """Attach canonical job ids to an existing snapshot.

    The existing snapshot doc stores full JD text per guest per day under
    `jd_sources` (guest_service:1794-1809, capped at GUEST_JD_SOURCES_MAX after
    the Atlas 512MB incident). That path is LEFT WORKING. This adds
    `job_refs: {match_id -> job_id}` and a flat `job_ids` array beside it, so
    new readers can resolve the JD from inventory - fetched and parsed once -
    instead of from a per-guest copy.

    match_ids are validated as hex before being used as a dotted field path: a
    key containing "." or "$" would otherwise write into an unintended path.
    """
    sid = _safe_str(snapshot_id, 64)
    if not sid or not isinstance(match_to_job, dict):
        return 0
    sets: Dict[str, str] = {}
    job_ids: List[str] = []
    for match_id, job_id in list(match_to_job.items())[:200]:
        mid = _safe_str(match_id, 64)
        jid = _safe_str(job_id, 64)
        if not _HEX_RE.match(mid) or not _HEX_RE.match(jid):
            continue
        sets[f"job_refs.{mid}"] = jid
        job_ids.append(jid)
    if not sets:
        return 0
    res = _snapshots().update_one(
        {"snapshot_id": sid},
        {"$set": {**sets, "inventory_linked_at": _now()},
         "$addToSet": {"job_ids": {"$each": job_ids}}},
    )
    return len(sets) if res.matched_count else 0


def snapshot_job_ref(snapshot_id: str, match_id: str) -> Optional[str]:
    """Resolve a served match_id to its canonical job_id, or None when the
    snapshot predates inventory linking (read-path default: callers fall back
    to the existing jd_sources path)."""
    sid = _safe_str(snapshot_id, 64)
    mid = _safe_str(match_id, 64)
    if not sid or not _HEX_RE.match(mid):
        return None
    doc = _snapshots().find_one({"snapshot_id": sid}, {"_id": 0, "job_refs": 1})
    return ((doc or {}).get("job_refs") or {}).get(mid)
