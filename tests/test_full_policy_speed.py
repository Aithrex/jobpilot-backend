"""Regression coverage for full-batch policy and look-alike evaluation."""
import copy
from datetime import datetime, timezone

from services import employer_policy as ep, inventory_feed as feed
from services import job_inventory_service as inv

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def _batch(n):
    for i in range(n):
        tenant = f"company{i%128}"
        name = f"Company {i%128}"
        title = f"Senior Software Engineer {i%12}"
        url = f"https://boards.greenhouse.io/{tenant}/jobs/{i}"
        location = ["Austin, TX, USA","United States","Mountain View, CA; Austin, TX, USA",
                    "Remote", "Bengaluru, India", "London, England, UK"][i%6]
        yield dict(job_id=str(i), canonical_employer_id=f"emp_{i%128:012d}", company=name,
                   employer_name=name, title_raw=title, title=title, ats="greenhouse", tenant=tenant,
                   dedupe_group_id=f"g{i}", canonical_url=url, url=url, location=location,
                   last_verified_at=NOW, status="active", posting_signals=[])


def test_alike_hints_normalize_repeated_places_only_for_repeated_roles(monkeypatch):
    # Singletons cannot be look-alikes. Distinct identities with equal normalized
    # city strings still point to the first card, never a collapsed variant.
    rows = [
        dict(job_id="a", company="Acme", title="Engineer", location="Austin, TX"),
        dict(job_id="b", company="Acme", title="Engineer", location="austin, tx"),
        dict(job_id="c", company="Acme", title="Engineer", location=" Austin, TX "),
        dict(job_id="d", company="Acme", title="Engineer", location="Atlanta, GA"),
        dict(job_id="e", company="Beta", title="Engineer", location="Toronto, ON"),
        dict(job_id="f", company="Beta", title="Director", location="Phoenix, AZ"),
    ]
    original = inv.normalize_location
    calls = []

    def count(loc):
        calls.append(loc)
        return original(loc)

    monkeypatch.setattr(inv, "normalize_location", count)
    result = feed._dedupe(rows)
    assert [r["job_id"] for r in result] == list("abcdef")
    assert [r.get("possible_duplicate_of") for r in result] == [None, "a", "a", None, None, None]
    assert calls == ["Austin, TX", "austin, tx", "Atlanta, GA"]


def test_dedupe_matches_single_key_comparisons_with_different_evidence():
    rows = list(_batch(500))
    rows.extend([
        dict(row, job_id="extra" + row["job_id"], dedupe_group_id="extra" + row["dedupe_group_id"],
             title=row["title"]+" (Remote)")
        for row in rows[:50]
    ])
    first, expected = {}, {}
    for row in rows:
        key = feed.look_alike_key_of(row)
        lead = first.setdefault(key, row["job_id"])
        if lead != row["job_id"]:
            expected[row["job_id"]] = lead
    result = feed._dedupe(rows)
    assert result == rows
    assert {r["job_id"]: r["possible_duplicate_of"] for r in rows if "possible_duplicate_of" in r} == expected


def test_recognition_only_for_relevant_names_in_each_batch(monkeypatch):
    from services import employer_business_model as ebm
    calls = []
    original = ebm.is_recognized

    def count(name):
        calls.append(name)
        return original(name)

    monkeypatch.setattr(ebm, "is_recognized", count)
    rows = []
    for i, (kind, name) in enumerate([("direct", "Plain"), ("staffing", "Small"),
                                     ("staffing", "Small"), ("consultancy", "Deloitte")]):
        rows.append(dict(job_id=str(i), _employer_profile={"version": ebm.EBM_VERSION, "kind": kind},
                         employer_name=name, company=name, title="Engineer"))
    for _ in range(2):
        kept, block = ep.apply(copy.deepcopy(rows), now=NOW)
        assert [r["job_id"] for r in kept] == ["0", "3"]
        assert block["excluded_counts"]["staffing"] == 2
    assert calls == ["Small", "Deloitte"] * 2


def test_host_classification_reused_without_reusing_a_postings_url_warnings(monkeypatch):
    from services import job_legitimacy_service as jl
    jl._vendor_of_parsed_host.cache_clear()
    host = "test-batch-location.myworkdayjobs.com"
    original = jl._host_matches
    checks = []

    def count(h, domain):
        if h == host and domain == "myworkdayjobs.com":
            checks.append(domain)
        return original(h, domain)

    monkeypatch.setattr(jl, "_host_matches", count)
    urls = [f"https://{host}/jobs/a", f"https://{host}/jobs/b",
            f"https://fake.example@{host}/jobs/c", f"https://{host}.attacker.example/jobs/d"]
    cards = [dict(url=u) for u in urls]
    monkeypatch.setattr(ep, "_TRUST_RESOLVED", False)
    ep.apply(cards, now=NOW, resolve=False)
    codes = [[w["code"] for w in r["trust"]["warnings"]] for r in cards]
    assert codes == [[], [], [jl.W_DECEPTIVE_URL], [jl.W_IMPERSONATED_HOST]]
    assert checks == ["myworkdayjobs.com"]


def test_recognition_preserves_alternate_names_and_placement_gate():
    estimates = {}
    rows = [
        dict(employer_name="Unknown", company="Small", employer_profile={"kind": "unknown"},
             posting_profile={"relationship": "named_client"}),
        dict(employer_name="Unknown", company="Small", employer_display_name="Deloitte",
             employer_profile={"kind": "unknown"}, posting_profile={"relationship": "named_client"}),
        dict(employer_name="Unknown", company="Small", employer_profile={"kind": "consultancy"},
             posting_profile={"relationship": "undisclosed_client"}),
    ]
    for strict in (False, True):
        reasons = [ep.reasons_for(row, ep.DEFAULT_EXCLUDE, strict=strict, recognition=estimates)
                   for row in rows]
        assert reasons == [["client_placement"], ["client_placement"] if strict else [],
                           ["consultancy", "client_placement"]]


def test_repeated_titles_reuse_static_rules_but_not_job_evidence(monkeypatch):
    from services import posting_profile as pp
    calls = []
    original = pp.signals_from_text

    def run(title, text=""):
        calls.append((title, text))
        return original(title, text)

    monkeypatch.setattr(pp, "signals_from_text", run)
    title = "Example Systems Engineer 9178"
    row = {"title_raw": title}
    first = pp.row_signals(row)
    first.append("tamper")
    assert pp.row_signals(dict(row, posting_signals=["task_work"])) == ["task_work"]
    assert len(calls) == 1
    assert "c2c" in pp.row_signals(dict(row, description="C2C contract"))
    assert calls[-1][1] == "C2C contract"
