"""Offline checks of exact employer-linked routes used by the production crawler."""
import pytest

from services import job_ingest_worker as worker
from services.workday_tenant_catalog import WORKDAY_TENANT_CATALOG


@pytest.mark.parametrize("tenant,pod,site", [
    ("merceruniversity", "wd1", "external"),
    ("r1rcm", "wd1", "R1RCM"),
    ("kodiakgas", "wd12", "KodiakGasCareers"),
])
def test_specialist_workday_boards_keep_official_site_case(tenant, pod, site):
    # Duplicate tenant entries otherwise silently mask one another at load.
    assert sum(r["tenant"] == tenant for r in WORKDAY_TENANT_CATALOG) == 1
    members = [m for m in worker._load_workday_members() if m["tenant"] == tenant]
    assert [(m["wd_host"], m["site"]) for m in members] == [(pod, site)]


@pytest.mark.parametrize("ats,tenant", [
    ("greenhouse", "criticalfacilitygroup"),
    ("greenhouse", "hanwhaenergyusa"),
    ("smartrecruiters", "coffmanengineersinc"),
    ("smartrecruiters", "keenfinity"),
    ("smartrecruiters", "valleymedicalcenterclinics"),
    ("greenhouse", "altevarcm"),
    ("lever", "enablecomp"),
    ("ashby", "alivia-analytics"),
])
def test_specialist_boards_resolve_to_verified_public_routes(ats, tenant):
    rows = worker._load_career_members()
    boards = [m for m in rows if worker._identity_of(m) == (ats, tenant, "")]
    assert [worker._endpoint_from_member(m).tenant for m in boards] == [tenant]
