"""New employer boards must be scheduled under the proven tenant exactly once."""
from collections import Counter
from datetime import datetime
from pathlib import Path
import runpy
from urllib.parse import urlsplit

from services import job_ingest_worker as worker
from services.ats_providers.base import Endpoint
from services.career_pages_catalog import CAREER_PAGES_CATALOG

ROOT = Path(__file__).resolve().parents[1]
PLAN = runpy.run_path(str(ROOT / "scripts/data/direct_employer_plan.py"))


def test_employer_expansion_has_one_link_and_schedulable_member_per_employer():
    cohort = PLAN["TOP_EMPLOYERS"].get("direct_hiring", [])
    assert {"Ironclad", "Daybreak Health", "Podium", "Array Labs", "Onebrief"} <= set(cohort)
    assert len(cohort) == len(set(cohort))

    members = worker._load_career_members() + worker._load_seed_members(worker.SOURCE_CAREER)
    by_key = {m["member_key"]: m for m in members}
    counts = Counter(m["member_key"] for m in members)
    catalog = Counter(Endpoint(vendor=r["ats"], tenant=r["slug"]).member_key
                      for r in CAREER_PAGES_CATALOG)
    keys = set()
    for name in cohort:
        entry = PLAN["TOP_EMPLOYER_PLAN"][name]
        assert entry["plan"] == "added" and entry["where"] == "career_pages_catalog"
        assert datetime.fromisoformat(entry["checked_at"].replace("Z", "+00:00")).tzinfo
        owner = urlsplit(entry["evidence_url"])
        assert owner.scheme == "https" and owner.hostname
        assert owner.hostname == entry["domain"] or owner.hostname.endswith("." + entry["domain"])
        ep = Endpoint(**entry["endpoint"])
        assert ep.vendor in {"ashby", "lever", "greenhouse"}
        assert ep.member_key not in keys, name
        keys.add(ep.member_key)
        assert counts[ep.member_key] == catalog[ep.member_key] == 1, name
        member = by_key[ep.member_key]
        assert member["display_name"] == name
        assert member["industry"] == entry["industry"]
        assert member["slug"] == ep.tenant.lower()
        assert member["source"] == worker.SOURCE_CAREER
