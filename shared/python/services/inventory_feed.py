"""The authenticated feed tabs, served from the canonical inventory.

`workday_jobs_service.run_workday_jobs_search` and
`career_pages_service.run_career_pages_search` each answer one tab by crawling
their whole catalog live: 1013 Workday tenants crossed with up to 6 query terms,
and 1309 career-page companies, inside the user's request, against a 210s
budget. That is the same fan-out ADR-003 removed from the guest path.

This module answers those tabs from `job_postings` instead. It is deliberately
a SEPARATE module rather than an edit inside those two functions:

* the legacy path stays byte-for-byte intact as a fallback, so a cold shard or
  a bad deploy is one env var away from the old behaviour;
* the payload contract is asserted in one place instead of two;
* scoring moves onto the shared engine (below) without having to unpick the
  two legacy scorers first.

Scoring
-------
Rows are scored with `fit_score`, the ADR-002 engine that already serves the
guest path, using the requirement profile the crawler extracted. The legacy
`_score_jobs` in each service cannot be reused here: it reads `description`,
and inventory rows deliberately carry no JD text (bodies live in S3). Using
`fit_score` is also what ADR-002 asked for - "a single versioned engine, shared
by guest and authenticated paths" - so selection and display stop disagreeing.

The tab's own presentation helpers (`_attach_feasibility`, sponsorship,
window counts) are reused as-is, so what changes is where candidates come from
and how they are scored, not how they are rendered.
"""
from __future__ import annotations

import logging
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from functools import cached_property
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

logger = logging.getLogger(__name__)

SOURCE_WORKDAY = "workday"
SOURCE_CAREER = "career-pages"
# Oracle and iCIMS are ingested under their own source keys (ADR-004 shards)
# but they belong on the career-pages tab: they are "not Workday". Querying
# only `career-pages` would hide every ORC/iCIMS requisition from seekers.
CAREER_FEED_SOURCES = ("career-pages", "oracle", "icims")

# How many postings the ranking stage considers.
#
# Retrieval is `(posted_at DESC)`, so this is not a sample of the market - it
# is a TIME SLICE of it, and the width of that slice is whatever the crawler
# has ingested most recently. At 1,500 it was about ONE DAY of a thirty-day
# window: measured on one live account, 1,500 candidates covered 2 days and
# surfaced 72 Amazon requisitions out of 5,794 eligible postings. The user
# read the result as "Amazon shows while the search runs, then disappears",
# which is exactly what a slice that moves under you looks like.
#
# 4,000 covers ~7 days and 182 Amazon requisitions for the same account, at
# ~7.0s per source against ~5.2s (the jobs Lambda's budget is 60s and the
# three sources are fetched in parallel by the client). The cost is almost
# entirely `_score_rows` at ~2.2 ms/row - the `_in_family` filter that runs
# after it removes ~0%, so there is no cheaper ordering of the stages to
# find. Raising it further is a straight latency trade: 6,000 covers 7 days
# at ~10s, 10,000 covers 13 days at ~14.5s.
CANDIDATE_LIMIT = int(os.getenv("FEED_INVENTORY_CANDIDATES", "4000") or 4000)
# Below this the inventory is treated as not yet warm for the requested slice
# and the caller falls back to the live crawl. A thin tab is a worse answer
# than a slow one.
MIN_ROWS = int(os.getenv("FEED_INVENTORY_MIN_ROWS", "25") or 25)
# The authenticated tabs are browse surfaces, not the guest freshness promise
# (ADR-001 keeps the strict 7-day gate for guests only).
WINDOW_DAYS = int(os.getenv("FEED_INVENTORY_WINDOW_DAYS", "30") or 30)
GLOBAL_KEEP = 1500
#: The For-you board carries every country (2026-11-16): US cards exactly as
#: before (capped at GLOBAL_KEEP), plus up to this many cards from elsewhere,
#: tagged `geo_us: false`, so picking another country is a filter in the
#: browser and never a new search. Kept apart so they never displace a US card.
INTL_KEEP = int(os.getenv("FEED_INTL_KEEP", "400") or 400)

#: Collapse (employer, title) across cities into one card. ON by default; the
#: flag exists so a feed regression can be reverted from the console rather
#: than by a deploy.
LOCATION_ROLLUP = (os.getenv("FEED_LOCATION_ROLLUP", "1") or "1").strip().lower() \
    not in ("0", "false", "no", "off")
#: How many other cities one card names before it just reports the count.
LOCATION_ROLLUP_CAP = int(os.getenv("FEED_LOCATION_ROLLUP_CAP", "5") or 5)


def enabled() -> bool:
    """`FEED_MATCH_MODE=scan` is the rollback to the legacy live crawl."""
    return (os.getenv("FEED_MATCH_MODE") or "inventory").strip().lower() != "scan"


# ---------------------------------------------------------------------------
# Inventory doc -> tab row
# ---------------------------------------------------------------------------

#: Display names for sources that predate the provider registry, or that are
#: not providers at all.
_ATS_LABEL_STATIC = {
    "greenhouse": "Greenhouse", "lever": "Lever", "ashby": "Ashby",
    "smartrecruiters": "SmartRecruiters", "workable": "Workable",
    "recruitee": "Recruitee", "workday": "Workday",
    "neogov": "GovernmentJobs",
    "amazon": "Amazon Jobs",
}


def _ats_key(vendor: str) -> str:
    """The form `job_postings.ats` is STORED in.

    `job_inventory_service._safe_key` keeps only `[a-z0-9-]`, so the vendor key
    `oracle_orc` lands in the document as `oracle-orc`. A label table keyed on
    the vendor form therefore missed every Oracle row and rendered the badge as
    the generic "Career Page".
    """
    import re
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-",
                                     str(vendor or "").lower())).strip("-")


def _ats_labels() -> Dict[str, str]:
    """`{stored ats key: display name}` for every vendor we can crawl.

    Derived from the provider registry rather than hand-listed, so a vendor
    added there is labelled here without a second edit — the same reason
    ADR-004 §4.1 derives the crawler's tables. A hand-written table is how
    Oracle ended up mislabelled and how UKG, Paylocity, Rippling, Cornerstone
    and JazzHR would have been.
    """
    labels = dict(_ATS_LABEL_STATIC)
    try:
        from services.ats_providers import registry as ats_registry
        for provider in ats_registry.all_providers():
            labels.setdefault(_ats_key(provider.vendor),
                              provider.label or provider.vendor)
            labels[_ats_key(provider.vendor)] = provider.label or provider.vendor
    except Exception:  # pragma: no cover - the feed must render regardless
        pass
    return labels


_ATS_LABEL = _ats_labels()


#: Extra candidates fetched for an early-career user's own levels.
OWN_LEVEL_SLICE = int(os.getenv("FEED_INVENTORY_OWN_LEVEL_SLICE", "2500") or 2500)


def _own_level_slice(docs: List[Dict[str, Any]], user_email: str,
                     **retrieval: Any) -> List[Dict[str, Any]]:
    """The intern / entry postings OLDER than the candidate window, for a user
    whose own level is intern or entry.

    Retrieval is newest-first and capped at `CANDIDATE_LIMIT`. Early-career
    postings are kept 30 days and everything else 7, so for an early-career
    user most of what they came for is older than the newest 4,000 rows and
    was never a candidate at all. Cross-checked against employers' own boards
    for every real user (2026-10-06): 51 of the 128 in-inventory roles missing
    from their boards were lost here - 55 of 94 for one intern+entry profile,
    Stripe's "Software Engineer, Early Career" (18 days old) among them.

    Same remedy as the undated slice in `find_active_fresh`: a guaranteed
    slice of its own, appended after the dated window. Only for early-career
    levels - no other level outlives the window - and only when the window
    was actually full.
    """
    if not user_email or len(docs) < CANDIDATE_LIMIT:
        return []
    try:
        from services import experience_view
        from services import job_inventory_service as inv
        view = (experience_view.for_user(user_email) or {}).get("levels") or []
        levels = [b for b in view if b in inv.EARLY_CAREER_LEVELS]
        if not levels:
            return []
        dated = [d["posted_at"] for d in docs if isinstance(d.get("posted_at"), datetime)]
        if not dated:
            return []
        have = {d.get("job_id") for d in docs}
        older = inv.find_active_fresh(
            seniorities=levels, posted_before=min(dated),
            max_age_days=WINDOW_DAYS, limit=OWN_LEVEL_SLICE, **retrieval)
        return [d for d in older if d.get("job_id") not in have]
    except Exception as exc:
        logger.warning("inventory_feed: own-level slice failed (%s)", type(exc).__name__)
        return []


#: Per-family guaranteed candidates for a user who searches several families.
FAMILY_SLICE = int(os.getenv("FEED_INVENTORY_FAMILY_SLICE", "1500") or 1500)


def _family_slices(docs: List[Dict[str, Any]], families: List[str],
                   **retrieval: Any) -> List[Dict[str, Any]]:
    """Older postings of a family the shared window crowded out.

    The window is the newest `CANDIDATE_LIMIT` rows across ALL of a user's
    families, so a big family fills it and a small one loses everything past
    its first day or two. Measured 2026-10-23: a data-science user whose
    search also carries software titles had "Data Scientist" at Booz Allen,
    JPMorgan, AbbVie and PayPal - three days old, title searched - never
    scored, and own-family recall of 0.59 against 0.81-0.93 for everyone
    else. Software posts ~1,500 rows a day; data science ~500.

    A family holding less than its even share of a FULL window gets up to
    `FAMILY_SLICE` of its own rows older than the window, newest first.
    """
    if len(families) < 2 or len(docs) < CANDIDATE_LIMIT:
        return []
    try:
        from services import job_inventory_service as inv
        dated = [d["posted_at"] for d in docs if isinstance(d.get("posted_at"), datetime)]
        if not dated:
            return []
        oldest = min(dated)
        have = {d.get("job_id") for d in docs}
        fair = CANDIDATE_LIMIT // (2 * len(families))
        out: List[Dict[str, Any]] = []
        for fam in families:
            if sum(1 for d in docs if d.get("role_family") == fam) >= fair:
                continue
            older = inv.find_active_fresh(role_families=[fam], posted_before=oldest,
                                          max_age_days=WINDOW_DAYS, limit=FAMILY_SLICE,
                                          **retrieval)
            for d in older:
                if d.get("job_id") not in have:
                    have.add(d.get("job_id"))
                    out.append(d)
        return out
    except Exception as exc:
        logger.warning("inventory_feed: family slice failed (%s)", type(exc).__name__)
        return []


#: Title-matched candidates fetched from beyond the candidate window.
TITLE_SLICE = int(os.getenv("FEED_INVENTORY_TITLE_SLICE", "1500") or 1500)
_SENIORITY_WORDS = re.compile(r"\b(sr|senior|jr|junior|lead|principal|staff|associate|entry|"
                              r"level|i{1,3}|iv|[1-4])\b\.?", re.IGNORECASE)
_GENERIC_TITLE_WORDS = frozenset({"engineer", "developer", "analyst", "manager", "scientist",
                                  "specialist", "consultant", "architect", "administrator",
                                  "intern", "associate", "lead"})


def title_phrases(titles: Iterable[str], cap: int = 40) -> List[str]:
    """The user's titles as phrases a posting title must contain, seniority
    words aside: "Senior Data Engineer II" -> "data engineer". A lone generic
    noun ("Engineer") is not a phrase - it would match the whole market."""
    out: List[str] = []
    for t in titles:
        words = re.findall(r"[a-z0-9+#]+", _SENIORITY_WORDS.sub(" ", str(t or "").lower()))
        phrase = " ".join(words)
        if phrase and (len(words) > 1 or phrase not in _GENERIC_TITLE_WORDS) \
                and phrase not in out:
            out.append(phrase)
        if len(out) >= cap:
            break
    return out


def title_patterns(titles: Iterable[str], *, cap: int = 40) -> List[str]:
    """Bounded regexes matching any of `title_phrases`, words in
    order with punctuation or a seniority word between them ("Data Engineer",
    "Sr. Data Engineer II", "Data - Engineer"), never inside another word."""
    from services.job_inventory_service import MAX_TITLE_PATTERN
    gap = (r"[^a-z0-9+#]+(?:(?:sr|senior|jr|junior|lead|principal|staff|[1-4]|i{1,3}|iv)"
           r"\.?[^a-z0-9+#]+)?")
    # The gaps can make 40 saved titles plus 12 targets exceed one Mongo
    # regex. Split only between complete phrases, never inside a regex.
    start, end = r"(?<![a-z0-9])(?:", r")(?![a-z0-9])"
    patterns = []
    body = ""
    for phrase in title_phrases(titles, cap=cap):
        term = gap.join(re.escape(word) for word in phrase.split())
        if len(start + term + end) > MAX_TITLE_PATTERN:
            # An oversized legacy value must not break other valid titles.
            continue
        if body and len(start + body + "|" + term + end) > MAX_TITLE_PATTERN:
            patterns.append(start + body + end)
            body = ""
        body = body + "|" + term if body else term
    if body:
        patterns.append(start + body + end)
    return patterns


def title_pattern(titles: Iterable[str], *, cap: int = 40) -> str:
    """The same alternatives for the in-process family check."""
    return "|".join(title_patterns(titles, cap=cap))


def _title_slice(docs: List[Dict[str, Any]], titles: List[str], families: List[str],
                 user_email: str, **retrieval: Any) -> List[Dict[str, Any]]:
    """Postings TITLED like the user's own titles, older than the window.

    The window is the newest `CANDIDATE_LIMIT` rows across the user's families,
    which for a broad profile is two or three days of the market; the own-level
    slice reads only exact bands (most postings state none) and the family
    slices are a few hundred rows each. Replaying every real user's board
    against everything crawled in the week (2026-11-03): today's title-matched
    postings were 97-100% listed, the week's 76-89%, and every miss was never
    RETRIEVED - "Software Engineer II - Slack", "AI/ML Software Engineer",
    five to seven days old - while the board kept cards scoring 12.

    Same remedy as the other slices: a guaranteed slice of its own. In the
    user's families (the compound index bounds what Mongo examines: 13k rows
    and 0.3 s per tab, measured live, against 173k and 3 s without it) and at
    the user's levels or an unstated one.
    """
    if not titles or not families or len(docs) < CANDIDATE_LIMIT:
        return []
    try:
        from services import experience_view
        from services import job_inventory_service as inv
        from services.experience_view import _VIEW_OF_BAND
        pattern = title_patterns(titles)
        dated = [d["posted_at"] for d in docs if isinstance(d.get("posted_at"), datetime)]
        if not pattern or not dated:
            return []
        levels = (experience_view.for_user(user_email) or {}).get("levels") or [] \
            if user_email else []
        bands = sorted({b for b, v in _VIEW_OF_BAND.items() if v in levels})
        have = {d.get("job_id") for d in docs}
        older = inv.find_active_fresh(
            role_families=families, posted_before=min(dated), max_age_days=WINDOW_DAYS,
            seniorities=(bands + [inv.SENIORITY_UNKNOWN]) if bands else None,
            title_pattern=pattern, limit=TITLE_SLICE, **retrieval)
        return [d for d in older if d.get("job_id") not in have]
    except Exception as exc:
        logger.warning("inventory_feed: title slice failed (%s)", type(exc).__name__)
        return []


_AMBIGUOUS_CODING_TITLE = re.compile(
    r"^(?:(?:senior|sr\.?|lead|junior|jr\.?)\s+)?"
    r"(?:coder|professional coder|coding integrity specialist|cdi reviewer)\b", re.I)


def _neighbor_titles(families: Iterable[str]) -> str:
    """Bounded extra title search while stored family indexes catch up."""
    from services import fit_score
    wanted = set(families)
    patterns = []
    if "medical_coding" in wanted:
        patterns.extend(re.escape(t).replace(r"\ ", "[ -]") for t in fit_score.ROLE_FAMILIES["medical_coding"])
        patterns.append(fit_score.CLINICAL_AUDITOR.pattern)
        patterns.append(r"coder\s*[-,:/]\s*(?:inpatient|outpatient)")
        # Some hospitals use only the occupation and a grade or department.
        # A candidate still needs evidence in the description below.
        patterns.append(_AMBIGUOUS_CODING_TITLE.pattern)
    if "retail" in wanted:
        patterns.append(r"(?:grocery|dairy|bakery|frozen|produce|meat|deli|delicatessen|courtesy|"
                        r"floral|pay station|fresh) clerk|floral designer|stock assistant manager")
    if "hospitality" in wanted:
        patterns.append(r"(?:grille?|prep) cook")
    if "allied_health" in wanted:
        patterns.append(r"p?harmacy technician")
    if wanted.intersection({"software_engineering", "devops", "data_engineering",
                            "data_science", "security", "qa"}):
        patterns.append(fit_score.INTEGRATION_ARCHITECT.pattern)
        patterns.extend(pattern.pattern for pattern in fit_score.SPECIALIST_TITLES.values())
        patterns.append(
            r"(?:cloud (?:support|platform security|security)|data infra|python|java|"
            r"forward deployed|application security|infrastructure security) engineer|"
            r"(?:java|python) (?:etrading|platform|backend|application) developer|"
            r"engineer\s*[-,:]\s*(?:java|python) platform|(?:junior|associate) developer")
        patterns.append(
            r"(?:cloud|devops|devsecops|platform|site reliability|sre|data|ml|ai|"
            r"machine learning|automation|infrastructure|software|back[ -]?end|full[ -]?stack)"
            r"(?:[ /&-]+(?:network|platform|infrastructure|experience|automation|ai|ml|data|software|"
            r"reliability|solutions?|applications?|development|systems?)){0,2}"
            r"[ -]+(?:engineer(?:ing)?|developer|architect)|"
            r"(?:servicenow|python|java|salesforce|applications?)[ -]+developer")
    return r"\b(?:" + "|".join(patterns) + r")\b" if patterns else ""


def _physical_duties(title: str, requirements: Dict[str, Any]) -> bool:
    """Reinterpret old reliability and prototyping rows without reading S3."""
    title = title.lower()
    if "reliability" not in title and "prototyping" not in title:
        return False
    from services import fit_score
    jd = requirements.get("jd")
    skills = (jd.get("additional_skills") or []) if isinstance(jd, dict) else []
    duties = " ".join(map(str, [*skills, *(requirements.get("required_skills") or [])]))
    return fit_score.engineering_specialty(title, duties.lower()) == "physical_engineering"


def _clinical_coder(title: str, requirements: Dict[str, Any]) -> bool:
    """A short 'Coder' title alone cannot disambiguate software and healthcare."""
    if not _AMBIGUOUS_CODING_TITLE.match(title.strip()):
        return False
    if "healthcare" not in (requirements.get("industries") or []):
        return False
    from services import fit_score
    if fit_score.classify_role(title) is not None:
        return False
    jd = requirements.get("jd")
    skills = (jd.get("additional_skills") or []) if isinstance(jd, dict) else []
    evidence = [*skills, *(requirements.get("required_skills") or [])]
    if any(re.search(r"\bsoftware (?:development|engineering|programming)\b", str(s), re.I)
           for s in evidence):
        return False
    return any(re.search(r"\b(?:clinical documentation|coding compliance|icd[- ]?10|hcpcs|medical records|"
                         r"medical billing|medical coding|health information management)\b", str(s), re.I)
               for s in evidence)


def _senior_limit(view: Dict[str, Any]) -> Optional[int]:
    levels = set(view.get("levels") or [])
    years = view.get("years")
    if ("senior" not in levels and levels.intersection({"entry", "mid"})
            and isinstance(years, int) and years >= 0):
        return min(4, years)
    return None


def _apply_experience_view(row: Dict[str, Any], view: Dict[str, Any]) -> None:
    """Use the explicit JD minimum only for a supported, attainable senior posting."""
    fixed = row.pop("_fixed_level", False)
    if row.get("seniority") != "senior" or fixed or not _supported_match(row, require_alignment=True):
        return
    limit = _senior_limit(view)
    req = row.get("_requirements") or {}
    minimum = ((req.get("jd") or {}).get("experience") or {}).get("min_years")
    if (limit is None or not isinstance(minimum, (int, float)) or not 0 <= minimum <= limit
            or (req.get("required_years") is not None and req["required_years"] > limit)):
        return
    levels = view["levels"]
    if "mid" in levels or minimum <= 2:
        row["posted_seniority"] = "senior"
        row["seniority"] = "mid" if "mid" in levels else "entry"
        row["experience_minimum"] = minimum


def _personal_candidates(titles: List[str], families: List[str], user_email: str,
                         *, profiles=(), window=None, load_window=None, **retrieval: Any) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Read the user's level independently of the newest all-level window.

    A posted_before cursor loses ties (entire days at some employers).
    Query target titles outside stored families separately so even a small
    board can recover a stale classification. Both reads keep source filters.
    """
    from services import experience_view, job_inventory_service as inv

    experience = experience_view.for_user(user_email)
    view = experience.get("levels") or []
    bands = [b for b, level in experience_view._VIEW_OF_BAND.items() if level in view]
    filters = dict(retrieval, max_age_days=WINDOW_DAYS, include_undated=True,
                   seniorities=bands + [inv.SENIORITY_UNKNOWN] if bands else None,
                   senior_years_limit=_senior_limit(experience))

    def read(**query: Any) -> List[Dict[str, Any]]:
        try:
            return inv.find_active_fresh(**query, **filters)
        except Exception as exc:
            logger.warning("inventory_feed: additional candidates unavailable (%s)", type(exc).__name__)
            return []

    # A full all-level window plus the old slices still cut through a
    # senior/staff search. Give the independent level read its own headroom.
    limit = 2 * (CANDIDATE_LIMIT + OWN_LEVEL_SLICE + TITLE_SLICE)
    pattern = title_patterns(titles, cap=52)
    if _hr_systems_only(titles, set(families)):
        from services import fit_score
        pattern.append(fit_score.HR_PLATFORM)
    if "hardware_engineering" in families:
        from services import fit_score
        pattern.append("^" + fit_score.INDUSTRIAL_CANDIDATE.pattern + "$")
        pattern.append(fit_score._POWER_ROLE.pattern)
    if families == ["medical_coding"]:
        # Newly classified occupations have few indexed rows. Combine exact
        # and alternative titles into one bounded read across legacy buckets.
        # Broader profiles retain independent budgets below.
        choices = [_neighbor_titles(families), *pattern]
        combined = "|".join(choices)
        pattern = combined if len(combined) <= inv.MAX_TITLE_PATTERN else choices

    # The direct-title and adjacent-title budgets do not depend on which
    # postings fill the first window. Overlap their round trips with it.
    # Keep merge order fixed even when the adjacent read returns first.
    clinical = families == ["medical_coding"]
    neighbors = "" if clinical else _neighbor_titles(families)
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="board-read") as pool:
        direct = adjacent_titles = None
        if pattern:
            extra = {} if clinical else {"exclude_families": families}
            direct = pool.submit(read, title_pattern=pattern, limit=TITLE_SLICE, **extra)
        if neighbors:
            adjacent_titles = pool.submit(read, exclude_families=families,
                                          title_pattern=neighbors, limit=limit)
        if load_window is not None:
            window.extend(load_window())
        # The two slices of the initial family query have independent limits.
        # When neither filled, adding a level predicate cannot find another row.
        # All original rows remain in build_feed's union, including unknown levels.
        complete = False
        if window is not None and len(window) < CANDIDATE_LIMIT + max(1, CANDIDATE_LIMIT // 5):
            unknown = sum(d.get("posted_at_confidence") == inv.CONFIDENCE_UNKNOWN for d in window)
            complete = len(window) - unknown < CANDIDATE_LIMIT and unknown < max(1, CANDIDATE_LIMIT // 5)
        own = [] if complete else read(role_families=families, limit=limit)
        targets = direct.result() if direct else []
        if clinical:
            return own, targets
        if pattern:
            undated = sum(d.get("posted_at_confidence") == inv.CONFIDENCE_UNKNOWN for d in own)
            if not complete and (not own or len(own) - undated >= limit or undated >= max(1, limit // 5)):
                # Even the level-specific window may be full.
                targets.extend(read(role_families=families, title_pattern=pattern, limit=TITLE_SLICE))
        if adjacent_titles:
            targets.extend(adjacent_titles.result())
    # Keep a separate bounded budget for nonstandard titles in adjacent
    # fields. Require both the specialty and the applied skills on ONE CV.
    from services import fit_score
    evidence = []
    for entry in profiles:
        prof = entry.get("profile") or {}
        specs = set((prof.get("tech") or {}).get("role_specialties") or ()) - {"general_software"}
        skills = set(fit_score._hard_skills(prof.get("experience_skills") or ()))
        if specs and len(skills) >= 3:
            evidence.append((specs, skills))
    if evidence:
        adjacent = read(exclude_families=families, limit=TITLE_SLICE,
                        role_specialties=sorted(set.union(*(s for s, _ in evidence))),
                        title_pattern=r"\b(?:cloud|data|database|applications?|devsecops|devops|"
                                      r"back[ -]?end|front[ -]?end|full[ -]?stack|software|site reliability|"
                                      r"kubernetes|container|distributed systems|platform|analytics|"
                                      r"information security|cybersecurity|java|python|mlops|business intelligence)"
                                      r"\b.{0,48}\b(?:engineer(?:ing)?|architect|developer|programmer|"
                                      r"specialist|administrator|analyst|scientist|technologist)\b")
        for doc in adjacent:
            req = (doc.get("requirements") or {}).get("required_skills") or []
            spec = (doc.get("tech") or {}).get("role_specialties") or []
            if any(s.intersection(spec) and len(k.intersection(req)) >= 3 for s, k in evidence):
                targets.append(doc)
    # Disjoint from the ordinary retrieval paths. Keep a single resume's
    # work/project evidence with the candidate until that resume is scored.
    from services import opportunity_recall as recall
    secondary = sorted(set(families) & recall.FAMILIES)
    if profiles and secondary:
        known = {d["job_id"] for d in own + targets}
        candidates = read(exclude_families=families, duty_families=secondary, limit=TITLE_SLICE)
        before = len(targets)
        for doc in candidates:
            if doc["job_id"] in known:
                continue
            req = doc.get("requirements") or {}
            groups = {"direct": [], "related": []}
            for entry in profiles:
                tier = recall.match(req, entry.get("profile") or {})
                if tier:
                    groups[tier].append(entry)
            if groups["direct"] or groups["related"]:
                tier = "direct" if groups["direct"] else "related"
                targets.append(dict(doc, _duty_match=(tier, groups[tier])))
        logger.info("duty retrieval scanned=%d added=%d at_limit=%s",
                    len(candidates), len(targets) - before, len(candidates) >= TITLE_SLICE)
    return own, targets


def _supported_match(row: Dict[str, Any], *, require_alignment: bool = False) -> bool:
    """A full-description match. Require positive alignment to override a conflicting family."""
    fit = row.get("fit") or {}
    alignment = fit.get("role_alignment") or {}
    return (row.get("score_basis") != "title_only" and fit.get("eligibility") == "eligible"
            and (row.get("match_score") or 0) >= 50 and not alignment.get("cross_domain")
            and alignment.get("tier") != "unrelated"
            and (not require_alignment or alignment.get("tier") in {
                "exact_specialty", "same_family", "adjacent_specialty", "adjacent_family"}))


#: How many rows at the user's own level may take a place from rows at levels
#: they have filtered away, when the cap would otherwise cut them.
OWN_LEVEL_KEEP = int(os.getenv("FEED_INVENTORY_OWN_LEVEL_KEEP", "600") or 600)


def _cap_keeping_own_level(rows: List[Dict[str, Any]], user_email: str, *,
                           allow_overflow: bool = False) -> List[Dict[str, Any]]:
    """`rows[:GLOBAL_KEEP]`, except that a row at the USER'S OWN LEVEL is not
    cut while a lower-ranked row at a level they filter away is kept.

    The cap takes the top `GLOBAL_KEEP` by score across every level, and the
    board then shows the user their own levels. So a role at their level lost
    its place to roles they never see: measured for every real user
    (2026-10-07), 40 to 900 rows in a user's own view sat past the cap, 19 of
    them roles independently found on employers' own boards.

    For You can carry additional full matches in the user's view. Its
    final, enriched response is limited by bytes before it is stored.
    """
    head, overflow = rows[:GLOBAL_KEEP], rows[GLOBAL_KEEP:]
    if not overflow or not user_email or OWN_LEVEL_KEEP <= 0:
        return head
    try:
        from services import experience_view
        view = set((experience_view.for_user(user_email) or {}).get("levels") or [])
        if not view and not allow_overflow:
            return head
        band_view = experience_view._VIEW_OF_BAND

        def view_of(row: Dict[str, Any]) -> Optional[str]:
            return band_view.get(str(row.get("seniority") or ""))

        # Reserve space for supported matches before filling any level's
        # remaining seats. Preserve score order when the board overflows.
        visible = (view or set(band_view.values())) | {None}
        priority = [r for r in rows if view_of(r) in visible and _supported_match(r)
                    and r.get("sponsorship") != "refused"]
        if allow_overflow and len(priority) > GLOBAL_KEEP:
            return priority
        if priority:
            protected = {id(r) for r in priority[:GLOBAL_KEEP]}
            rest = [r for r in rows if id(r) not in protected]
            head = priority[:GLOBAL_KEEP] + rest[:GLOBAL_KEEP - len(protected)]
            overflow = rest[GLOBAL_KEEP - len(protected):]

        # A row that states no level is in EVERY view, so past the cap it is
        # as lost to the user as one at their own level - 14 of the 41 roles
        # found on employers' boards and held but not shown (2026-10-07) were
        # exactly these. Own-level rows still go first.
        mine = ([r for r in overflow if view_of(r) in view]
                + [r for r in overflow if view_of(r) is None])[:OWN_LEVEL_KEEP]
        if not mine:
            return head
        # Lowest-ranked first: `head` is already in rank order.
        displaced = [i for i in range(len(head) - 1, -1, -1)
                     if view_of(head[i]) is not None and view_of(head[i]) not in view]
        displaced = set(displaced[:len(mine)])
        mine = mine[:len(displaced)]
        return [r for i, r in enumerate(head) if i not in displaced] + mine
    except Exception as exc:
        logger.warning("inventory_feed: own-level cap skipped (%s)", type(exc).__name__)
        return head


def _tie_break(row: Dict[str, Any]) -> float:
    """Order among rows with the SAME score: role alignment, then experience.

    A posting whose description names too few skills is capped at one score
    (`insufficient_job_requirements`), so hundreds of rows tie exactly - 320 at
    40 on one real board (2026-10-07) - and the tie fell to recency alone.
    OpenAI's "Software Engineer" for a software engineer sat among unrelated
    titles posted the same day. The cap is untouched and no row with a
    different score moves; this only decides which equal comes first.
    """
    parts = ((row.get("fit") or {}).get("components") or {})
    try:
        return float(parts.get("role_alignment") or 0) * 100 \
            + float(parts.get("experience") or 0)
    except (TypeError, ValueError):
        return 0.0


def _contradicts_its_family(doc: Dict[str, Any]) -> bool:
    """An engineering `role_family` on a posting the occupation classifier is
    confident is NOT technical. Retrieval keys on the legacy family, which a
    title like "Refrigeration Systems Engineer" earns from its words alone;
    `tech.tech_scope == "non_tech"` is the better-informed answer (title AND
    body), so the two disagreeing means the family is wrong. A posting whose
    family is non-technical is never touched - a nurse's feed is a nurse's."""
    from services import job_inventory_service as inv
    tech = doc.get("tech") if isinstance(doc.get("tech"), dict) else {}
    return doc.get("role_family") in inv.ENGINEERING_FAMILIES \
        and tech.get("tech_scope") == "non_tech"


def _row_from_posting(doc: Dict[str, Any], *, tz_offset: int) -> Optional[Dict[str, Any]]:
    """One `job_postings` document in the shape the tab payload already uses.

    Field-for-field compatible with `career_pages_service._row` and the Workday
    tab's row builder, so the frontend renders it unchanged.
    """
    from services.workday_jobs_service import _days_ago

    # A posting whose VENDOR publishes no date is still a real opening.
    #
    # This used to `return None` for it, and combined with the retrieval gate
    # that meant 9,456 active postings - 7,725 of them iCIMS, including all 275
    # of PepsiCo's - were crawled, stored, and unreachable by any user. iCIMS
    # search results are HTML with the date only on the detail page, so this
    # was not a handful of odd rows, it was most of a source.
    #
    # ADR-001 says never CLAIM a date we do not have. It does not say hide the
    # job. So the row is kept, dated by `first_seen_at` - when the crawler
    # actually observed it live, a real lower bound rather than an assumption -
    # and labelled `date_confidence: "unknown"` with a posted_text that says so,
    # rather than being given a posting date it never published. `days_ago`
    # stays None, which every consumer already treats as "sorts last".
    posted_at = doc.get("posted_at")
    dated = isinstance(posted_at, datetime)
    if not dated:
        posted_at = doc.get("first_seen_at")
        if not isinstance(posted_at, datetime):
            return None
    aware = posted_at if posted_at.tzinfo else posted_at.replace(tzinfo=timezone.utc)
    iso = aware.isoformat()
    days = _days_ago(iso, tz_offset)
    if days is None:
        return None
    seen_days = days
    if not dated:
        days = None

    # `<vendor>-<tenant>-<site>:<requisition>` -> `(tenant, requisition)`.
    # Internal, stripped from the payload beside `_requirements`.
    req_key = ""
    tenant_raw = str(doc.get("tenant") or "").strip().lower()
    source_job_id = str(doc.get("source_job_id") or "")
    if tenant_raw and ":" in source_job_id:
        requisition = source_job_id.rsplit(":", 1)[-1].strip()
        if requisition:
            req_key = f"req|{tenant_raw}|{requisition}"
    if doc.get("level_evidence"):
        from services import posting_level_evidence
        evidence = posting_level_evidence.current(doc)
        if evidence and evidence.get("requisition"):
            req_key = f"req|{tenant_raw}|{evidence['requisition']}"

    locations = doc.get("locations") or []
    first = locations[0] if isinstance(locations, list) and locations else {}
    location = str(first.get("raw") or "") if isinstance(first, dict) else str(first)
    country = str(first.get("country") or "") if isinstance(first, dict) else ""
    # The RESOLVED ISO code wins over the provider's raw spelling, which is
    # empty for most providers. Reading only the spelling let "IND-Work from
    # Home-Remote" (stored `country_code: IN`) into US-only feeds as a remote
    # row of unknown country (live, 2026-10-03).
    country_iso = str(first.get("country_code") or "").strip().upper() if isinstance(first, dict) else ""
    # Old inventory inferred US from an ambiguous state abbreviation.
    if not country:
        from services import us_geo
        country_iso = us_geo.city_country(location) or country_iso
    work_mode = doc.get("work_mode") or ""
    ats = doc.get("ats") or ""
    url = str(doc.get("canonical_url") or "")
    tenant = doc.get("tenant") or ""

    from services.career_pages_catalog import is_marketplace_board

    seniority = doc.get("seniority")
    if seniority in (None, "", "unknown"):
        seniority = _requirements_level(doc.get("requirements"), doc.get("title_raw"),
                                        doc.get("employer_name")) or seniority
    requirements = doc.get("requirements") or None
    if seniority == "entry" and not doc.get("level_evidence") and re.search(
            r"\bi\s*&\s*c\b", doc.get("title_raw") or "", re.I):
        from services import fit_score
        # Correct a legacy entry marker only if a separate title grade
        # contradicts it. Preserve independent body and provider evidence.
        stated = fit_score.title_level(doc["title_raw"])
        if stated and stated != "entry":
            seniority = stated
            if requirements:
                requirements = dict(requirements, job_level=stated)
    if seniority == "mid" and "mgr" in str(doc.get("title_raw") or "").lower() and not doc.get("level_evidence"):
        from services import fit_score
        seniority = fit_score.abbreviated_manager_level(doc.get("title_raw"), seniority)
        if requirements and seniority == "senior":
            requirements = dict(requirements, job_level=seniority)
    # A bank can publish the same requisition under different legal names.
    # Correct corporate ranks before deduplication so any copy scores alike.
    if seniority in ("executive", "director") and not doc.get("level_evidence"):
        from services import employer_display, fit_score
        employer = doc.get("employer_name")
        company = employer_display.correct_name(employer) or employer
        if fit_score.bank_title_level(doc.get("title_raw"), company):
            seniority = fit_score.level_with_employer(
                seniority, doc.get("title_raw"), company, (requirements or {}).get("required_years"))
            if requirements:
                requirements = dict(requirements, job_level=seniority)
    row = {
        # The canonical inventory id, so a tab row can be tailored against and
        # pinned by the same reference the guest path and applications use.
        "job_id": doc.get("job_id"),
        "title": str(doc.get("title_raw") or "")[:200],
        "company": str(doc.get("employer_name") or ""),
        # The same value under the key `employer_display` reads, plus the
        # canonical id it resolves against. Both are needed for a card to be
        # shown under the EMPLOYER's name instead of the legal entity the
        # board printed — see `apply_display_names` below.
        "employer_name": str(doc.get("employer_name") or ""),
        "canonical_employer_id": str(doc.get("canonical_employer_id") or ""),
        "tenant": tenant,
        "_req_key": req_key,
        "ats": ats,
        "industry": doc.get("industry") or "other",
        "location": location or "Not specified",
        "country_hint": country_iso.lower() or country.lower(),
        "country_code": country_iso or ("US" if country.lower() in ("us", "usa", "united states") else None),
        "date_posted": iso if dated else "",
        "days_ago": days,
        # What the row can honestly say about its age. A dated row gets the
        # usual "2 days ago"; an undated one says when we first SAW it, which
        # is a different and weaker claim, and is labelled as such.
        "posted_text": (_posted_text(days) if dated
                        else f"First seen {_posted_text(seen_days).lower()}"),
        "date_confidence": ("exact" if dated else "unknown"),
        "first_seen_days_ago": seen_days,
        "apply_link": url,
        "url": url,
        "description": "",          # body lives in S3; scoring uses requirements
        # Was hard-coded "" - nothing upstream stored a salary, so the card had
        # nothing to show and the filter had nothing to compare. `salary` is the
        # display string; `salary_min_annual` is what a numeric filter reads,
        # and it is None (not 0) when undisclosed, so "unknown" and "unpaid"
        # stay distinguishable.
        "salary": str((doc.get("compensation") or {}).get("display") or ""),
        "salary_min_annual": (doc.get("compensation") or {}).get("annual_min"),
        "salary_max_annual": (doc.get("compensation") or {}).get("annual_max"),
        "salary_currency": (doc.get("compensation") or {}).get("currency") or "",
        "salary_confidence": (doc.get("compensation") or {}).get("confidence") or "",
        "employment_type": doc.get("employment_type") or "",
        "is_remote": work_mode == "remote",
        "h1b_sponsor": False,
        "contract_friendly": False,
        "source": _ATS_LABEL.get(ats, "Workday" if doc.get("source") == SOURCE_WORKDAY else "Career Page"),
        "seniority": seniority or "",
        # A likely band from duty wording, only where nothing stated a level
        # (`jd_profile.read_level_hint`). Display only: filters read `seniority`.
        "level_estimate": level_estimate_of(seniority, doc.get("requirements")),
        # Canonical identity, so the client never has to invent one from
        # display strings (which is what produced duplicate cards).
        "dedupe_group_id": doc.get("dedupe_group_id") or doc.get("job_id") or "",
        "variant_group_id": doc.get("variant_group_id") or "",
        "tech": doc.get("tech") or None,
        "_requirements": requirements,
    }
    # A reversible display group only. Never replace the requisition or link.
    profile = requirements or {}
    digest = str(profile.get("content_hash") or "")
    if int(profile.get("text_length") or 0) >= 1000 and re.fullmatch(r"[a-f0-9]{40}", digest):
        row["description_fingerprint"] = digest
    # When the crawler first saw it: what "New since your last visit" compares
    # against `board_snapshot.load()["seen_through"]`.
    first_seen = doc.get("first_seen_at")
    if isinstance(first_seen, datetime):
        row["first_seen_at"] = (first_seen if first_seen.tzinfo
                                else first_seen.replace(tzinfo=timezone.utc)).isoformat()
    if not has_read_description(doc):
        # Scored from the title alone until the description is fetched; the
        # card says so instead of presenting a provisional number as final.
        row["score_basis"] = "title_only"
    if is_marketplace_board(row) or str(doc.get("board_kind") or "").lower() == "marketplace":
        row["board_kind"] = "marketplace"
    return row


def _requirements_level(requirements: Any, title: Any, company: Any) -> Optional[str]:
    """Resolve the same stated band used when inventory is parsed."""
    from services import fit_score
    req = requirements if isinstance(requirements, dict) else {}
    years = req.get("required_years")
    level = req.get("job_level")
    if level in (None, "", "unknown"):
        level = fit_score.level_from_signals(title, required_years=years)
    return fit_score.level_with_employer(level, title, company, years)


def description_levels(text: str, title: str, company: str) -> Dict[str, Any]:
    """Only the level fields travel with an on-demand description."""
    from services import fit_score
    req = fit_score.extract_requirements(text, title)
    level = _requirements_level(req, title, company)
    return {"seniority": level or "unknown", "level_estimate": level_estimate_of(level, req)}


def level_estimate_of(seniority: Any, requirements: Any) -> Optional[Dict[str, str]]:
    """The card's `level_estimate`, or None when a level is stated or no hint
    was read. Shown as "Likely Senior" with the sentence it came from."""
    if str(seniority or "").strip().lower() not in ("", "unknown"):
        return None
    jd = (requirements or {}).get("jd") if isinstance(requirements, dict) else None
    hint = (jd or {}).get("level_hint") if isinstance(jd, dict) else None
    if not isinstance(hint, dict) or hint.get("level") not in ("senior", "entry", "mid", "staff", "intern"):
        return None
    return {"level": str(hint["level"]), "basis": str(hint.get("basis") or "")[:200],
            "version": "level-hint-1.0.0"}


def has_read_description(doc: Dict[str, Any]) -> bool:
    """Has this posting's real description been read into `requirements`?

    No: a listing teaser (`body_state: teaser`), no stored body at all, or no
    requirement profile yet. Each means the score leans on the title."""
    if not doc.get("requirements"):
        return False
    if doc.get("body_state") == "teaser":
        return False
    return bool(doc.get("description_ref")) or int(doc.get("description_chars") or 0) > 200


def _posted_text(days: Optional[int]) -> str:
    if days is None:
        return ""
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    return f"{days} days ago"


# ---------------------------------------------------------------------------
# Retrieval + scoring
# ---------------------------------------------------------------------------

def _role_families(titles: Iterable[str], skills: Iterable[str],
                   resume_families: Optional[Iterable[str]] = None) -> List[str]:
    """Families to retrieve for.

    Errs wide, exactly as the guest path does: retrieval that is too tight
    returns nothing and reads as an empty market, while the scorer is good at
    pushing a poor fit down. With no titles and no resume families at all we
    return [] and retrieve unfiltered, which is the correct reading of "show me
    everything".

    The RESUME's own families are unioned in because titles alone were far too
    tight. Measured on the live inventory: a "cloud engineer / devops engineer /
    site reliability engineer" search classifies to the single family `devops`,
    which is 565 of 53,730 active postings — 366 Workday candidates and 199
    career-page candidates, of which ~150 survived the geo filter. That is the
    whole reason the feed looked thin and mediocre. The same user's resume also
    classifies as `software_engineering`; unioning it takes retrieval to 2,528
    and 1,952 respectively, a ~7x wider pool for the scorer to rank. Widening
    RETRIEVAL cannot lower precision here — ordering is decided by `fit_score`,
    and an off-family posting scores below the ones already being shown.
    """
    from services import fit_score

    titles = [str(t or "").strip() for t in (titles or []) if str(t or "").strip()]
    out: List[str] = []
    for value in titles:
        fam = fit_score.classify_role(value)
        if fam and fam not in out:
            out.append(fam)
    # With NO titles the caller wants everything, and injecting the resume's
    # families there would narrow the feed instead of widening it. Titles that
    # are present but name no family are a different case: they are what a
    # resume seeds when every role held was "Graduate Research Assistant" or
    # "Intern", and reading them as "show me everything" handed a power-systems
    # graduate the newest 4,000 postings of every occupation - billing,
    # sleep-lab and software roles above every electrical one we held. Those
    # titles say nothing; the resume does.
    if out or titles:
        for fam in (resume_families or []):
            if fam and fam not in out:
                out.append(str(fam))
    return out


def _hr_systems_role(title: str) -> bool:
    from services import fit_score
    return (fit_score.classify_role(title) == "hr" and
            "hr systems" in fit_score.legacy_specialties([title]))


def _hr_systems_only(titles, resume_families) -> bool:
    return bool(titles and resume_families == {"hr"} and all(_hr_systems_role(t) for t in titles))


def _resume_families(profile: Optional[Dict[str, Any]]) -> Set[str]:
    """Union of role families across every resume in the scoring set."""
    families: Set[str] = set()
    for entry in (profile or {}).get("_profiles") or []:
        families |= ((entry.get("profile") or {}).get("families") or set())
    return families


def _build_profile(user_email: str, resume_skills: List[str],
                   resume_years: Optional[int]) -> Optional[Dict[str, Any]]:
    """The scorer's resume profile, or None when there is nothing to score on.

    Split out of `_score_rows` so RETRIEVAL can consult the resume's role
    families before the query runs (see `_role_families`) without loading and
    re-analysing the resume a second time.
    """
    from services import fit_score

    # EVERY parsed resume, not just users.active_resume_id. A user who keeps a
    # Backend and a Cloud resume was scored on whichever was pinned, so the
    # other file's skill coverage was invisible to the feed; `score_one_best`
    # takes the best verdict across the set. Profiles are memoized on the
    # resume-set fingerprint, so this costs one Mongo read per resume CHANGE,
    # not per request.
    profiles: List[Dict[str, Any]] = []
    if user_email:
        try:
            profiles = fit_score.load_profiles_for_user(user_email)
        except Exception as exc:
            logger.warning("inventory_feed: could not load resumes for scoring: %s",
                           type(exc).__name__)
            profiles = []

    if profiles:
        return {"_profiles": profiles}
    if resume_skills:
        return {"_profiles": [{
            "resume_id": "", "filename": "",
            "profile": fit_score._profile_from_skills(
                resume_skills, None, resume_years),
        }]}
    return None


def _score_rows(rows: List[Dict[str, Any]], user_email: str,
                resume_skills: List[str], resume_years: Optional[int],
                profile: Optional[Dict[str, Any]] = None) -> None:
    """Score in place with the shared engine.

    Writes `match_score` / `matched_skills` / `missing_skills` - the three
    fields the tab UI and `_rank` already consume - plus the versioned `fit`
    block the guest cards carry, so both surfaces explain a score the same way.

    `profile` may be passed by a caller that already built it (`build_feed`
    does, for retrieval); omitted, it is built here exactly as before.
    """
    from services import fit_score

    if profile is None:
        profile = _build_profile(user_email, resume_skills, resume_years)
    if profile is None:
        # No resume and no skills: there is nothing to score against, so leave
        # every row unscored rather than invent a number. `_rank` then falls
        # back to recency, which is the honest ordering.
        for row in rows:
            row["match_score"] = 0
            row["matched_skills"] = []
            row.setdefault("missing_skills", [])
        return

    profiles = profile.get("_profiles") or []
    namespace = fit_score.board_score_namespace(user_email, profiles)
    for row in rows:
        matched = row.pop("_duty_profiles", None)
        verdict = fit_score.score_one_best(
            matched or profiles, jd_text="", title=row.get("title") or "",
            _board_namespace=None if matched else namespace,
            location=row.get("location") or "",
            job={"requirements": row.get("_requirements"), "_inventory": True},
        )
        if verdict is None:
            row["match_score"] = 0
            row["matched_skills"] = []
            row.setdefault("missing_skills", [])
            continue
        if verdict.get("matched_resume"):
            row["matched_resume"] = verdict["matched_resume"]
        row["match_score"] = verdict["match_score"]
        row["matched_skills"] = verdict.get("matched_skills") or []
        # The card reports a count. Exclude optional qualifications.
        row["missing_skills"] = (verdict.get("evidence") or {}).get(
            "missing_required", verdict.get("missing_top") or [])
        row["fit"] = {
            "score_version": verdict.get("score_version"),
            "band": verdict.get("band"),
            "confidence": verdict.get("confidence"),
            "components": verdict.get("component_scores") or {},
            "explanation": str(verdict.get("explanation") or "")[:400],
            "missing_requirements": (verdict.get("missing_requirements") or [])[:4],
            # fit-v2.1. Without these the card cannot tell a candidate WHY a
            # role is or is not reachable: `eligibility` is a different
            # question from `score` and no number expresses it, `evidence_
            # breadth` says how much of the frame had evidence, and
            # `role_alignment.detail` is written to be read aloud.
            "eligibility": verdict.get("eligibility"),
            "ineligible_reasons": (verdict.get("ineligible_reasons") or [])[:4],
            "evidence_breadth": verdict.get("evidence_breadth"),
            "role_alignment": verdict.get("role_alignment") or {},
            # The FULL constraint list, with `status` and `hard_requirement`
            # intact, because the two useful readings need different subsets:
            # a requirement to CHECK is `hard_requirement` + `status:
            # unknown`, an ineligibility reason is `status: missing`, and a
            # `met` one is worth showing as reassurance. Pre-filtering here
            # would decide that for every surface at once.
            "hard_constraints": [
                {"type": c.get("type"), "status": c.get("status"),
                 "hard_requirement": bool(c.get("hard_requirement")),
                 "detail": str(c.get("detail") or "")[:200]}
                for c in (verdict.get("hard_constraints") or [])
            ][:6],
        }


# Parenthetical / trailing fragments that are POSTING NOISE rather than part of
# the role. Only these are stripped for the dedupe key - see `_title_key`.
def score_live_rows(rows: List[Dict[str, Any]], user_email: str) -> List[Dict[str, Any]]:
    """Score live-crawled board rows EXACTLY as inventory rows are scored.

    The For-you board is one list, so every card on it has to be scored with
    the same engine AND the same inputs. The live crawls scored with a bare
    skill list (`fit_score._profile_from_skills`) and no requirement profile,
    while inventory rows get the user's parsed resumes and each posting's
    stored requirements - so a Big Tech card read a median of 40 next to
    inventory cards at 52-62 for the same person. Here a live row gets the
    requirement profile its own description yields (the same deterministic
    `extract_requirements` ingest stores) and goes through `_score_rows`.
    Rows are re-ordered best match first; nothing is dropped.
    """
    if not rows:
        return rows
    from services import fit_score
    from services.workday_jobs_service import _load_resume_profile

    skills, years = _load_resume_profile(user_email)
    profile = _build_profile(user_email, skills, years)
    for row in rows:
        desc = row.get("description")
        if desc and not row.get("_requirements"):
            try:
                row["_requirements"] = fit_score.extract_requirements(desc, row.get("title") or "")
            except Exception:  # pragma: no cover - a bad body scores from the title alone
                pass
        req = row.get("_requirements")
        level = _requirements_level(req, row.get("title"), row.get("company"))
        # Preserve a provider's explicit band. As with title markers, stated
        # years can raise an entry/mid/senior band but never lower it.
        prior = row.get("seniority")
        if prior in fit_score.LEVELS and (prior not in fit_score._YEARS_CAN_RAISE
                or fit_score._LEVEL_ORDER.get(level, -1) <= fit_score._LEVEL_ORDER[prior]):
            level = prior
        if level:
            row["seniority"] = level
            if isinstance(req, dict) and req.get("job_level") != level:
                row["_requirements"] = {**req, "job_level": level}
        if row.get("seniority") not in (None, "", "unknown"):
            row.pop("level_estimate", None)
    _score_rows(rows, user_email, skills, years, profile=profile)
    for row in rows:
        if not row.get("level_estimate"):
            est = level_estimate_of(row.get("seniority"), row.get("_requirements"))
            if est:
                row["level_estimate"] = est
        row.pop("_requirements", None)
        fit = row.get("fit")
        if isinstance(fit, dict):
            # The legacy top-level copies must agree with the score they sit beside.
            row["fit_band"] = fit.get("band")
            row["fit_confidence"] = fit.get("confidence")
            row["score_version"] = fit.get("score_version")
        else:
            for k in ("fit_band", "fit_confidence", "score_version"):
                row.pop(k, None)
    from services import company_type
    company_type.annotate(rows)
    rows.sort(key=lambda j: (-(j.get("match_score") or 0),
                             j.get("days_ago") if j.get("days_ago") is not None else 99))
    return rows


_TITLE_NOISE = re.compile(
    r"\b(remote|hybrid|on[- ]?site|onsite|work from home|wfh|full[- ]?time|part[- ]?time|"
    r"contract|temporary|temp|intern(ship)?|permanent|perm|"
    r"m/w/d|f/m/d|w/m/d|d/f/m|h/f|all genders|any gender)\b",
    re.IGNORECASE,
)
# "Req ID: 4471", "(Job ID 88213)", "#R-102934" - unique per requisition, so
# leaving them in guarantees two copies of one opening never collapse.
_TITLE_REQ_ID = re.compile(r"\b(job|req|requisition)?\s*id[:#\s]*[\w-]+\b", re.IGNORECASE)
_TITLE_TRAILING_CODE = re.compile(r"[#(\[]\s*[a-z]{0,3}[-_]?\d{3,}\s*[)\]]?", re.IGNORECASE)


def _title_key(title: Any) -> str:
    """Title reduced to the part that identifies the ROLE, for dedupe only.

    Deliberately NOT `job_inventory_service.normalize_title`. That one strips
    every parenthetical, which is correct for its job (grouping and retrieval)
    but destructive here: it maps "Software Engineer (Backend)" and "Software
    Engineer (Frontend)" both to "software engineer", so collapsing on it would
    silently HIDE a real second opening. Losing a job from the feed is a worse
    failure than showing one twice.

    So strip only what is provably noise - work mode, employment type, gender
    tags, and per-requisition ids - and keep every other qualifier, which means
    two genuinely different roles stay two rows.
    """
    t = str(title or "").lower()
    t = _TITLE_REQ_ID.sub(" ", t)
    t = _TITLE_TRAILING_CODE.sub(" ", t)
    t = _TITLE_NOISE.sub(" ", t)
    # Brackets that are now empty (or only punctuation) contributed nothing.
    t = re.sub(r"[(\[{]\s*[-,/|]*\s*[)\]}]", " ", t)
    t = re.sub(r"[^a-z0-9+#/ .-]+", " ", t)
    t = re.sub(r"[\s.\-/]+", " ", t)
    return t.strip()


def _collapse_locations(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One card per (employer, title), with the other cities rolled up.

    `_dedupe` above keys on (employer, title, LOCATION), which is right for
    "the same opening listed twice" and leaves the other half of the problem
    untouched: an employer that opens one requisition PER STORE. Measured on
    the live inventory (2026-09-02) that is 33% of 229,965 active rows — CVS
    "Pharmacy Technician" is 1,148 separate, genuinely distinct requisitions,
    Dick's "Teammate - Sales" 602, Dollar Tree "Assistant Manager I" 592. None
    of them are data errors, and all of them read as spam in a feed.

    So they are collapsed for DISPLAY, not deleted: the best-scoring copy
    represents the group and carries `location_count` plus `other_locations`,
    which is the "Olathe, KS +1 more" affordance. The user can still reach
    every city, and one employer can no longer own the whole page.

    Deliberately runs AFTER `_score_rows`: the representative has to be the
    best-scoring copy, which is not knowable before scoring.
    """
    from services import job_inventory_service as inv

    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for row in rows:
        # The browser filters *after* rollup. An onsite lead cannot stand in
        # for a remote opening or a role in another country. When a non-US
        # board has no country code, avoid guessing from a company name.
        employer = row.get("canonical_employer_id") or inv.employer_id_of(row.get("company"))
        country = row.get("country_code") or row.get("country_hint")
        if not country and row.get("geo_us") is False:
            country = row.get("location")
        key = (employer, _title_key(row.get("title")), row.get("geo_us"),
               str(country or "").casefold(), bool(row.get("is_remote")))
        groups.setdefault(key, []).append(row)

    out: List[Dict[str, Any]] = []
    for members in groups.values():
        if len(members) == 1:
            out.append(members[0])
            continue
        # Highest score wins; ties go to the freshest, so the age we print
        # stays the age of the copy we are showing.
        members.sort(key=lambda r: (
            -(r.get("match_score") or 0),
            r.get("days_ago") if r.get("days_ago") is not None else 99))
        lead = members[0]
        others: List[str] = []
        seen = {str(lead.get("location") or "").strip().lower()}
        for row in members[1:]:
            loc = str(row.get("location") or "").strip()
            if not loc or loc.lower() in seen:
                continue
            seen.add(loc.lower())
            others.append(loc)
        lead["location_count"] = len(seen)
        if others:
            lead["other_locations"] = others[:LOCATION_ROLLUP_CAP]
        out.append(lead)
    return out


def dedupe_key_of(row: Dict[str, Any]) -> str:
    """The row's PROVEN identity (`posting_identity`, identity-1.0.0).

    Order: same tenant + requisition id, the stored `dedupe_group_id`, the
    normalized original apply URL, the row's own `job_id`.

    Rows without a stored group used to fall back to a display-string key -
    `(employer_id_of(company), title_key, location_key)` - i.e. company +
    title + city. That merged distinct requisitions sharing a title and city
    (the 2026-10-21 capture has several, e.g. Intuit "Software Engineer 2" and
    two Microsoft "Software Engineer" cards) and hid all but one. Look-alikes
    are now kept and marked `possible_duplicate_of` by `_dedupe`, which is the
    reviewable form the spec asks for; showing a job twice is a blemish,
    hiding one is a lost application.
    """
    # SAME TENANT + SAME REQUISITION ID is the same job, whatever name
    # the board printed on it. JPMorgan's Oracle instance serves one
    # requisition (`210786394`) from three CX sites, and each copy is
    # stamped a different employer - "JPMorgan Chase", "NUTMEG CONTAINER
    # CORPORATION", "CHASE FAMILY LIMITED PARTNERSHIP NO. 5" - so all
    # three carry different `dedupe_group_id`s and nothing collapsed
    # them. Sorted by Best match they were the top THREE cards, one job
    # shown three times. Platform-wide this is 11,837 redundant copies
    # across 9,436 (tenant, requisition) groups, 4,216 of them wearing
    # more than one employer name.
    from services import posting_identity

    req = str(row.get("_req_key") or "")
    if req:
        return req
    stored = str(row.get("dedupe_group_id") or "")
    if stored:
        return stored
    url = posting_identity.apply_url_key(
        row.get("canonical_url") or row.get("url") or row.get("apply_link"))
    if url:
        return "url|" + url
    jid = str(row.get("job_id") or "")
    if jid:
        return "job|" + jid
    return f"row|{id(row)}"


def _look_alike_role(row: Dict[str, Any]) -> str:
    from services import job_inventory_service as inv

    employer = (str(row.get("canonical_employer_id") or "")
                or inv.employer_id_of(row.get("company")))
    title = _title_key(row.get("title"))
    return employer + "|" + title if employer and title else ""


def look_alike_key_of(row: Dict[str, Any]) -> str:
    """Company + title + city, normalized for display. A REVIEW HINT only -
    never an identity (see `dedupe_key_of`)."""
    from services import job_inventory_service as inv

    role = _look_alike_role(row)
    if not role:
        return ""
    location = str(row.get("location") or "").strip()
    return role + "|" + (inv.normalize_location(location)["key"] if location else "")


def _dedupe(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Collapse the same opening, PRESERVING the provenance of what collapsed.

    Two changes from the previous client-only rule.

    **Identity comes from the inventory, not from display strings.** The old
    key was `(employer_id_of(company), title_key(title), location_key)`
    recomputed on the card. That is a guess made from three fields that were
    themselves normalized for display, and it merged rows it should not (two
    genuinely different reqs at one employer with the same shortened title)
    while missing rows it should have merged (the same requisition reached via
    two sources, whose URLs match but whose company strings do not).
    `dedupe_group_id` is computed ONCE at ingest from the strongest identity
    available - normalized requisition URL, then (employer, ATS, req id), then
    content hash - and every reader now agrees with it.

    **The losers are kept.** Dropping them destroyed information a seeker
    needs: which board this reached us through, and whether the role is open
    in more than one city. Each surviving card carries `source_variants`, so
    "also on Greenhouse" and "also in Austin, TX" are answerable.

    The freshest copy still wins the card, so the displayed age stays honest;
    a DIRECT employer source outranks a marketplace board at equal age,
    because that is the ordering rule the rest of the feed already uses.
    """
    best: Dict[str, Dict[str, Any]] = {}
    variants: Dict[str, List[Dict[str, Any]]] = {}
    order: List[str] = []

    def _variant_of(row: Dict[str, Any]) -> Dict[str, Any]:
        return {"job_id": row.get("job_id"), "source": row.get("source"),
                "employer_name": row.get("employer_name_original") or row.get("employer_name") or row.get("company"),
                "ats": row.get("ats"), "location": row.get("location"),
                "url": row.get("url") or row.get("apply_link"),
                "days_ago": row.get("days_ago")}

    def _better(new: Dict[str, Any], prev: Dict[str, Any]) -> bool:
        if bool(new.get("_duty_profiles")) != bool(prev.get("_duty_profiles")):
            return not new.get("_duty_profiles")
        new_direct = new.get("board_kind") != "marketplace"
        prev_direct = prev.get("board_kind") != "marketplace"
        if new_direct != prev_direct:
            return new_direct
        def quality(row):
            req = row.get("_requirements") or {}
            return (row.get("score_basis") != "title_only",
                    req.get("extractor_version") or 0,
                    -row["days_ago"] if row.get("days_ago") is not None else float("-inf"))
        # Mongo order can vary between snapshots. Keep one whole row and
        # use the stable posting id to break ties between portal variants.
        if quality(new) != quality(prev):
            return quality(new) > quality(prev)
        # Legacy display-only rows have no scoring evidence to synchronize.
        # Preserve their first printed employer for display-name correction.
        if not new.get("_requirements") and not prev.get("_requirements"):
            return False
        return str(new.get("job_id") or "") < str(prev.get("job_id") or "")

    # Lazy, matching the rest of this module: the inventory service pulls in
    # pymongo and the feed is imported on paths that never touch Mongo.
    from services import job_inventory_service as inv

    _key_of = lambda row, index: dedupe_key_of(row)  # noqa: E731

    for index, row in enumerate(rows):
        key = _key_of(row, index)
        prev = best.get(key)
        if prev is None:
            best[key] = row
            variants[key] = []
            order.append(key)
            continue
        if _better(row, prev):
            variants[key].append(_variant_of(prev))
            best[key] = row
        else:
            variants[key].append(_variant_of(row))

    out: List[Dict[str, Any]] = []
    for key in order:
        row = best[key]
        vs = variants.get(key) or []
        if vs:
            row["source_variants"] = vs[:8]
            row["duplicate_count"] = len(vs)
        out.append(row)
    _flag_look_alikes(out)
    return out


def _flag_look_alikes(rows: List[Dict[str, Any]]) -> None:
    """Stamp `possible_duplicate_of` (the earlier card's job_id) on a card that
    shares company + title + city with an earlier card of a DIFFERENT
    identity. Nothing is removed or reordered."""
    from services import job_inventory_service as inv

    # Only roles seen twice can be look-alikes. Location normalization may
    # consult the foreign city gazetteer, so reuse it for equal display strings
    # within this batch. Keep exact requisition identities and row order intact.
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        role = _look_alike_role(row)
        if role:
            groups.setdefault(role, []).append(row)

    locations = {"": ""}
    for group in groups.values():
        if len(group) < 2:
            continue
        first: Dict[str, Dict[str, Any]] = {}
        for row in group:
            location = str(row.get("location") or "").strip()
            if location not in locations:
                locations[location] = inv.normalize_location(location)["key"]
            key = locations[location]
            prev = first.get(key)
            if prev is None:
                first[key] = row
            elif prev.get("job_id") and prev.get("job_id") != row.get("job_id"):
                row["possible_duplicate_of"] = prev.get("job_id")


def _window_counts(jobs: List[Dict[str, Any]]) -> Dict[str, int]:
    counts = {"today": 0, "d1": 0, "d3": 0, "d7": 0, "d30": 0}
    for job in jobs:
        days = job.get("days_ago")
        if days is None:
            continue
        if days == 0:
            counts["today"] += 1
        for key, limit in (("d1", 1), ("d3", 3), ("d7", 7), ("d30", 30)):
            if days <= limit:
                counts[key] += 1
    return counts


class PreviewInputs:
    """Lazy reads shared by the two tabs of one personalized preview only."""

    def __init__(self, email: str):
        self.email = email

    @cached_property
    def resume(self):
        from services.workday_jobs_service import _load_resume_profile
        return _load_resume_profile(self.email)

    @cached_property
    def profile(self):
        return _build_profile(self.email, *self.resume)

    @cached_property
    def experience(self):
        from services import experience_view
        return experience_view.for_user(self.email)

    @cached_property
    def policy(self):
        from services import employer_policy
        return employer_policy.get_prefs(self.email)

    @cached_property
    def classifier(self):
        from services import company_type
        return company_type.Classifier()

    @cached_property
    def needs_sponsorship(self):
        return requires_sponsorship(self.email)


def build_feed(source: str, payload: Dict[str, Any], *,
               preview_until: Optional[float] = None,
               preview_inputs: Optional[PreviewInputs] = None) -> Optional[Dict[str, Any]]:
    """Serve one feed tab from inventory, or None when it cannot.

    Small slices normally defer to the live crawl. Workday listings supplied
    by Muse are available only from inventory, including on narrow searches.
    A preview scores a bounded recent slice for a cold personalized board.
    This internal option must never be forwarded to a completed search.
    """
    from services import job_inventory_service as inv
    from services.workday_jobs_service import (
        _attach_feasibility, _attach_sponsorship, _clamp_tz_offset,
        _load_resume_profile,
    )

    started = datetime.now(timezone.utc)
    titles = [str(t).strip() for t in (payload.get("titles") or []) if str(t or "").strip()]
    industries = [str(i).strip() for i in (payload.get("industries") or []) if str(i or "").strip()]
    companies = [str(c).strip() for c in (payload.get("companies") or []) if str(c or "").strip()]
    us_only = bool(payload.get("us_only", True))
    remote_only = bool(payload.get("remote_only", False))
    # The For-you board (its scans and the 30-minute rebuild both say so)
    # carries every country, each card tagged `geo_us`; the client filters.
    all_geos = str(payload.get("board") or "") == "for_you"
    if all_geos:
        # Remote-only is a filter in the browser too (`is_remote` on cards).
        remote_only = False
    try:
        min_salary = float(payload.get("min_salary") or 0) or 0.0
    except (TypeError, ValueError):
        min_salary = 0.0
    # Unknown remains unknown, and the caller decides what to do with it.
    # Default True: most postings publish no band, and treating "unpriced" as
    # "fails the filter" hides the market instead of narrowing it. Only an
    # explicit False drops them, and the payload echoes the choice back so the
    # surface can say which it did.
    include_unknown_salary = payload.get("include_unknown_salary")
    include_unknown_salary = (True if include_unknown_salary is None
                              else bool(include_unknown_salary))
    user_email = str(payload.get("user_email") or "")
    tz_offset = _clamp_tz_offset(payload.get("tz_offset_minutes"))

    if preview_inputs and (preview_until is None or not user_email or user_email != preview_inputs.email):
        raise ValueError("Preview inputs must belong to the same personalized preview")
    skills, resume_years = preview_inputs.resume if preview_inputs else _load_resume_profile(user_email)
    if not user_email:
        payload_skills = [str(s).strip() for s in (payload.get("resume_skills") or [])
                          if str(s or "").strip()]
        if payload_skills:
            skills = payload_skills[:60]
        try:
            if payload.get("resume_years") is not None:
                resume_years = max(0, int(payload["resume_years"]))
        except (TypeError, ValueError):
            pass

    # Built BEFORE retrieval: its role families widen the query (the pool was
    # the feed's binding constraint, not the ranking), and reusing the same
    # object for scoring means the resume is loaded and analysed once.
    profile = preview_inputs.profile if preview_inputs else _build_profile(user_email, skills, resume_years)
    # The saved search can predate a change in preferences, and generated
    # titles can omit a declared role. Allow all 12 targets alongside the
    # 40 search phrases, only for the personalized board.
    if all_geos and user_email and profile:
        declared = [role for entry in profile.get("_profiles") or []
                    for role in (entry.get("profile") or {}).get("declared_target_roles") or []]
        titles = list(dict.fromkeys(declared + titles))
    # UNION of every resume's families, not the active resume's. Same reasoning
    # as the docstring above — retrieval that is too tight reads as an empty
    # market — except the pool was additionally narrowed to whichever file
    # happened to be pinned. A user with a Backend and a Cloud resume retrieves
    # for both families now, and `fit_score` still decides the ordering.
    families = _role_families(titles, skills,
                              sorted(_resume_families(profile)))
    # Health data titles can otherwise bring every general business analyst
    # into a specialist search. Preserve broader explicit targets and mixed CVs.
    from services import fit_score
    clinical = bool(all_geos and user_email and profile and
                    _resume_families(profile) == {"medical_coding"} and
                    "medical_coding" in families and set(families) <= {"medical_coding", "data_analysis"} and
                    all(re.search(r"\b(?:health|healthcare|clinical|ehr)\b", t, re.I)
                        for t in titles if fit_score.classify_role(t) == "data_analysis"))
    if clinical:
        families = ["medical_coding"]
    hr_systems = bool(all_geos and user_email and profile and
                      _hr_systems_only(titles, _resume_families(profile)) and
                      any("hr systems" in ((p.get("profile") or {}).get("legacy_specialties") or ())
                          for p in profile.get("_profiles") or []))
    personalized = bool(all_geos and user_email and profile and families)
    preview = preview_until is not None
    preview_filters = {}
    if preview:
        if not personalized:
            return None
        # Reuse the indexed role/cost/date path. The full scan separately
        # recovers undated, misclassified and adjacent roles and older jobs.
        from services import experience_view
        experience = preview_inputs.experience if preview_inputs else experience_view.for_user(user_email)
        bands = [b for b, level in experience_view._VIEW_OF_BAND.items()
                 if level in (experience.get("levels") or [])]
        preview_filters = dict(
            seniorities=bands + [inv.SENIORITY_UNKNOWN] if bands else None,
            senior_years_limit=_senior_limit(experience),
            title_pattern=fit_score.HR_PLATFORM if hr_systems else None,
        )
    retrieval = dict(source=None if source == SOURCE_CAREER else source,
                     sources=CAREER_FEED_SOURCES if source == SOURCE_CAREER else None,
                     industries=industries or None, tenants=companies or None,
                     work_mode="remote" if remote_only else None)

    def load_window():
        return inv.find_active_fresh(
            **retrieval, role_families=families or None,
            max_age_days=min(7, WINDOW_DAYS) if preview else WINDOW_DAYS,
            limit=128 if preview else CANDIDATE_LIMIT,
            # Full boards include an independent slice of undated listings.
            include_undated=not preview, **preview_filters,
        )

    try:
        if personalized and not preview:
            from services import incremental_inventory
            view = incremental_inventory.begin(inv._postings())
            if view is not None:
                retrieval["inventory_view"] = view
            window = []
            own, targets = _personal_candidates(
                titles, families, user_email, window=window, load_window=load_window,
                profiles=profile.get("_profiles") or (), **retrieval)
        else:
            window = load_window()
    except Exception as exc:
        logger.warning("inventory_feed: retrieval failed for %s: %s",
                       source, type(exc).__name__)
        return None
    if preview:
        if not window:
            return None
        own, targets = [], []
    elif not personalized:
        own = _own_level_slice(window, user_email, role_families=families or None, **retrieval)
        targets = _title_slice(window, titles, families, user_email, **retrieval)
    extras = [] if preview else _family_slices(window, families, **retrieval)
    by_id = {d["job_id"]: d for d in window + own + extras}
    title_extra = list({d["job_id"]: d for d in targets if d["job_id"] not in by_id}.values())
    by_id.update((d["job_id"], d) for d in title_extra)
    docs = list(by_id.values())

    # Geo is decided by the ONE shared rule (`us_geo`), not a country-code
    # check: most inventory rows carry no parsed country (boards ship a
    # free-text location), so a country-code test passes almost everything and
    # leaks obvious non-US rows - "IN_Senior Associate_DevOps_GCC" and
    # Commonwealth Bank both showed up in a US-only slice. This module used to
    # borrow `career_pages_service._keep_us` for BOTH source tabs, which was
    # the weaker of the two implementations then in the tree.
    from services import us_geo

    # === employer policy (employer-policy-1.0.0) ===========================
    # Decided on the RAW documents (they carry status / verification / board
    # fields the tab row does not), annotated onto each row, and enforced
    # BEFORE `_dedupe` so an excluded copy can never win a dedupe group.
    from services import employer_policy as ep
    policy_prefs = preview_inputs.policy if preview_inputs else (
        ep.get_prefs(user_email) if user_email else ep.default_prefs())
    allowed_docs, policy_block = ep.apply(docs, policy_prefs)
    allowed_ids = {id(d) for d in allowed_docs}

    rows: List[Dict[str, Any]] = []
    policy_dropped = 0
    has_muse_result = False
    physical_duties = set()
    for doc in docs:
        if hr_systems and fit_score.classify_role(doc.get("title_raw")) != "hr":
            continue
        physical = personalized and _physical_duties(doc.get("title_raw") or "", doc.get("requirements") or {})
        if physical and "hardware_engineering" not in families:
            continue
        if not physical and _contradicts_its_family(doc):
            continue
        # Muse delivers a full JD. Between upsert and parsing, a title-only
        # score could otherwise survive in the board cache for a full cycle.
        if doc.get("origin") == "muse" and not doc.get("requirements"):
            has_muse_result = True
            continue
        row = _row_from_posting(doc, tz_offset=tz_offset)
        if row is None:
            continue
        if physical:
            row["_requirements"] = dict(doc["requirements"], role_family="hardware_engineering",
                                        engineering_specialty="physical_engineering")
            physical_duties.add(id(row))
        if personalized and doc.get("_duty_match"):
            tier, row["_duty_profiles"] = doc["_duty_match"]
            row["duty_match"] = tier
            if tier == "related":
                row["related_opportunity"] = True
                row["related_reason"] = ("Your work or projects overlap with these duties. "
                                         "Check the role and required qualifications.")
        if personalized and doc.get("level_evidence"):
            row["_fixed_level"] = True
        row.update(ep.public_blocks(doc))
        if id(doc) not in allowed_ids:
            policy_dropped += 1
            continue
        is_us = us_geo.keep_us_row(row)
        if all_geos:
            row["geo_us"] = bool(is_us)
        elif us_only and not is_us:
            continue
        # Salary floor. Drops rows whose band is KNOWN and below the floor, and
        # keeps rows with no stated band. That asymmetry is deliberate: most
        # postings do not publish a salary, so treating unknown as "fails the
        # filter" would empty the feed and, worse, would silently hide the
        # market rather than narrow it. The row carries `salary_confidence` so
        # the frontend can label what it is showing.
        if min_salary:
            top = row.get("salary_max_annual") or row.get("salary_min_annual")
            if top is None:
                if not include_unknown_salary:
                    continue
            elif top < min_salary:
                continue
        elif not include_unknown_salary:
            # "Only show jobs with published pay" is a filter in its own right,
            # independent of any floor.
            if (row.get("salary_max_annual") or row.get("salary_min_annual")) is None:
                continue
        if source == SOURCE_WORKDAY and doc.get("origin") == "muse":
            has_muse_result = True
        rows.append(row)
    rows = _dedupe(rows)
    # Show the EMPLOYER, not the legal entity the board stamped on the
    # requisition. `_dedupe` already collapses JPMorgan's three CX copies of
    # one requisition into a single card (`_req_key`), but which of the three
    # SURVIVES is whichever arrived first — measured across all six input
    # orders, the kept name was "JPMorgan Chase", "CHASE FAMILY LIMITED
    # PARTNERSHIP NO. 5" and "NUTMEG CONTAINER CORPORATION" in two orders
    # each. So the duplicate was already gone and the name was still a coin
    # flip, which is worse than it sounds: a card showing "NUTMEG CONTAINER
    # CORPORATION" also looks its sponsorship up under that name and finds
    # nothing.
    #
    # `employer_display` is the existing, curated answer and was simply never
    # wired into this path. Its first rung is a name-level correction that
    # needs no registry read (NUTMEG / CHASE FAMILY -> JPMorgan Chase,
    # M.J. WILLIAMS COMPANY -> Boeing); the canonical-registry rung is
    # available now that the id is projected. The original is preserved on
    # `employer_name_original` so a card can still say "also listed as".
    try:
        from services import employer_display
        employer_display.apply_display_names(rows)
    except Exception as exc:  # pragma: no cover - display polish is best effort
        logger.warning("inventory_feed: display names skipped: %s", type(exc).__name__)
    # The kind of employer each card is from (Big Tech & MNCs, enterprise,
    # startup, staffing), with the evidence for it - what the board's grouped
    # company filter reads. After display names, so the grouping sees the
    # employer's name rather than the legal entity a board printed.
    from services import company_type
    if preview_inputs and rows:
        try:
            company_type.annotate(rows, classifier=preview_inputs.classifier)
        except Exception as exc:
            # Classifier construction is normally guarded inside annotate.
            # A failed cached_property still lets the second tab try again.
            logger.warning("inventory_feed: preview grouping skipped: %s", type(exc).__name__)
    else:
        company_type.annotate(rows)

    # "Too thin" is a statement about INVENTORY warmth, so it is judged before
    # the policy: a warm slice the user's policy narrows is served short and
    # honest (`policy.excluded_counts`), never handed to the live crawl to
    # find more of what the user excluded.
    specialist_rows = (clinical and rows) or (hr_systems and any(
        _hr_systems_role(r.get("title") or "") for r in rows))
    if (not preview and not specialist_rows and not has_muse_result
            and sum(bool(r.get("geo_us", True)) for r in rows) + policy_dropped < MIN_ROWS):
        logger.info("inventory_feed: %s slice too thin (%d < %d) - deferring to crawl",
                    source, len(rows) + policy_dropped, MIN_ROWS)
        return None

    clinical_duties = set()
    if clinical:
        for row in rows:
            req = row.get("_requirements") or {}
            if _clinical_coder(row.get("title") or "", req):
                row["_requirements"] = dict(req, role_family="medical_coding")
                clinical_duties.add(id(row))
    if preview:
        # A database timeout cannot interrupt CPU work on a large resume set.
        # Finish each small batch and keep only rows scored by the normal engine.
        scored = 0
        while scored < len(rows) and time.monotonic() < preview_until:
            batch = rows[scored:scored + 8]
            _score_rows(batch, user_email, skills, resume_years, profile=profile)
            scored += len(batch)
        del rows[scored:]
    else:
        _score_rows(rows, user_email, skills, resume_years, profile=profile)
    if personalized:
        from services import experience_view
        view = experience if preview else experience_view.for_user(user_email)
        for row in rows:
            _apply_experience_view(row, view)
    # Keep unclassified titles. A stale family or a conflicting title
    # classification needs positive evidence from the full job and resume.
    if families:
        from services import fit_score
        allowed = set(families)
        outside = {d["job_id"] for d in title_extra if d.get("role_family") not in allowed}
        pattern = title_pattern(titles, cap=52) if personalized and (clinical or outside) else ""
        preferred = re.compile(pattern, re.I) if pattern else None

        def _in_family(row: Dict[str, Any]) -> bool:
            if hr_systems:
                title = row.get("title") or ""
                if _hr_systems_role(title):
                    return True
                # Keep supported HR alternatives available behind Related.
                if fit_score.classify_role(title) == "hr" and _supported_match(row, require_alignment=True):
                    row["related_opportunity"] = True
                    row["related_reason"] = "This HR role is outside your requested HR systems specialty."
                    return True
                return False
            if id(row) in physical_duties:
                return _supported_match(row)
            if clinical:
                title = row.get("title") or ""
                family = fit_score.classify_role(title)
                if family == "medical_coding" or id(row) in clinical_duties:
                    return True
                return bool(preferred and preferred.search(title) and _supported_match(row))
            if row.get("duty_match"):
                return (personalized and _supported_match(row, require_alignment=True)
                        and row.get("match_score", 0) >= 65)
            if personalized and _supported_match(row, require_alignment=True):
                return True
            title = row.get("title") or ""
            fam = fit_score.classify_role(title)
            if row.get("job_id") in outside:
                # A JD keyword can put an unclassified title under the wrong
                # occupation. Require the actual search phrase and a real fit.
                return bool(preferred and preferred.search(title) and _supported_match(row)
                            and (fam is None or fam in allowed))
            return fam is None or fam in allowed

        rows = [r for r in rows if _in_family(r)]
    if LOCATION_ROLLUP:
        # _dedupe has already collapsed proven duplicates. Preserve separate
        # matching requisitions even if the employer reused a title.
        if personalized:
            distinct = [r for r in rows if _supported_match(r)]
            rows = distinct + _collapse_locations([r for r in rows if not _supported_match(r)])
        else:
            rows = _collapse_locations(rows)
    from services.career_pages_catalog import marketplace_sort_key
    rows.sort(key=lambda j: (
        marketplace_sort_key(j),
        -(j.get("match_score") or 0),
        -_tie_break(j),
        j.get("days_ago") if j.get("days_ago") is not None else 99))
    # Establish explicit refusals before reserving space for default-view matches.
    try:
        _attach_sponsorship(rows)
        _sponsorship_from_stored_requirements(rows)
    except Exception as exc:  # pragma: no cover - enrichment is best effort
        logger.warning("inventory_feed: sponsorship skipped: %s", type(exc).__name__)
    # Optional matches have their own budget. They cannot displace a
    # default card, including a low-scoring card or a non-US result.
    reviews = [r for r in rows if r.get("related_opportunity")]
    rows = [r for r in rows if not r.get("related_opportunity")]
    rows = (_cap_keeping_own_level([r for r in rows if r.get("geo_us", True)], user_email,
                                   allow_overflow=personalized)
            + [r for r in rows if r.get("geo_us") is False][:INTL_KEEP])

    rows.extend(reviews[:200])
    _attach_feasibility(rows, skills, resume_years)
    rows.sort(key=lambda j: (
        marketplace_sort_key(j),
        -(j.get("match_score") or 0),
        j.get("days_ago") if j.get("days_ago") is not None else 99))
    try:
        _demote_unreachable_sponsors(rows, user_email, preview_inputs=preview_inputs)
    except Exception as exc:  # pragma: no cover - enrichment is best effort
        logger.warning("inventory_feed: sponsorship skipped: %s", type(exc).__name__)

    if preview:
        # The complete board still includes optional categories behind
        # their existing browser filters. Lead with well-supported matches.
        levels = view.get("levels") or []
        rows = [row for row in rows if (
            _supported_match(row) and row.get("match_score", 0) >= 65
            and not row.get("related_opportunity")
            and row.get("sponsorship") != "refused"
            and str(row.get("apply_link") or "").startswith(("https://", "http://"))
            and row.get("days_ago") is not None and 0 <= row["days_ago"] < 7
            and (not levels or not experience_view._VIEW_OF_BAND.get(row.get("seniority"))
                 or experience_view._VIEW_OF_BAND[row["seniority"]] in levels)
        )]
        rows.sort(key=lambda row: not row.get("geo_us", True))
        rows = rows[:24]
        if not rows:
            return None

    tenants_with_results = len({r.get("tenant") for r in rows if r.get("tenant")})
    for row in rows:
        row.pop("_requirements", None)
        row.pop("_req_key", None)
        # The stored taxonomy verdict was needed to SCORE the row and is read
        # by no card. At ~680 bytes it was a fifth of every card, and a
        # 1,500-card tab is what crossed Lambda's 6 MB response limit on
        # 2026-10-22 (6.63 MB) and silently emptied the Workday tab.
        row.pop("tech", None)

    result: Dict[str, Any] = {
        "ok": True,
        "generated_at": started.isoformat(),
        "jobs": rows,
        "total": len(rows),
        "window_counts": _window_counts([r for r in rows if r.get("geo_us", True)]),
        "query_terms": titles,
        "tenants_total": 0 if preview else _registry_size(source),
        # The crawl already covered the whole registry; there is no per-request
        # partial progress to report, and claiming otherwise would be a lie the
        # tab's progress UI would render.
        "tenants_done": 0 if preview else _registry_size(source),
        "tenants_with_results": tenants_with_results,
        "industries_available": _industries_for(source),
        "cache_hit": True,
        "us_only": us_only,
        "min_salary": min_salary or None,
        "include_unknown_salary": include_unknown_salary,
        "resume_skill_count": len(skills),
        "diagnostics": {"task_errors": 0, "served_from": "inventory",
                        "candidates": len(docs), "title_slice": len(title_extra)},
        "errors": [],
        "served_from": "inventory",
        "policy": policy_block,
    }
    if preview:
        result["preview"] = True
        result["cache_hit"] = False
    elif source == SOURCE_CAREER:
        result["ats_available"] = _ats_available()
    return result


def _ats_available() -> List[str]:
    """ATS kinds the career tab may be filtered by.

    This was `career_pages_catalog.ATS_KINDS`, i.e. the seven vendors that
    happen to have Python catalog rows. Everything ADR-004 added — Oracle,
    iCIMS, Taleo, Jobvite, BambooHR, UKG, Paylocity, Rippling, Cornerstone,
    JazzHR — was therefore absent from the filter a seeker is offered, even
    while its postings were in the results. Advertise what is actually
    crawlable.
    """
    kinds = set()
    try:
        from services.career_pages_catalog import ATS_KINDS
        kinds.update(ATS_KINDS)
    except Exception:  # pragma: no cover
        pass
    try:
        from services.ats_providers import registry as ats_registry
        kinds.update(_ats_key(v) for v in ats_registry.vendors())
    except Exception:  # pragma: no cover
        pass
    kinds.discard("workday")   # its own tab
    return sorted(k for k in kinds if k)


def _registry_size(source: str) -> int:
    try:
        from services import job_ingest_worker as w

        return len(w.registry_members(source))
    except Exception:  # pragma: no cover
        return 0


def _industries_for(source: str) -> List[str]:
    try:
        if source == SOURCE_CAREER:
            from services.career_pages_catalog import INDUSTRIES

            return list(INDUSTRIES)
        from services.workday_jobs_service import INDUSTRIES as WD_INDUSTRIES

        return list(WD_INDUSTRIES)
    except Exception:  # pragma: no cover
        return []


#: Sponsorship verdicts a candidate who NEEDS sponsorship cannot realistically
#: reach. `unknown` is deliberately absent - absence of evidence is not
#: evidence, and most employers publish nothing.
_UNREACHABLE_SPONSORSHIP = frozenset({"refused", "rare"})


def requires_sponsorship(user_email: str) -> bool:
    """Whether this user has declared they need visa sponsorship.

    Delegates to `work_authorization.get_profile`, which is now THE reader for
    this fact: `visa_profiles.work_authorization` first, the visa-timeline
    status second (an F-1 on OPT has effectively answered this question), and
    the legacy `user_preferences.requires_sponsorship` boolean this function
    used to read on its own, third.

    That legacy read is exactly why this delegates rather than duplicates. The
    boolean is set by an onboarding question most accounts never saw — the live
    account this work started from had `user_preferences` holding only an
    experience level, a remote preference and six target roles — so reading it
    alone answered `False` for a student on OPT and the whole demotion below
    never fired.

    Any failure still reads as False: a feed that silently reorders itself
    because a lookup broke is worse than one that does not reorder at all.
    """
    if not user_email:
        return False
    try:
        from services import work_authorization as wa
        return bool(wa.get_profile(user_email).get("needs_sponsorship"))
    except Exception:  # pragma: no cover - never fail a search on a preference
        logger.warning("inventory_feed: sponsorship preference unavailable")
        return False


def _sponsorship_from_stored_requirements(rows: List[Dict[str, Any]]) -> None:
    """Re-derive `sponsorship` from the STORED requirements on each posting.

    `_attach_sponsorship` is shared with the live-crawl path and reads its
    highest-fidelity signal out of `title + description`. On THIS path the
    description is deliberately empty — the body lives in S3 and scoring runs
    off `requirements` (see the row builder) — so the JD regex matches
    nothing, every row falls through to the tenant tier table, and a tenant
    that table does not name resolves `unknown`.

    That is not a cosmetic gap. `_demote_unreachable_sponsors` only fires on
    `refused` / `rare`, so on the inventory path — the one that actually
    serves the feed since the ADR-003 read cutover — it fired on nothing, for
    every user, since the cutover. Measured live on an F1-OPT account:
    `requires_sponsorship` returns True, RTX's postings store
    `clearance_required: true` AND `work_authorization_restricted: true`, and
    RTX still held six of the first twenty-four cards with an H-1B chip on
    them. The verdict existed at ingest, was stored correctly, and was then
    read from the one field the row does not carry.

    The stored flags ARE the JD verdict — `fit_score.extract_requirements`
    produced them from the real body when the posting was ingested — so they
    outrank the tenant-tier estimate and are applied after it.

    A clearance requirement is treated as unreachable for a sponsorship-
    needing candidate for the same reason the JD text is: US-cleared work is
    US-person work. This is still a DEMOTION, never a filter — silence stays
    `unknown`, and nothing is removed.
    """
    from services import fit_score
    for row in rows:
        reqs = row.get("_requirements") or {}
        if not isinstance(reqs, dict):
            continue
        if fit_score.export_review_required(reqs) and not reqs.get("clearance_required"):
            row.update(sponsorship="unknown", h1b_sponsor=False, sponsor_source="jd_requirements",
                       sponsor_note="Check the posting's export authorization options. "
                                    "They do not establish visa sponsorship.")
        elif reqs.get("work_authorization_restricted") or reqs.get("clearance_required"):
            row["sponsorship"] = "refused"
            row["h1b_sponsor"] = False
            row["sponsor_source"] = "jd_requirements"
            row["sponsor_note"] = (
                "This posting states a US work-authorization or security-clearance "
                "requirement.")


def _demote_unreachable_sponsors(rows: List[Dict[str, Any]],
                                 user_email: str, *, preview_inputs: Optional[PreviewInputs] = None) -> None:
    """Flag rows an international candidate almost certainly cannot convert.

    `sponsorship` already carries the verdict; nothing read it for ORDER. For
    one live F-1 OPT account, 171 of 1,006 rows (17%) were defence and
    clearance employers, 108 of them already marked `rare`, and two of them
    sat in his top twenty - roles he cannot take, above roles he can.

    This DEMOTES, it does not hide. The platform rule is that a filter never
    removes a job on a signal this soft, and `rare` means "files
    occasionally", not "never": the row stays reachable, it just stops
    outranking employers that do sponsor. `unknown` is untouched, because most
    postings say nothing and treating silence as refusal would hide the
    market. `match_score` is not modified - this is `rank_score` territory.
    """
    if not rows or not (preview_inputs.needs_sponsorship if preview_inputs else requires_sponsorship(user_email)):
        return
    for row in rows:
        if str(row.get("sponsorship") or "") in _UNREACHABLE_SPONSORSHIP:
            row["sponsorship_demoted"] = True
