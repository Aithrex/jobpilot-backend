"""Local presentation pass for new drafts. Never generates claims or changes scoring."""
from __future__ import annotations

import os
from datetime import date

REVISION = "tailor-quality-v2"


def enabled() -> bool:
    return os.getenv("TAILOR_QUALITY_ENABLED", "").strip().lower() in {"1", "true", "on"}


def source_evidence(resume, jd):
    """Point the writer to actual examples using the same exclusions as the scorer."""
    from services import ats_score

    job = ats_score._normalize_jd(jd)
    terms = ats_score._job_terms(job)
    target = terms["required"] or terms["preferred"]
    if not target or len(target) + len(terms["preferred"]) > 100:
        return {}
    evidence = ats_score._job_evidence(ats_score._normalize_resume(resume), job, terms, date.today())
    weak = set(evidence["dumps"] + evidence["copied"] + evidence["echoes"])
    # One original address per term, no extra copies of personal resume text.
    remaining = list(dict.fromkeys(target))
    result = {}
    for section in ("experience", "projects"):
        for i, entry in enumerate(resume.get(section) or []):
            lines = entry.get("bullets") if isinstance(entry, dict) else None
            if not isinstance(lines, list):
                continue
            for j, text in enumerate(lines):
                if not isinstance(text, str) or text.strip() in weak:
                    continue
                hits = [t for t in remaining if ats_score._match(text, t)]
                if hits:
                    result[f"{section}[{i}].bullets[{j}]"] = hits
                    remaining = [t for t in remaining if t not in hits]
                if not remaining or len(result) >= 16:
                    return result
    return result


def _compact(groups, required, preferred, resume):
    """Prefer relevant terms while keeping each category and its original ordering."""
    from services import ats_score

    if not isinstance(groups, dict) or not all(
        isinstance(v, list) and all(isinstance(s, str) for s in v) for v in groups.values()
    ):
        return groups
    if sum(map(len, groups.values())) > 250:
        return groups

    # Prefer a skill's first occurrence, but keep a heading's first item if
    # all of its skills have already appeared elsewhere.
    items, seen = [], set()
    for category, skills in groups.items():
        start = len(items)
        for skill in skills:
            key = " ".join(skill.casefold().split())
            if key not in seen:
                items.append((category, skill))
                seen.add(key)
        if skills and len(items) == start:
            items.append((category, skills[0]))
    keep, categories = set(), set()
    rest = []
    for i, (category, skill) in enumerate(items):
        first = category not in categories
        categories.add(category)
        if (len(items) <= 40 or first
                or ats_score._CERT_TERM.search(skill)
                or any(ats_score._match(skill, t) for t in required + preferred)):
            keep.add(i)
        else:
            rest.append(i)
    # Within the remaining space prefer skills demonstrated in the document.
    if rest:
        work = " ".join(str(b) for section in ("experience", "projects")
                        for entry in resume.get(section) or [] for b in entry.get("bullets") or [])
        rest.sort(key=lambda i: not ats_score._match(work, items[i][1]))
        keep.update(rest[:max(0, 40 - len(keep))])
    selected = {category: [] for category in groups}
    for i in sorted(keep):
        category, skill = items[i]
        selected[category].append(skill)
    return selected


def _lead(bullets, required, preferred, weak):
    """Promote one achievement, retaining the narrative order of all other lines."""
    from services import ats_score

    def rank(text):
        if not text.strip() or text.strip() in weak:
            return (False, False, False, False)
        must = any(ats_score._match(text, term) for term in required)
        nice = any(ats_score._match(text, term) for term in preferred)
        if not must and not nice:
            return (True, False, False, False)
        result = bool(ats_score._METRIC.search(ats_score._strip_versions(text)))
        return (True, must, result, nice)

    first = max(range(len(bullets)), key=lambda i: rank(bullets[i]))
    return [bullets[first], *bullets[:first], *bullets[first + 1:]]


def _preserved(before, after):
    if before["score"] is None or after["score"] is None or after["score"] < before["score"]:
        return False
    points = {c["key"]: c["points"] for c in after["components"]}
    if any(points[c["key"]] < c["points"] for c in before["components"]):
        return False
    return all(set(after["skills"][k]) <= set(before["skills"][k])
               for k in ("missing", "nice_to_have_missing"))


def optimize(resume, jd, *, today=None):
    """Pure draft transformation. Call before verification, never on saved user edits."""
    from copy import deepcopy
    from services import ats_score

    prefs = resume.get("tailoring_preferences") or {}
    if any(prefs.get(k) for k in ("locked_fact_ids", "omitted_fact_ids", "locked_skills",
                                  "omitted_bullet_texts", "omitted_section_ids", "omitted_sections")):
        return resume
    job = ats_score._normalize_jd(jd)
    terms = ats_score._job_terms(job)
    required, preferred = terms["required"], terms["preferred"]
    if not (required or preferred) or len(required) + len(preferred) > 100:
        return resume
    # Keep all lines visible to verification. Only promote evidence the scorer
    # can distinguish from tool lists and restatements of the posting.
    evidence = ats_score._job_evidence(ats_score._normalize_resume(resume), job, terms, today or date.today())
    weak = set(evidence["dumps"] + evidence["copied"] + evidence["echoes"])
    candidate = deepcopy(resume)
    for section in ("experience", "projects"):
        for entry in candidate.get(section) or []:
            lines = entry.get("bullets")
            if (isinstance(lines, list) and len(lines) > 1 and all(isinstance(b, str) for b in lines)
                    and not (entry.get("pinned_bullets") or entry.get("locked") or entry.get("pinned"))):
                entry["bullets"] = _lead(lines, required, preferred, weak)

    skills = resume.get("skills")
    selected = _compact(skills, required, preferred, resume)
    if selected != skills:
        trial = dict(candidate, skills=selected)
        if _preserved(ats_score.score(resume, jd, today=today), ats_score.score(trial, jd, today=today)):
            candidate = trial
    return candidate


def _export_ok(renderer, resume, candidate, jd):
    from services.pdf_ats_check import check_pdf_parseability

    def check(document):
        pdf, layout = renderer.generate_pdf(document)
        return check_pdf_parseability(pdf, document, jd, outcome=layout.outcome)

    before, after = check(resume), check(candidate)
    old, new = before["checks"], after["checks"]
    return (
        new["extraction_ok"]
        and after["pdf_parseable_score"] >= before["pdf_parseable_score"]
        and new["page_count"] <= old["page_count"]
        and new["experience_dates_parseable"] >= old["experience_dates_parseable"]
        and new["skills_keywords_found"] == new["skills_keywords_total"]
        and set(new["sections_missing"]) <= set(old["sections_missing"])
        and all(not value or new[key] for key, value in old.items() if isinstance(value, bool))
    )


def finalize_selected(resume, jd, renderer):
    """Only accept a view that survives export. Verification runs on this final order."""
    from services.content_manifest import build_manifest

    manifest = resume.get("content_manifest") or {}
    if (resume.get("content_selection") or {}).get("page_outcome") == "preservation_failed":
        return resume
    if (not renderer or not manifest or any(
        item.get("locked") or item.get("user_omitted")
        for item in manifest.get("items", {}).values()
    )):
        return resume
    candidate = optimize(resume, jd)
    if candidate == resume:
        return resume
    if candidate.get("skills") != resume.get("skills") and candidate.get("skills_layout"):
        stored = {row["label"]: row for row in candidate["skills_layout"]}
        candidate["skills_layout"] = [
            {**stored.get(label, {}), "label": label, "items": list(items)}
            for label, items in candidate["skills"].items()
        ]
    updated = build_manifest(candidate, stage="select").to_dict()
    for key, item in updated["items"].items():
        previous = manifest["items"].get(key)
        if previous:
            for field in ("status", "stage", "reason"):
                item[field] = previous[field]
    # Retain the complete source snapshot alongside the new visible item paths.
    candidate["content_manifest"] = {**manifest, "items": updated["items"]}
    if not _export_ok(renderer, resume, candidate, jd):
        return resume
    return candidate
