"""Job-search title seed across ALL parsed resumes, cached by resume-set fingerprint.

Union of ``job_titles`` on each parsed ``resume_assets`` row is free (already
extracted at parse time). The LLM title synthesizer (``suggest_filters``)
runs ONLY when the resume set fingerprint changes AND we have no stored
synth for that fingerprint. Upload / delete / reparse changes the
fingerprint; browsing Jobs does not.
"""
from __future__ import annotations

import functools
import hashlib
import re
import logging
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from services import resume_access
from utils.db_connect import DBConnect

logger = logging.getLogger(__name__)

TITLE_CAP = 40
_COL = "job_filter_preferences"

# Same-container lock so Jobs hydrate + Daily Pipeline mounting together
# cannot fire two PRO synths for one user. Cross-Lambda races are still
# possible; the fingerprint re-check immediately before the LLM call
# collapses most of those.
_synth_locks: Dict[str, threading.Lock] = {}
_synth_locks_guard = threading.Lock()


def _lock_for(user_email: str) -> threading.Lock:
    with _synth_locks_guard:
        return _synth_locks.setdefault(user_email, threading.Lock())


def _db():
    return DBConnect().get_db()


def _iso(value: Any) -> str:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value or "")


def fingerprint_assets(assets: List[Dict[str, Any]]) -> str:
    """Stable id of the parsed-resume set. Changes iff an asset is added,
    removed, or re-parsed."""
    parts = []
    for asset in sorted(assets, key=lambda a: str(a.get("resume_id") or "")):
        rid = str(asset.get("resume_id") or "")
        if not rid:
            continue
        parts.append(f"{rid}:{_iso(asset.get('parsed_at'))}")
    if not parts:
        return ""
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:24]


def union_titles_from_assets(assets: List[Dict[str, Any]]) -> List[str]:
    """Case-insensitive merge of stored job_titles, newest assets first."""
    seen: set = set()
    out: List[str] = []
    for asset in assets:
        raw = asset.get("job_titles") or []
        if not raw:
            structured = asset.get("structured") or {}
            if isinstance(structured, dict):
                from schemas.resume_schemas import extract_job_titles

                raw = extract_job_titles(structured)
        if not isinstance(raw, list):
            continue
        for title in raw:
            text = str(title or "").strip()
            if not text:
                continue
            key = text.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(text)
            if len(out) >= TITLE_CAP:
                return out
    return out


#: Titles that carry the software market and must never be cut by `TITLE_CAP`.
#: Every one is a canonical phrase in `tech_taxonomy` and every one matches
#: live inventory: "Software Engineer" alone matches 4,412 of 30,335 active
#: core-tech postings, "Software Development Engineer" 445 (it is what Amazon,
#: and only Amazon at this volume, posts under).
_ALWAYS_MATCHABLE = (
    "Software Engineer", "Software Developer", "Software Development Engineer",
)


#: Words whose natural casing `str.title()` gets wrong. The vocabulary is
#: stored lower-case and matching is case-insensitive, so this is purely how
#: the chip reads to the user - but a feed that offers "Devops Engineer" and
#: "Sre" looks broken, and a user who does not trust the chips edits them.
_TITLE_CASE_FIXES = {
    "Devops": "DevOps", "Devsecops": "DevSecOps", "Sre": "SRE", "Ai": "AI",
    "Ml": "ML", "Mlops": "MLOps", "Ui": "UI", "Ux": "UX", "Qa": "QA",
    "Ios": "iOS", "Sde": "SDE", "Swe": "SWE", "Api": "API", "Sdet": "SDET",
    "Nlp": "NLP", "Llm": "LLM", "Etl": "ETL", "Bi": "BI", "It": "IT",
    "Cicd": "CI/CD", "Genai": "GenAI", "Gitops": "GitOps", "Mts": "MTS",
}

#: Phrases that are a DIFFERENT JOB, not a level variant of the same one. A
#: search-title vocabulary for an individual contributor must never contain
#: them: "software engineering manager" matches with the same word boundaries
#: as "software engineer" and would put people-management reqs in an IC feed.
_NEVER_SEARCH = ("manager", "director", "head of", "vp ", "vice president")

#: Bare gerunds. `tech_taxonomy` carries them because they CLASSIFY a posting
#: correctly, but they are a discipline rather than a role: as a search term
#: "software engineering" matches "Software Engineering Manager" (and not
#: "Software Engineer", which is a different token), so it readmits exactly
#: what `_NEVER_SEARCH` removes.
_NOT_A_ROLE = frozenset({
    "software engineering", "software development", "devops", "devsecops",
    "site reliability engineering", "platform engineering", "data engineering",
    "machine learning", "cloud computing", "quality assurance",
})


#: Spellings the taxonomy keeps because they CLASSIFY a posting, but that the
#: expansion must never offer as a search title: almost no posting is titled
#: this way, and a chip reading "Polyglot Engineer" makes the whole list look
#: generated (reported 2026-10-27). A title the seeker actually HELD is still
#: searched - this gates only what the expansion invents.
_NOT_A_SEARCH_TITLE = frozenset({
    "polyglot engineer", "software craftsperson", "mts software", "software engr",
    "development engineer software", "product engineer",
})


#: Specialties staffed from one pool: the same posting is titled DevOps, SRE
#: or Platform Engineer depending on the employer. A candidate the taxonomy
#: read as one of them searches the others too, after their own.
_ADJACENT_SPECIALTIES = {
    "devops": ("sre", "platform_engineering"),
    "sre": ("devops", "platform_engineering"),
    "platform_engineering": ("devops", "sre"),
}


#: A presentable role name ends in one of these. It is what separates
#: "Backend Engineer" from "MTS Software" inside the same vocabulary.
_ROLE_NOUNS = frozenset({
    "engineer", "developer", "architect", "scientist", "analyst",
    "administrator", "programmer", "sre", "specialist", "lead",
})


#: Whole-phrase spellings `str.title()` cannot reach, because the fix spans
#: more than one word ("ci cd" -> "CI/CD").
_PHRASE_CASE_FIXES = {
    "ci cd engineer": "CI/CD Engineer",
    "ci cd": "CI/CD",
}


def _display_title(phrase: str) -> str:
    fixed = _PHRASE_CASE_FIXES.get(phrase.lower())
    if fixed:
        return fixed
    return " ".join(_TITLE_CASE_FIXES.get(w, w) for w in phrase.title().split())


#: Engineering disciplines `tech_taxonomy` has no phrase for, and the role
#: names each is hired under. A power-systems graduate's titles were "Graduate
#: Service Assistant", "Graduate Research Assistant" and "Electrical Design
#: Trainee", so the non-tech pass-through handed those back as search terms and
#: the board searched for assistantships. The discipline was in the degree and
#: the summary all along.
_DISCIPLINE_ROLE_NAMES: Tuple[Tuple[re.Pattern, Tuple[str, ...]], ...] = (
    (re.compile(r"(?<![a-z])(power systems?|electrical power|power (and|&) energy|"
                r"power engineering)(?![a-z])"),
     ("Power Systems Engineer", "Electrical Engineer")),
    (re.compile(r"(?<![a-z])electrical(?![a-z])"), ("Electrical Engineer",)),
    (re.compile(r"(?<![a-z])mechanical(?![a-z])"), ("Mechanical Engineer",)),
    (re.compile(r"(?<![a-z])civil(?![a-z])"), ("Civil Engineer",)),
    (re.compile(r"(?<![a-z])chemical(?![a-z])"), ("Chemical Engineer",)),
    (re.compile(r"(?<![a-z])aerospace(?![a-z])"), ("Aerospace Engineer",)),
)
#: A discipline word names an ENGINEERING role only beside one of these. An
#: "Electrical Technician" is a trade, and "Electrical Engineer" is the wrong
#: search for them.
_ENGINEERING_TITLE = re.compile(r"(?<![a-z])(engineer|engineering|design|designer)(?![a-z])")
_DEGREE_MARK = re.compile(
    r"(?<![a-z])(b\.? ?e|b\.? ?tech|b\.? ?s|bachelor\w*|m\.? ?s|m\.? ?tech|m\.? ?eng|"
    r"master\w*|ph\.? ?d|doctor\w*)(?![a-z])")

#: Titles that are not something anyone searches for: assistantships held
#: while studying, a bare "Intern", a career break. Dropped from the non-tech
#: pass-through, but only when a real title survives - an empty list reads to
#: the user as "there are no jobs".
_NOT_A_TARGET = re.compile(
    r"^((graduate|undergraduate|student)\s+)?(service|research|teaching|student)\s+"
    r"assistant$|^(intern|internship|trainee|volunteer)$|career break|upskilling|"
    r"sabbatical", re.IGNORECASE)


def _discipline_role_names(titles: Sequence[Any], degrees: Sequence[Any]) -> List[str]:
    """Role names for the engineering discipline a title or a degree states."""
    out: List[str] = []
    texts = [(str(t or "").lower(), _ENGINEERING_TITLE) for t in titles or []]
    texts += [(str(d or "").lower(), _DEGREE_MARK) for d in degrees or []]
    for text, context in texts:
        if not text or not context.search(text):
            continue
        for pattern, names in _DISCIPLINE_ROLE_NAMES:
            if pattern.search(text):
                out.extend(n for n in names if n not in out)
                break
    return out


#: Version of the title SUGGESTIONS contract. A cached bundle without it was
#: produced by the software-only synthesizer, which handed an electrical
#: power graduate "Backend Engineer", "Software Development Engineer" and
#: IT-support titles (reported 2026-10-21). Bumped whenever a stored bundle
#: could be wrong for a domain it now handles.
TITLE_SUGGESTION_VERSION = "suggest-2.1"

#: Role names an engineering DISCIPLINE is actually posted under, beyond the
#: one or two `_DISCIPLINE_ROLE_NAMES` lead with. Every entry is a literal
#: title employers post - these are search terms, matched contiguously
#: against `title_raw`, so a keyword string ("Electrical Engineer ETAP")
#: would match nothing. Intern forms are added per level, never here.
_DISCIPLINE_TITLES: Dict[str, Tuple[str, ...]] = {
    "electrical": (
        "Electrical Engineer", "Power Systems Engineer", "Electrical Design Engineer",
        "Power Engineer", "Protection and Control Engineer", "Protection Engineer",
        "Substation Engineer", "Relay Engineer", "Controls Engineer", "Electrical Project Engineer",
        "Interconnection Engineer", "Grid Engineer", "Electrical Field Engineer",
        "Renewable Energy Engineer", "Energy Engineer", "Electrical Engineer I",
        "Associate Electrical Engineer", "Junior Electrical Engineer",
    ),
    "mechanical": (
        "Mechanical Engineer", "Mechanical Design Engineer", "Design Engineer",
        "Manufacturing Engineer", "Product Engineer", "HVAC Engineer",
        "Mechanical Engineer I", "Associate Mechanical Engineer",
    ),
    "civil": (
        "Civil Engineer", "Structural Engineer", "Geotechnical Engineer",
        "Transportation Engineer", "Water Resources Engineer", "Civil Engineer I",
    ),
    "chemical": (
        "Chemical Engineer", "Process Engineer", "Chemical Process Engineer",
    ),
    "aerospace": (
        "Aerospace Engineer", "Propulsion Engineer", "Avionics Engineer",
    ),
}
#: Which discipline `_DISCIPLINE_ROLE_NAMES`' first role name stands for.
_DISCIPLINE_OF_NAME = {
    "Power Systems Engineer": "electrical", "Electrical Engineer": "electrical",
    "Mechanical Engineer": "mechanical", "Civil Engineer": "civil",
    "Chemical Engineer": "chemical", "Aerospace Engineer": "aerospace",
}

#: Legacy role families that are a DIFFERENT occupation for someone whose
#: background is a physical engineering discipline and who shows no software
#: evidence: the software market and the IT-support desk. A title that names
#: a physical domain ("Embedded Software Engineer", "Controls Engineer") is
#: kept - that is the discipline's own software.
_OFF_DISCIPLINE_FAMILIES = frozenset({
    "software_engineering", "it_support", "devops", "qa", "security",
    "customer_support",
})
_PHYSICAL_QUALIFIER = re.compile(
    r"(?<![a-z])(embedded|firmware|fpga|hardware|controls?|plc|scada|power|"
    r"electrical|electronics?|mechanical|robotics?|automation|substation|grid)"
    r"(?![a-z])", re.IGNORECASE)

#: Evidence that a résumé IS software work, so none of the above applies.
#: Degrees count; a held or declared title that reads as software counts.
_SOFTWARE_DEGREE = re.compile(
    r"(?<![a-z])(computer science|software|information technology|"
    r"computer engineering|data science|information systems|"
    r"computer applications)(?![a-z])", re.IGNORECASE)


#: A title that names no technology at all. "Systems Engineer" is aerospace,
#: defense and power-systems work as often as it is IT, and an electrical
#: graduate who DECLARED it as a target (2026-10-23, bbo***) was switched onto
#: the software branch by it: the electrical plan vanished and "Software
#: Engineer / Developer / SDE" were searched. A bare one is not evidence of
#: software; "Linux / Cloud / IT Systems Engineer" still is.
_AMBIGUOUS_SYSTEMS_TITLE = re.compile(
    r"^\s*(?:(?:associate|junior|jr\.?|senior|sr\.?|lead|staff|principal|entry[- ]level|"
    r"graduate|early career)\s+)*systems?\s+engineer(?:ing)?(?:\s+(?:intern|co-?op|"
    r"i{1,3}|iv|[1-4]|trainee|associate))*\s*$", re.IGNORECASE)


def _is_software_title(title: Any) -> bool:
    from services import fit_score

    text = str(title or "").strip()
    if not text or _AMBIGUOUS_SYSTEMS_TITLE.match(text):
        return False
    return (fit_score.classify_role(text) in _OFF_DISCIPLINE_FAMILIES
            and not _PHYSICAL_QUALIFIER.search(text))


def domain_title_plan(titles: Sequence[Any], degrees: Sequence[Any] = (),
                      declared: Sequence[Any] = ()) -> Dict[str, Any]:
    """Which occupation a résumé belongs to, for TITLE SUGGESTION purposes.

    Returns ``{"discipline": key|None, "software": bool, "titles": [...]}``.
    ``discipline`` is set only for a physical engineering discipline read off
    the held titles, the declared targets or the degrees, AND only when
    nothing in the résumé reads as software - a computer-science degree or a
    software title held. In that case the software title vocabulary is the
    wrong one entirely, and every consumer must use ``titles`` instead.

    Deterministic and cheap: it is called on every title-seed GET.
    """
    held = [str(t or "").strip() for t in (titles or []) if str(t or "").strip()]
    wanted = [str(t or "").strip() for t in (declared or []) if str(t or "").strip()]
    degs = [str(d or "") for d in (degrees or [])]
    software = (any(_is_software_title(t) for t in held + wanted)
                or any(_SOFTWARE_DEGREE.search(d) for d in degs))
    from services import fit_score
    if not software and any(fit_score.classify_role(t) == "medical_coding" for t in held + wanted):
        return {"discipline": "medical_coding", "software": False, "titles": [
            "Medical Coder", "Inpatient Coder", "Outpatient Coder", "Coding Specialist",
            "Medical Coding Analyst", "Coding Auditor", "DRG Validator", "DRG Reviewer",
            "DRG Validation Auditor", "Coding Compliance Auditor", "Coding Quality Analyst",
            "Coding Data Quality Auditor", "Risk Adjustment Coder", "HCC Coder", "HIM Coder",
            "Medical Records Coder", "Professional Fee Coder", "Inpatient Coding Specialist",
            "Clinical Documentation Integrity Specialist", "Clinical Documentation Improvement Specialist",
        ]}
    names = _discipline_role_names(held + wanted, degs)
    discipline = next((_DISCIPLINE_OF_NAME[n] for n in names
                       if n in _DISCIPLINE_OF_NAME), None)
    if software or not discipline:
        return {"discipline": None, "software": software, "titles": []}
    ordered: List[str] = []
    for title in names + list(_DISCIPLINE_TITLES.get(discipline, ())):
        if title not in ordered:
            ordered.append(title)
    return {"discipline": discipline, "software": False, "titles": ordered}


def off_domain_titles(candidates: Sequence[Any], plan: Dict[str, Any]) -> List[str]:
    """The candidate titles that are a different occupation under ``plan``.

    Empty unless the plan names a physical discipline - a software résumé, or
    one we cannot place, keeps every title it has. Never removes a title the
    plan itself proposes."""
    if not plan.get("discipline"):
        return []
    own = {t.lower() for t in plan.get("titles") or []}
    out: List[str] = []
    for raw in candidates or []:
        text = str(raw or "").strip()
        if text and text.lower() not in own and _is_software_title(text) \
                and text not in out:
            out.append(text)
    return out


def degrees_from_assets(assets: List[Dict[str, Any]]) -> List[str]:
    """Every degree string across the parsed resumes, with its field."""
    out: List[str] = []
    for asset in assets or []:
        structured = asset.get("structured") or {}
        education = (structured.get("education") if isinstance(structured, dict) else None) \
            or asset.get("education") or []
        for entry in education if isinstance(education, list) else []:
            if not isinstance(entry, dict):
                continue
            text = " ".join(str(entry.get(k) or "") for k in
                            ("degree", "field_of_study", "major")).strip()
            if text and text not in out:
                out.append(text)
    return out


@functools.lru_cache(maxsize=1)
def _intern_phrases() -> Tuple[Tuple[str, str], ...]:
    """`(intern phrase, its specialty)`, longest phrase first."""
    from services import tech_taxonomy as tx

    out = []
    for spec in tx.ALL_SPECIALTIES:
        for phrase in tx.title_phrases(specialties=[spec]):
            low = phrase.lower()
            if "intern" in low:
                out.append((low, spec))
    out.sort(key=lambda pair: len(pair[0]), reverse=True)
    return tuple(out)


@functools.lru_cache(maxsize=256)
def _adult_phrase_for(specialty: str) -> Optional[str]:
    """The first presentable NON-intern role name in a specialty, or None."""
    from services import tech_taxonomy as tx

    for phrase in tx.title_phrases(specialties=[specialty]):
        low = phrase.lower()
        if "intern" in low or low in _NOT_A_ROLE:
            continue
        if any(bad in low for bad in _NEVER_SEARCH):
            continue
        words = low.split()
        if 2 <= len(words) <= 4 and words[-1] in _ROLE_NOUNS:
            return low
    return None


def canonical_search_titles(titles: Sequence[Any],
                            specialties: Sequence[Any] = (),
                            *, level: Optional[str] = None,
                            degrees: Sequence[Any] = (),
                            cap: int = TITLE_CAP) -> List[str]:
    """Rewrite generated titles into ones that can actually MATCH a posting.

    The search side compiles a title list into
    ``(?<![A-Za-z0-9_])(?:escaped|escaped)(?![A-Za-z0-9_])`` and runs it
    against ``job_postings.title_raw`` - a CONTIGUOUS, literal match. The LLM
    synthesizer was prompted to emit keyword-style strings instead ("Backend
    Engineer Python", "Cloud Engineer AWS Terraform"), which are perfectly
    good queries for a Workday ``titleSearch`` box and match nothing at all
    here. Measured live: 34 of one account's 44 titles matched zero postings
    and the whole set reached 0.29% of the eligible pool.

    So this trims each title back to the longest CANONICAL phrase inside it -
    the `tech_taxonomy` vocabulary, whose authoring rule is already "a phrase
    belongs here only if, on its own in a job title, it is unambiguous", which
    is exactly the property a search term needs. "Backend Engineer Python"
    becomes "Backend Engineer"; "Software Engineer II Cloud" becomes
    "Software Engineer". Losing the stack token loses nothing real: `fit_score`
    ranks on skills far better than a title substring ever could, and the
    stack words remain available to the caller as `custom_role_terms`.

    A title with no canonical phrase in it is DROPPED rather than passed
    through, because passing it through is what produced a feed of zero.

    `level` is the candidate's band (`fit_score.resume_level`). Past
    internships dominate an early-career resume's title list - three of the
    five on the account that prompted this - and an intern search term is not
    a level variant, it is a different job: unfiltered it made "Software
    Engineering Intern" one of only two titles that matched anything at all.
    Intern phrases survive only for an actual intern.
    """
    from services import tech_taxonomy as tx

    # The FULL vocabulary, not the candidate's own specialties. Restricting it
    # to the specialties the taxonomy inferred from the resume threw away real
    # targets: the account this was built for classifies as
    # {general_software, devops, backend}, so narrowing dropped the "Platform
    # Engineer" and "Site Reliability Engineer" titles his own Cloud-Platform
    # resume had asked for. The INPUT list is what expresses intent; this
    # vocabulary only decides how a title is spelled so it can match.
    # `specialties`, when given, ADDS its phrases - it never subtracts.
    vocab = list(tx.title_phrases())
    vocab.extend(tx.title_phrases(specialties=specialties) if specialties else [])
    keep_intern = str(level or "").lower() == "intern"

    def _presentable(phrase: str) -> bool:
        return _presentable_title(phrase, keep_intern=keep_intern)
    usable = []
    for phrase in {str(p).lower() for p in vocab}:
        if phrase in _NOT_A_ROLE:
            continue
        if any(bad in phrase for bad in _NEVER_SEARCH):
            continue
        if not keep_intern and "intern" in phrase:
            continue
        usable.append(phrase)
    # Longest first, so "backend software engineer" wins over "software
    # engineer" on a title that contains both.
    usable.sort(key=len, reverse=True)
    patterns = [(p, re.compile(r"(?<![a-z0-9_])" + re.escape(p) + r"(?![a-z0-9_])"))
                for p in usable]

    out: List[str] = []
    seen: set = set()

    def _add(phrase: str) -> None:
        key = phrase.lower()
        if key not in seen:
            seen.add(key)
            out.append(phrase)

    software_vocab = {p.lower() for p in tx.title_phrases(
        families=["software_engineering", "cloud_platform"])}
    matched_software = False

    for raw in titles or []:
        text = re.sub(r"\s+", " ", str(raw or "")).strip().lower()
        if not text:
            continue
        for phrase, pattern in patterns:
            if pattern.search(text):
                _add(_display_title(phrase))
                if phrase in software_vocab:
                    matched_software = True
                break

    # The software floor goes in HERE, before the specialty expansion below,
    # because `cap` truncates and these three are the titles that carry the
    # market. Appended after the expansion they were the first to be cut.
    if matched_software:
        for phrase in _ALWAYS_MATCHABLE:
            _add(phrase)

    if not out and not keep_intern:
        # Every title this resume states is an INTERNSHIP, and the candidate
        # is not an intern. Stripping intern phrases from the vocabulary is
        # what made them match nothing, so the pass-through below would hand
        # the intern titles straight back unfiltered - the intern filter
        # defeating itself, and exactly the "why is an intern title in my
        # list" the change was made to stop. Read the intern phrase, then
        # search for the SAME specialty's ordinary role name instead: a
        # "Data Science Intern" should be searching "Data Scientist".
        for raw in titles or []:
            text = re.sub(r"\s+", " ", str(raw or "")).strip().lower()
            if not text:
                continue
            for phrase, spec in _intern_phrases():
                if re.search(r"(?<![a-z0-9_])" + re.escape(phrase) + r"(?![a-z0-9_])",
                             text):
                    grown = _adult_phrase_for(spec)
                    if grown:
                        _add(_display_title(grown))
                    break

    if not out:
        # Nothing in this resume is a technical role. `tech_taxonomy` is a
        # TECH vocabulary and has no phrase for "Registered Nurse", so
        # canonicalizing here would hand a nurse an empty list. Give the
        # caller their own titles back: worse search terms than a canonical
        # phrase, but the right occupation, which matters far more.
        #
        # This returns BEFORE the specialty expansion below on purpose. A
        # non-tech resume that picks up one stray tech specialty would
        # otherwise be handed a pure software list with its own occupation
        # erased - measured: a nurse plus `general_software` produced eleven
        # software titles and zero nursing ones.
        #
        # An engineering discipline the tech vocabulary has no phrase for
        # (power, electrical, civil...) leads, read off the titles and the
        # degrees: it is the search a power-systems graduate actually wants,
        # where their held titles were assistantships.
        kept: List[str] = _discipline_role_names(titles, degrees)
        passed: List[str] = []
        for raw in titles or []:
            text = str(raw or "").strip()
            if not text:
                continue
            if not keep_intern:
                # The vocabulary had no phrase for this title, so the
                # substitution above could not run - but handing a non-intern
                # "Data Science Intern" is still wrong, and that term matches
                # ONLY internships. Dropping the qualifier widens it to the
                # discipline, which is the closest honest reading available.
                text = re.sub(r"[\s,\-/|]*\b(intern|internship)\b[\s.]*$", "",
                              text, flags=re.IGNORECASE).strip(" ,-/|")
            if text and text.lower() not in {k.lower() for k in kept + passed}:
                passed.append(text)
        targets = [t for t in passed if not _NOT_A_TARGET.search(t)]
        kept.extend(targets if (targets or kept) else passed)
        # Held titles that name no canonical role ("Technical Associate",
        # "Analyst") on a resume whose TOOLS evidence a technical specialty
        # (Terraform, Kubernetes) searched only those titles - "Analyst" alone.
        # The specialty's head titles are added after them. Never for a title
        # history that reads as another occupation: that is the nurse with one
        # stray tech specialty above, whose own titles must stay the search.
        if specialties and not any(
                tx.classify(str(t or "")).tech_scope == tx.SCOPE_NON_TECH
                for t in titles or [] if str(t or "").strip()):
            kept = _cover_every_specialty(kept, [str(s) for s in specialties], cap,
                                          protected=len(kept), presentable=_presentable)
        return kept[:cap]

    # Breadth from the SPECIALTIES the taxonomy read off the resume, not only
    # from whatever the synthesizer happened to name. A candidate classified
    # {general_software, devops, backend} should be searching every canonical
    # role name in those specialties, and the LLM reliably names only a few of
    # them - the account this was built for got 16 titles and asked, fairly,
    # why so few.
    #
    # Gated on presentability, because these are also the CHIPS a user reads.
    # `_SPEC_RULES` is a classifier vocabulary and carries forms that classify
    # well but read as broken in a filter rail - "MTS Software", "Software
    # Engr", "Development Engineer Software".
    #
    # And gated on FAMILY, which is the expensive lesson. `inventory_feed.
    # _role_families` unions the family of EVERY title it is given, so one
    # expansion title in the wrong family admits that whole family to
    # retrieval. `classify_role` reads "Server Side Engineer" as HOSPITALITY -
    # a restaurant server - and "Product Engineer" as hardware; measured live,
    # those two alone made 33% of one account's career-pages feed off-domain
    # and put "Embedded Firmware and Software Engineer" at rank 2 with a score
    # of 89. An expansion phrase is admitted only when it reads as the same
    # kind of work the candidate's own titles do.
    from services import fit_score

    # The resume's own canonical titles and the software floor are never
    # given up to make room for an expansion head.
    core = len(out)
    home = {f for f in (fit_score.classify_role(t) for t in out) if f}

    def _admissible(phrase: str) -> bool:
        if not _presentable(phrase):
            return False
        fam = fit_score.classify_role(phrase)
        return not (home and fam is not None and fam not in home | stated_home)

    # The specialties the candidate's OWN titles name come first, then their
    # close neighbours (DevOps / SRE / Platform are staffed from one pool),
    # then everything else in the ORIGINAL taxonomy order. Measured live on
    # 2026-10-22: a "Software Engineer II - Platform Engineering" resume never
    # searched "Platform Engineer", and a DevOps resume never "Site Reliability
    # Engineer", because frontend's spellings came first and the cap cut the
    # rest. A round-robin over EVERY specialty fixed that and broke everyone
    # else (2026-10-24): "Postgres Engineer", "Mysql Engineer" and "ETL
    # Engineer" rose into a general software engineer's top ten, pulling a
    # different family into retrieval. Only the stated part is reordered.
    held = " ".join(re.sub(r"\s+", " ", str(t or "")).lower() for t in titles or [])
    given = [str(s) for s in specialties or ()]
    # `general_software` is every software search's floor already
    # (`_ALWAYS_MATCHABLE`); promoting its long tail is not a correction.
    stated = [s for s in given if s != "general_software" and any(
        re.search(r"(?<![a-z0-9_])" + re.escape(p.lower()) + r"(?![a-z0-9_])", held)
        for p in tx.title_phrases(specialties=[s]))]
    first: List[str] = []
    for spec in stated + [a for s in stated for a in _ADJACENT_SPECIALTIES.get(s, ())]:
        if spec not in first:
            first.append(spec)
    # A specialty the candidate's own title names brings its HEAD phrase's
    # family into the gate: "Platform Engineer" reads as legacy `devops`
    # while a platform engineer's home family is `software_engineering`.
    # Only the head phrase - a whole specialty would readmit "Server Side
    # Engineer" (hospitality) for anyone whose title says backend.
    stated_home = {f for f in (
        fit_score.classify_role(tx.title_phrases(specialties=[s])[0])
        for s in first if tx.title_phrases(specialties=[s])) if f}
    # Within the stated group, one head title each before any long tail.
    buckets = [[p for p in tx.title_phrases(specialties=[s]) if _admissible(p)] for s in first]
    for i in range(max((len(b) for b in buckets), default=0)):
        for bucket in buckets:
            if i < len(bucket):
                _add(_display_title(bucket[i].lower()))
    for phrase in tx.title_phrases(specialties=given) if given else []:
        if _admissible(phrase):
            _add(_display_title(phrase.lower()))

    return _cover_every_specialty(out, given, cap, protected=core, presentable=_presentable)


def _presentable_title(phrase: str, *, keep_intern: bool) -> bool:
    """A phrase the expansion may offer as a search chip: a role, not a
    discipline, a management job, an intern post for a non-intern, or a
    spelling nobody posts under."""
    low = phrase.lower()
    if low in _NOT_A_ROLE or low in _NOT_A_SEARCH_TITLE:
        return False
    if any(bad in low for bad in _NEVER_SEARCH):
        return False
    if not keep_intern and "intern" in low:
        return False
    words = low.split()
    return 2 <= len(words) <= 4 and words[-1] in _ROLE_NOUNS


def _cover_every_specialty(out: List[str], specialties: Sequence[str], cap: int, *,
                           protected: int, presentable) -> List[str]:
    """Every specialty the resume evidences keeps at least its HEAD title
    inside the cap.

    The expansion appends whole specialties in taxonomy order, so whichever
    came last lost every title to the cap: a "Software Engineer" resume with
    DevOps, platform and cloud evidence searched none of the three, while
    general-software filler ("Programmer Analyst", "Computer Programmer")
    held the slots. Measured on the eval resumes, 2026-10-27.

    Heads go at the END, replacing the lowest-ranked title that is not the
    last one standing for its own specialty, so the top of the list - what a
    seeker reads first, and what the 2026-10-24 regression was about - does
    not move. The family gate is not re-applied to a head: `classify_resume`
    already dropped every specialty whose family carries under a fifth of the
    resume's evidence, so an evidenced specialty IS the seeker's own work.
    """
    from services import tech_taxonomy as tx

    final = list(out[:cap])
    # A specialty counts as searched only when its HEAD title is: "GitOps
    # Engineer" and "Aws Engineer" used to stand in for "DevOps Engineer" and
    # "Cloud Engineer", which the family gate had refused - so a DevOps or
    # cloud resume never searched the title most of those postings carry, and
    # never retrieved that family at all (title breadth audit, 2026-10-27).
    heads: Dict[str, str] = {}
    for spec in specialties:
        head = next((p.lower() for p in tx.title_phrases(specialties=[spec])
                     if presentable(p)), None)
        if head:
            heads[spec] = head
    head_keys = {_spelling_key(h) for h in heads.values()}

    for spec, head in heads.items():
        keys = {_spelling_key(t) for t in final}
        if _spelling_key(head) in keys:
            continue
        if len(final) < cap:
            final.append(_display_title(head))
            continue
        victim = _least_needed(final, protected, head_keys)
        if victim is not None:
            del final[victim]
            final.append(_display_title(head))
    return final


#: Abbreviations that name the same role as their long form.
_ROLE_ABBREVIATIONS = {
    "nlp": "natural language processing", "ml": "machine learning",
    "genai": "generative ai", "cv": "computer vision", "k8s": "kubernetes",
    "ai": "artificial intelligence",
}


def _spelling_key(title: str) -> str:
    """"Back-End Engineer" / "Back End Engineer", "NLP Engineer" / "Natural
    Language Processing Engineer" -> one key: the same role, spelled twice.
    The feed retrieves by role family, so one spelling finds what both did."""
    words = re.sub(r"[\s\-/]+", " ", title.lower()).strip().split()
    return " ".join(_ROLE_ABBREVIATIONS.get(w, w) for w in words)


def _least_needed(final: List[str], protected: int, head_keys) -> Optional[int]:
    """The title to give up for a missing specialty head, least useful first.

    Making room used to drop whatever ranked last, and on live accounts that
    was real searches - React Developer, Full Stack Developer (title breadth
    audit, 2026-10-27). In order:
      1. another spelling of a title that stays ("Back-End Engineer" when
         "Back End Engineer" is kept) - the same search, so nothing is lost;
      2. general-software filler beyond the floor ("Programmer Analyst",
         "Computer Programmer");
      3. the lowest-ranked title.
    Never a protected title, and never the head title of an evidenced
    specialty.
    """
    from services import tech_taxonomy as tx

    seen: Dict[str, int] = {}
    for i, title in enumerate(final):
        seen.setdefault(_spelling_key(title), i)
    candidates = [i for i in range(len(final) - 1, protected - 1, -1)
                  if not (_spelling_key(final[i]) in head_keys
                          and seen[_spelling_key(final[i])] == i)]
    for i in candidates:
        if seen[_spelling_key(final[i])] != i:
            return i
    floor = {t.lower() for t in _ALWAYS_MATCHABLE}
    filler = {p.lower() for p in tx.title_phrases(specialties=["general_software"])} - floor
    for i in candidates:
        if final[i].lower() in filler:
            return i
    return candidates[0] if candidates else None


def merge_structured_for_titles(assets: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """One structured doc covering every parsed resume — one LLM call, not N."""
    if not assets:
        return None
    summaries: List[str] = []
    experience: List[Dict[str, Any]] = []
    projects: List[Dict[str, Any]] = []
    education: List[Dict[str, Any]] = []
    certifications: List[str] = []
    skills: Dict[str, List[str]] = {}
    seen_exp: set = set()
    seen_proj: set = set()
    seen_edu: set = set()
    seen_cert: set = set()
    seen_skill: Dict[str, set] = {}

    for asset in assets:
        structured = asset.get("structured")
        if not isinstance(structured, dict):
            continue
        fname = (asset.get("filename") or "resume").strip()
        summary = (structured.get("summary") or "").strip()
        if summary:
            summaries.append(f"{fname}: {summary[:400]}")
        for exp in structured.get("experience") or []:
            if not isinstance(exp, dict):
                continue
            key = (
                (exp.get("title") or "").strip().lower(),
                (exp.get("company") or "").strip().lower(),
            )
            if not key[0] or key in seen_exp:
                continue
            seen_exp.add(key)
            experience.append(exp)
        for proj in structured.get("projects") or []:
            if not isinstance(proj, dict):
                continue
            key = (proj.get("name") or "").strip().lower()
            if not key or key in seen_proj:
                continue
            seen_proj.add(key)
            projects.append(proj)
        for edu in structured.get("education") or []:
            if not isinstance(edu, dict):
                continue
            key = (
                (edu.get("degree") or "").strip().lower(),
                (edu.get("institution") or "").strip().lower(),
            )
            if key in seen_edu:
                continue
            seen_edu.add(key)
            education.append(edu)
        for cert in structured.get("certifications") or []:
            text = str(cert).strip()
            if not text:
                continue
            key = text.lower()
            if key in seen_cert:
                continue
            seen_cert.add(key)
            certifications.append(text)
        raw_skills = structured.get("skills") or {}
        if isinstance(raw_skills, dict):
            for cat, items in raw_skills.items():
                if not isinstance(items, list):
                    continue
                bucket = skills.setdefault(str(cat), [])
                seen_cat = seen_skill.setdefault(str(cat), set())
                for item in items:
                    text = str(item).strip()
                    if not text or text.lower() in seen_cat:
                        continue
                    seen_cat.add(text.lower())
                    bucket.append(text)
        elif isinstance(raw_skills, list):
            bucket = skills.setdefault("Skills", [])
            seen_cat = seen_skill.setdefault("Skills", set())
            for item in raw_skills:
                text = str(item).strip()
                if not text or text.lower() in seen_cat:
                    continue
                seen_cat.add(text.lower())
                bucket.append(text)

    if not experience and not summaries:
        return None
    return {
        "summary": " | ".join(summaries)[:1200],
        "experience": experience[:16],
        "projects": projects[:10],
        "education": education[:6],
        "certifications": certifications[:12],
        "skills": skills,
    }


def load_title_seed(user_email: str) -> Dict[str, Any]:
    if not user_email:
        return {}
    doc = _db()[_COL].find_one({"user_email": user_email}, {"title_seed": 1}) or {}
    seed = doc.get("title_seed")
    return dict(seed) if isinstance(seed, dict) else {}


def save_title_seed(user_email: str, seed: Dict[str, Any]) -> None:
    if not user_email:
        return
    payload = dict(seed)
    payload["updated_at"] = datetime.now(timezone.utc)
    _db()[_COL].update_one(
        {"user_email": user_email},
        {"$set": {"title_seed": payload, "user_email": user_email}},
        upsert=True,
    )


def _persist_union(user_email: str, fp: str, resume_titles: List[str], stored: Dict[str, Any]) -> None:
    """Write fingerprint + union only. Never clobber a concurrent synth.

    When the resume set actually changed, drop the stale synth so the next
    ``suggest_filters_cached`` re-runs. A first-visit GET (no prior synth)
    only $sets the union fields so a parallel suggest can still land.
    """
    now = datetime.now(timezone.utc)
    patch: Dict[str, Any] = {
        "user_email": user_email,
        "title_seed.fingerprint": fp,
        "title_seed.resume_titles": resume_titles,
        "title_seed.union_updated_at": now,
    }
    update: Dict[str, Any] = {"$set": patch}
    prior_synth_fp = stored.get("synth_fingerprint")
    if prior_synth_fp and prior_synth_fp != fp:
        update["$unset"] = {
            "title_seed.suggestions": "",
            "title_seed.synth_titles": "",
            "title_seed.synth_fingerprint": "",
        }
    _db()[_COL].update_one({"user_email": user_email}, update, upsert=True)


def public_title_seed(user_email: str) -> Dict[str, Any]:
    """Cheap GET payload. Recomputes the union; never calls the LLM.

    When the fingerprint matches the stored synth, ``synth_titles`` come from
    cache. When resumes changed, synth_titles is empty until the next
    ``suggest_filters_cached`` (or stays empty if the union is already thick).
    """
    assets = resume_access.list_parsed_assets(user_email)
    fp = fingerprint_assets(assets)
    resume_titles = union_titles_from_assets(assets)
    stored = load_title_seed(user_email)
    if stored.get("fingerprint") != fp or stored.get("resume_titles") != resume_titles:
        _persist_union(user_email, fp, resume_titles, stored)
    return dict(search_titles_view(user_email, assets, stored),
                resume_count=len(assets), cached=True)


def search_titles_view(user_email: str, assets: List[Dict[str, Any]],
                       stored: Dict[str, Any]) -> Dict[str, Any]:
    """What a user SEARCHES with, computed without writing anything.

    The single definition `public_title_seed` serves and the read-only feed
    audit (`scripts/user_feed_fidelity_audit.py`) replays, so the audit can
    never measure a search the product does not run.
    """
    fp = fingerprint_assets(assets)
    resume_titles = union_titles_from_assets(assets)
    synth: List[str] = []
    if stored.get("synth_fingerprint") == fp:
        raw = stored.get("synth_titles") or []
        if isinstance(raw, list):
            synth = [str(t).strip() for t in raw if str(t).strip()][:TITLE_CAP]
    degrees = degrees_from_assets(assets)
    declared = _declared_targets(user_email)
    plan = domain_title_plan(resume_titles, degrees, declared)
    # A stored synth from the software-only suggester carries software and
    # IT-support titles for an electrical graduate. Folded into the search it
    # did worse than add noise: ONE software title flips
    # `canonical_search_titles` onto its technical branch, which never emits
    # the discipline's own role names - "Electrical Engineer" disappeared.
    stale = (stored.get("suggestions") or {}).get("workday_titles") or []
    off = off_domain_titles(list(synth) + list(stale) + list(_ALWAYS_MATCHABLE), plan)
    off_keys = {t.lower() for t in off}
    synth = [t for t in synth if t.lower() not in off_keys]
    if plan.get("discipline") == "medical_coding":
        # A generated generic analyst keyword must not replace the occupation.
        match = list(dict.fromkeys(declared + plan["titles"]))[:TITLE_CAP]
    else:
        match = match_titles_for(user_email, resume_titles + synth, degrees=degrees)
    if plan.get("discipline") and plan["discipline"] != "medical_coding":
        # A discipline search keeps NO software / IT title, the software floor
        # included: one of them adds its whole family to retrieval
        # (`inventory_feed._role_families`), which is how an electrical user's
        # board filled with software roles. Their own discipline's postings are
        # retrieved through the discipline's family whatever the title says.
        from services import fit_score

        plan_keys = {t.lower() for t in plan.get("titles") or []}
        kept = [t for t in match if t.lower() in plan_keys or not (
            fit_score.classify_role(t) in _OFF_DISCIPLINE_FAMILIES
            and not _PHYSICAL_QUALIFIER.search(t))]
        off = sorted(set(off) | (set(match) - set(kept)), key=str.lower)
        match = kept
    for title in plan.get("titles") or []:
        if len(match) >= TITLE_CAP:
            break
        if title.lower() not in {m.lower() for m in match}:
            match.append(title)
    return {
        "fingerprint": fp,
        "resume_titles": resume_titles,
        "synth_titles": synth,
        # The list a caller should actually SEARCH with. `resume_titles` are
        # titles the candidate has HELD (internships included) and
        # `synth_titles` are keyword strings; neither matches live postings.
        # See `canonical_search_titles`.
        "match_titles": match,
        # Titles a client must drop from a SAVED chip set for this user: they
        # are a different occupation (see `domain_title_plan`). Exact titles,
        # so a client can remove them without classifying anything itself.
        "off_domain_titles": off,
        "discipline": plan.get("discipline"),
    }


def _declared_targets(user_email: str) -> List[str]:
    try:
        from services import fit_score

        return list(fit_score.load_target_roles(user_email) or [])
    except Exception:
        logger.debug("title_seed: target roles unavailable for %s", user_email)
        return []


def match_titles_for(user_email: str, titles: Sequence[Any],
                     *, degrees: Optional[Sequence[Any]] = None) -> List[str]:
    """`canonical_search_titles` with this user's own specialties, level,
    degrees and DECLARED target roles.

    The roles a user named in onboarding lead the input. They were read by the
    scorer and never by the search: a data analyst whose only held title was
    "Assistant Engineer" declared "Data Scientist" and "data analyst", and
    searched for "Assistant Engineer" and "Professional Upskilling & Career
    Break" - the second a gap on the resume, not a job.

    Degrades to the generic vocabulary on any failure rather than raising: a
    taxonomy or profile problem must cost a user precision, never their whole
    feed. The floor is `_ALWAYS_MATCHABLE`, which is never empty - so this
    can return a worse list, but never the empty one that reads to a user as
    "there are no jobs".
    """
    specialties: List[str] = []
    level: Optional[str] = None
    try:
        from services import fit_score

        declared = fit_score.load_target_roles(user_email)
        if declared:
            held = {str(t or "").strip().lower() for t in titles or []}
            titles = [t for t in declared if t.strip().lower() not in held] + list(titles or [])
        if degrees is None:
            degrees = degrees_from_assets(resume_access.list_parsed_assets(user_email))

        seen: set = set()
        best = -1
        for entry in fit_score.load_profiles_for_user(user_email) or []:
            profile = entry.get("profile") or {}
            for spec in (profile.get("tech") or {}).get("role_specialties") or []:
                if spec not in seen:
                    seen.add(spec)
                    specialties.append(str(spec))
            rank = fit_score._LEVEL_ORDER.get(str(profile.get("level") or ""), -1)
            if rank > best:
                best, level = rank, profile.get("level")
    except Exception:
        logger.exception("match_titles_for: profile lookup failed for %s", user_email)
    return canonical_search_titles(titles, specialties, level=level, degrees=degrees or ())


def _cached_suggestions(stored: Dict[str, Any], fp: str,
                        *, require_version: bool = False) -> Optional[Dict[str, Any]]:
    suggestions = stored.get("suggestions")
    if (
        stored.get("synth_fingerprint") == fp
        and isinstance(suggestions, dict)
        and (suggestions.get("workday_titles") or suggestions.get("linkedin_keyword_sets"))
        and (not require_version
             or suggestions.get("suggester_version") == TITLE_SUGGESTION_VERSION)
    ):
        return suggestions
    return None


def suggest_filters_cached(
    user_email: str,
    synthesizer: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Resume-aware filter suggestions, LLM only on fingerprint miss.

    ``synthesizer`` is injected by the jobs route (``suggest_filters``) so
    this shared module never imports the jobs-Lambda-local suggester.

    Returns ``(suggestions, from_cache)``. No parsed resume → ValueError
    (same contract as the route's 404).
    """
    assets = resume_access.list_parsed_assets(user_email)
    if not assets:
        raise ValueError("No resume found. Upload a resume to enable smart filters.")
    fp = fingerprint_assets(assets)

    with _lock_for(user_email):
        stored = load_title_seed(user_email)
        # A résumé in a physical engineering discipline must not be served a
        # bundle the software-only suggester produced; everyone else keeps
        # their cache, so this costs no LLM call outside that population.
        plan = domain_title_plan(union_titles_from_assets(assets),
                                 degrees_from_assets(assets),
                                 _declared_targets(user_email))
        hit = _cached_suggestions(stored, fp,
                                  require_version=bool(plan.get("discipline")))
        if hit is not None:
            logger.info("title_seed: cache hit fingerprint=%s user=%s", fp, user_email)
            return hit, True

        merged = merge_structured_for_titles(assets)
        if not merged:
            raise ValueError("No resume found. Upload a resume to enable smart filters.")

        if synthesizer is None:
            # Jobs Lambda only. Kept lazy so resume/auth Lambdas can import
            # public_title_seed without the domain-local suggester.
            from services.filter_suggester_service import suggest_filters as synthesizer

        suggestions = synthesizer(merged)
        resume_titles = union_titles_from_assets(assets)
        synth_titles = [
            str(t).strip()
            for t in (suggestions.get("workday_titles") or [])
            if str(t).strip()
        ][:TITLE_CAP]
        save_title_seed(user_email, {
            "fingerprint": fp,
            "resume_titles": resume_titles,
            "synth_titles": synth_titles,
            "synth_fingerprint": fp,
            "suggestions": suggestions,
        })
        logger.info(
            "title_seed: synthesized fingerprint=%s titles=%d user=%s",
            fp, len(synth_titles), user_email,
        )
        return suggestions, False
