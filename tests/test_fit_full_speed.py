"""Full-board hot paths must preserve ordering and scoring evidence."""
import html
import re

import pytest

from services import fit_score as fs, tech_taxonomy as tx


def _reference_spans(blob):
    out = []
    for family, specialty, pattern in tx._SPEC_PATTERNS:
        hit = pattern.search(blob)
        if hit:
            out.append((family, specialty, hit[0], hit.start(), hit.end()))
    return out


def test_specialty_index_preserves_all_rule_hits_and_order():
    # Include nested, cross-listed, plural, stack, and punctuation cases.
    for sample in ["Senior C++ developer, machine learning infrastructure",
                   "C# applications engineer", "Azure/Java Solutions Architect",
                   "Préposé à l'entretien", "Data engineers / front-end developers",
                   "Embedded Engineer and analog/mixed-signal designer",
                   "senior engineer leads multiple teams. " * 25] + tx.title_phrases():
        blob = tx._norm(sample)
        assert tx._specialty_spans(blob) == _reference_spans(blob), blob


def test_normalization_fast_path_keeps_unicode_and_section_boundaries():
    for original in [" SQL \t Data   Engineer\n\n\nTest", "Software/Cloud Engineer",
                     "Étude — “C++”", "AWS&nbsp;Cloud", "A <br> B", "A&#8211;B"]:
        s = fs._TAG_RE.sub("\n", html.unescape(original))
        ref = s.translate(fs._DASHES).translate(fs._QUOTES).lower()
        assert fs._norm(original) == re.sub(r"\n{2,}", "\n", re.sub(r"[ \t\r\f\v]+", " ", ref))


@pytest.mark.parametrize('title', ['Junior Data Engineer - Fabric Platform', 'Unclassified team XYZ'])
def test_public_family_read_once_per_posting_across_resumes(monkeypatch, title):
    req = fs.extract_requirements("SQL, Azure and Python required.", title)
    prof = fs.build_resume_profile({"experience": [{"title": "Data Engineer"}]})
    entries = [{"resume_id": name, "profile": prof} for name in ("first", "second")]
    calls = []
    original = fs.effective_role_family

    def traced(*args, **kwargs):
        calls.append(args[1])
        return original(*args, **kwargs)

    monkeypatch.setattr(fs, "effective_role_family", traced)
    result = fs.score_one_best(entries, title=title,
                               job={"requirements": req, "_inventory": True})
    assert result["matched_resume"]["resume_id"] == "first"
    assert result["evidence"]["job_role_family"] == original(req, title)
    assert calls == [title]


def test_role_evidence_matches_unindexed_reader(monkeypatch):
    entries = [
        {"resume_id": str(i), "profile": fs.build_resume_profile({
            "experience": [{"title": title, "bullets": ["Built tools in Python and SQL."]}],
            "skills": {"languages": ["Python", "Java"]},
        })} for i, title in enumerate(("Developer", "Data Engineer"))
    ]
    samples = [
        ("Data science intern", "Preferred 2 years of Python and Java experience."),
        ("C++ engineer", "Required: C++, Linux, and SystemVerilog."),
        ("Principal Engineer, Data-warehouse", "5 years with ETL, Spark, and SQL."),
        ("Engineering technician", "Experience building embedded medical devices."),
        ("Registered Nurse", "Requires RN license and patient care experience."),
        ("Client support", "SQL, Azure and Tableau required."),
    ]

    def compare():
        return [fs.score_one_best(entries, title=title, job={
            "requirements": fs.extract_requirements(description, title),
            "_inventory": True,
        }) for title, description in samples]

    fs._inventory_occupation.cache_clear()
    actual = compare()
    fs._inventory_occupation.cache_clear()
    with monkeypatch.context() as patch:
        patch.setattr(tx, "_specialty_spans", _reference_spans)
        expected = compare()
    fs._inventory_occupation.cache_clear()
    assert all(actual)
    assert actual == expected
