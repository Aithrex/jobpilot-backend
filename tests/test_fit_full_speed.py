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


def test_board_reuse_requires_all_inputs_and_isolates_copies(monkeypatch):
    from services import inventory_feed as feed
    original = fs._score_prepared
    calls = []

    def tracked(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(fs, "_score_prepared", tracked)
    prof = fs.build_resume_profile({"experience": [{"title": "Data Engineer"}]})
    entries = [{"resume_id": name, "profile": prof} for name in ("first", "second")]
    req = fs.extract_requirements("SQL and Python required.", "Data Engineer")

    def run(account="reuse@example.com", **changes):
        row = dict(title="Data Engineer", location="US", _requirements=req)
        row.update(changes)
        feed._score_rows([row], account, [], None, {"_profiles": entries})
        return row

    first = run()
    assert run() == first
    first["fit"]["components"].clear()
    assert run()["fit"]["components"]
    assert len(calls) == 2
    assert run("other@example.com")["matched_resume"]["resume_id"] == "first"
    run(location="CA")
    run(title="Data Scientist")
    run(_requirements=dict(req, required_years=12))
    entries.reverse()
    assert run()["matched_resume"]["resume_id"] == "second"
    entries[0]["filename"] = "changed.pdf"
    assert run()["matched_resume"]["filename"] == "changed.pdf"
    prof["years"] = 21
    run()
    monkeypatch.setattr(fs, "FIT_SCORE_VERSION", "changed")
    run()
    assert len(calls) == 18


def test_board_retries_after_a_partial_resume_score(monkeypatch):
    from services import inventory_feed as feed
    original = fs._score_prepared
    calls = []

    def intermittent(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("temporary failure")
        return original(*args, **kwargs)

    monkeypatch.setattr(fs, "_score_prepared", intermittent)
    prof = fs.build_resume_profile({"experience": [{"title": "Data Engineer"}]})
    entries = [{"resume_id": name, "profile": prof} for name in ("a", "b")]
    for expected in ("b", "a", "a"):
        row = {"title": "Data Engineer"}
        feed._score_rows([row], "partial@example.com", [], None, {"_profiles": entries})
        assert row["matched_resume"]["resume_id"] == expected
    assert len(calls) == 4


def test_board_reuse_has_a_memory_limit_and_explicit_invalidation(monkeypatch):
    fs.reset_profiles_cache()
    monkeypatch.setattr(fs, "_BOARD_SCORE_LIMIT", 1)
    fs._board_score_write(b"key", {"score": 10})
    assert not fs._BOARD_SCORES and fs._BOARD_SCORE_BYTES == 0
    monkeypatch.setattr(fs, "_BOARD_SCORE_LIMIT", 1024)
    fs._board_score_write(b"key", {"score": 10})
    assert fs._BOARD_SCORE_BYTES > 0
    fs.reset_profiles_cache()
    assert not fs._BOARD_SCORES and fs._BOARD_SCORE_BYTES == 0
