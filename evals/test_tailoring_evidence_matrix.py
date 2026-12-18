"""Offline replay of the deterministic final edit, independent of generation.

Run with pytest -s to see paired ATS and first-bullet metrics for each split.
The opening-bullet metric measures visibility, not human recall.
"""

from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date
from statistics import mean

import pytest

from services import resume_tailor
from services.artifact_assessment import extract_docx_ordered
from services.ats_score import score
from services.content_manifest import build_manifest
from services.pdf_ats_check import check_pdf_parseability, extract_pdf_text
from services.resume_renderer import ResumeRenderer
from services.tailor_quality import finalize_selected, optimize
from tests.fixtures.tailoring_evidence_matrix import CASES, PROFILES, example

TODAY = date(2026, 12, 18)


def test_matrix_split_is_by_profile():
    train = {p.title for p, _ in CASES if not p.held_out}
    held = {p.title for p, _ in CASES if p.held_out}
    assert not train & held
    assert len(train) == 2 * len(held)
    assert len(set(CASES)) == len(CASES) >= 60


def _check_boundaries(before, after):
    for key in ("contact", "certifications", "education", "tailoring_preferences"):
        assert after.get(key) == before.get(key)
    assert after.get("summary") == before.get("summary")
    assert after["skills"].keys() == before["skills"].keys()
    for section in ("experience", "projects"):
        for role, revised in zip(before[section], after[section], strict=True):
            for key in ("title", "company", "name", "dates"):
                assert revised.get(key) == role.get(key)
            assert Counter(revised["bullets"]) == Counter(role["bullets"])
    for group, values in after["skills"].items():
        assert set(values) <= set(before["skills"][group])


@pytest.mark.parametrize("held_out", [False, True], ids=["development", "held-out"])
def test_offline_quality_matrix(held_out):
    pairs = []
    openings = []
    by_profile = defaultdict(list)
    for profile, scenario in CASES:
        if profile.held_out != held_out:
            continue
        label = (profile.title, scenario)
        resume, jd = example(profile, scenario)
        original = deepcopy((resume, jd))
        revised = optimize(resume, jd, today=TODAY)
        assert (resume, jd) == original, label
        assert optimize(*deepcopy(original), today=TODAY) == revised, label
        _check_boundaries(resume, revised)

        before = score(resume, jd, today=TODAY)
        after = score(revised, jd, today=TODAY)
        if scenario == "thin":
            assert after["score"] is before["score"] is None, label
            continue
        assert after["score"] >= before["score"], label
        points = {c["key"]: c["points"] for c in after["components"]}
        for component in before["components"]:
            assert points[component["key"]] >= component["points"], label
        for field in ("missing", "nice_to_have_missing"):
            assert set(after["skills"][field]) <= set(before["skills"][field]), label
        pairs.append((before["score"], after["score"]))
        by_profile[profile.title].append(pairs[-1])
        if scenario == "direct":
            assert profile.listed in revised["skills"]["Tools"], label
            openings.append(tuple(
                profile.evidence == (r["experience"] or r["projects"])[0]["bullets"][0]
                for r in (resume, revised)
            ))
    assert len(pairs) == 4 * len(openings)
    assert all(b and not a for a, b in openings)
    assert any(b > a for a, b in pairs)
    for title, results in by_profile.items():
        print(title, "mean ATS", [round(mean(xs), 2) for xs in zip(*results)])
    print("held_out", held_out, "scored", len(pairs),
          "mean ATS", [round(mean(xs), 2) for xs in zip(*pairs)],
          "direct evidence first", [sum(xs) for xs in zip(*openings)], "/", len(openings))


@pytest.mark.parametrize("pages", [1, 2])
def test_optimized_resume_roundtrip(pages):
    resume, jd = example(PROFILES[0], "direct")
    if pages == 2:
        resume["tailoring_preferences"] = {"page_length": "two"}
        for index in range(8):
            resume["experience"].append({
                "title": "Engineer", "company": f"Fixture Labs {index}",
                "dates": f"Jan {2019 - index} - Dec {2019 - index}",
                "bullets": [
                    f"Repaired the regional ledger import for division {index} after a billing system migration.",
                    f"Created an alert for missing transaction codes on processor {index} and documented recovery steps.",
                    f"Built a Python tool to identify duplicate records across {index + 2} invoice queues.",
                ],
            })
    renderer = ResumeRenderer()
    if pages == 1:
        resume["content_manifest"] = build_manifest(resume, stage="select").to_dict()
        revised = finalize_selected(resume, jd, renderer)
        assert revised["content_manifest"]["source_snapshot"] == resume["content_manifest"]["source_snapshot"]
        assert revised["experience"][0]["bullets"][0] == PROFILES[0].evidence
        assert sum(map(len, revised["skills"].values())) == 40
    else:
        revised = optimize(resume, jd, today=TODAY)
    pdf, _ = renderer.generate_pdf(revised)
    pdf_text, count = extract_pdf_text(pdf)
    assert count == pages
    report = check_pdf_parseability(pdf, revised)
    checks = report["checks"]
    assert checks["extraction_ok"] and checks["no_glyph_corruption"]
    assert not checks["sections_missing"]
    assert checks["skills_keywords_found"] == checks["skills_keywords_total"] > 0
    assert checks["experience_dates_parseable"] == len(revised["experience"])
    assert report["pdf_parseable_score"] >= 90
    print("pages", count, "PDF extraction", report["pdf_parseable_score"])
    docx_text = extract_docx_ordered(renderer.generate_docx(revised)).raw_text
    for text in (pdf_text, docx_text):
        extracted = " ".join(text.lower().split())
        assert extracted.index("alex@example.com") < extracted.index("example north")
        assert "jan 2024" in extracted
        assert "redis" in extracted
        assert "example university" in extracted
        position = 0
        for role in revised["experience"]:
            position = extracted.index(role["company"].lower(), position)
            for bullet in role["bullets"]:
                position = extracted.index(bullet.lower(), position)


@pytest.fixture
def writer(monkeypatch):
    monkeypatch.setenv("TAILOR_QUALITY_ENABLED", "1")
    monkeypatch.setenv("EVIDENCE_TAILORING_ENABLED", "false")
    monkeypatch.setattr(resume_tailor, "QUALITY_REFLECTION_GATE", False)
    monkeypatch.setattr(resume_tailor, "USE_ATS_MARKET_SIGNALS", False)
    monkeypatch.setattr(resume_tailor, "SKILLS_CATEGORIZER", False)
    monkeypatch.setattr(resume_tailor.ResumeTailor, "_build_match_gaps", lambda *a, **kw: {})
    return resume_tailor.ResumeTailor()


def test_locked_edit_survives_regeneration(writer, monkeypatch):
    source, jd = example(PROFILES[1], "direct")
    response = deepcopy(source)
    response["summary"] = "Discard this suggestion."
    monkeypatch.setattr("services.claude_client.claude_json", lambda **kwargs: deepcopy(response))
    first = writer.tailor(source, jd, preferences={"summary_locked": True})
    assert first["summary"] == source["summary"]
    first["summary"] = "Frontend engineer maintaining the checkout experience."
    next_draft = writer.regenerate(source, first, jd, "Emphasize React.")
    assert next_draft["summary"] == first["summary"]
    assert next_draft["tailoring_preferences"]["summary_locked"] is True
    assert next_draft["experience"][0]["company"] == source["experience"][0]["company"]


def test_incomplete_writer_output_is_rejected(writer, monkeypatch):
    source, jd = example(PROFILES[1], "direct")
    monkeypatch.setattr("services.claude_client.claude_json", lambda **kwargs: {"skills": source["skills"]})
    with pytest.raises(ValueError, match="(?i)cut off|incomplete"):
        writer.tailor(source, jd)
