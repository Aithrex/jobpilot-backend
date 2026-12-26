"""Inventory index parity with real Mongo queries executed on mongomock."""
from datetime import datetime, timedelta, timezone

import pytest
from services import job_inventory_service as inv
from services import incremental_inventory as idx

NOW = datetime(2026, 12, 26, 4, tzinfo=timezone.utc)


class Changes:
    alive = True
    resume_token = {"token": 1}
    stalled = False

    def __init__(self):
        self.pending = []
        self.resumed = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def watch(self, *args, **kwargs):
        self.resumed.append(kwargs.get("resume_after"))
        return self

    def try_next(self):
        if self.stalled:
            return None
        if not self.pending:
            self.resume_token = {"token": self.resume_token["token"] + 1}
            return None
        item = self.pending.pop(0)
        if isinstance(item, Exception):
            raise item
        self.resume_token = {"token": self.resume_token["token"] + 1}
        return {"operationType": item[0], "documentKey": {"_id": item[1]}}


@pytest.fixture
def source(mock_db, monkeypatch):
    coll = mock_db.job_postings
    coll.delete_many({})
    events = Changes()
    for i in range(1, 10):
        coll.insert_one(dict(_id=i, job_id=str(i), title_raw="Data Engineer", status="active",
                             source="career-pages", tenant="firm", cost_class="free",
                             requirements={"required_skills": ["SQL"]},
                             posted_at=NOW - timedelta(days=i) if i < 8 else None,
                             first_seen_at=NOW - timedelta(days=i - 7),
                             posted_at_confidence="exact" if i < 8 else "unknown"))
    index = idx.InventoryIndex()
    monkeypatch.setattr(coll, "watch", events.watch)
    monkeypatch.setattr(inv, "_postings", lambda: coll)
    return coll, index, events


def scan(view=None, **kw):
    return inv.find_active_fresh(now=kw.pop("now", NOW), limit=kw.pop("limit", 5),
                                 source="career-pages", include_undated=True,
                                 inventory_view=view, **kw)


def test_reuse_no_new_query_and_no_mutation(source, monkeypatch):
    coll, index, events = source
    expected = scan()
    assert len(expected) == 6
    old = index.begin(coll)
    rows = scan(old)
    assert rows == expected
    rows[0]["requirements"]["required_skills"].clear()
    last = events.resume_token
    view = index.begin(coll)
    assert events.resumed[-1] == last
    monkeypatch.setattr(coll, "find", lambda *a, **kw: pytest.fail("unnecessary read"))
    assert scan(view, now=NOW + timedelta(minutes=1)) == expected


def test_incremental_read_updates_and_preserves_budgets(source):
    coll, index, events = source
    assert scan(index.begin(coll)) == scan()
    coll.update_one({"_id": 2}, {"$set": {"requirements.required_skills": ["Python"]}})
    coll.update_one({"_id": 3}, {"$set": {"status": "closed"}})
    coll.delete_one({"_id": 8})
    coll.insert_one(dict(coll.find_one({"_id": 1}), _id=11, job_id="new", posted_at=NOW))
    events.pending.extend([("update", 2), ("update", 3), ("delete", 8), ("insert", 11)])
    view = index.begin(coll)
    got = scan(view)
    assert got == scan()
    assert [d["job_id"] for d in got] == ["new", "1", "2", "4", "5", "9"]
    assert got[2]["requirements"]["required_skills"] == ["Python"]
    coll.update_one({"_id": 3}, {"$set": {"status": "active"}})
    events.pending.append(("update", 3))
    assert scan(index.begin(coll)) == scan()
    assert scan(index.begin(coll), now=NOW + timedelta(days=5)) == scan(now=NOW + timedelta(days=5))


def test_empty_regex_and_newly_matching_row(source):
    coll, index, events = source
    opts = {"title_pattern": "accountant"}
    assert scan(index.begin(coll), **opts) == []
    coll.update_one({"_id": 1}, {"$set": {"title_raw": "Accountant"}})
    events.pending.append(("update", 1))
    assert scan(index.begin(coll), **opts) == scan(**opts) != []


@pytest.mark.parametrize("failure", [("invalidate", None), RuntimeError("lost history")])
def test_history_loss_cannot_serve_old_cards(source, failure):
    coll, index, events = source
    previous = index.begin(coll)
    assert scan(previous) == scan()
    coll.delete_one({"_id": 1})
    events.pending.append(failure)
    assert index.begin(coll) is None
    assert scan(previous) == scan()
    assert index.begin(coll) is not None
    assert events.resumed[-1] is None


def test_unrelated_changes_only_read_delta_ids(source, monkeypatch):
    coll, index, events = source
    opts = {"title_pattern": "Engineer"}
    expected = scan(index.begin(coll), **opts)
    coll.insert_one(dict(coll.find_one({"_id": 1}), _id=901, job_id="outside",
                         title_raw="Sales Manager"))
    events.pending.append(("insert", 901))
    real_find = coll.find
    queries = []

    def observe(criteria, *args, **kw):
        queries.append(criteria)
        return real_find(criteria, *args, **kw)

    monkeypatch.setattr(coll, "find", observe)
    assert scan(index.begin(coll), **opts) == expected
    assert queries and all({"_id": {"$in": [901]}} in q.get("$and", []) for q in queries)


def test_newest_candidate_can_displace_full_slice(source):
    coll, index, events = source
    opts = {"title_pattern": "Engineer"}
    before = scan(index.begin(coll), **opts)
    coll.insert_one(dict(coll.find_one({"_id": 1}), _id=32, job_id="new", posted_at=NOW))
    events.pending.append(("insert", 32))
    assert scan(index.begin(coll), **opts) == scan(**opts) != before


def test_no_progress_after_resume_never_reuses_stale_results(source):
    coll, index, events = source
    assert scan(index.begin(coll)) == scan()
    coll.delete_one({"_id": 1})
    events.pending.append(("delete", 1))
    events.stalled = True
    assert scan(index.begin(coll)) == scan()
    events.stalled = False
    assert scan(index.begin(coll)) == scan()


@pytest.mark.parametrize("filters", [{"duty_families": ["software_engineering"]},
                                     {"role_specialties": ["backend"]}])
def test_multikey_ties_keep_original_projection(source, filters, monkeypatch):
    coll, index, events = source
    coll.update_many({}, {"$set": {"requirements.duty_families": ["software_engineering"],
                                    "tech.role_specialties": ["backend"], "posted_at": NOW}})
    ordered = scan(**filters)
    real_find = coll.find
    observed = []

    def observe(criteria, proj, **kw):
        observed.append(proj)
        return real_find(criteria, proj, **kw)

    monkeypatch.setattr(coll, "find", observe)
    assert scan(index.begin(coll), **filters) == ordered
    assert observed and all(p == inv._CARD_PROJECTION for p in observed)


def test_new_source_loads_each_slice_once_even_with_warm_other_source(source, monkeypatch):
    coll, index, events = source
    coll.insert_one(dict(coll.find_one({"_id": 1}), _id=100, source="workday", job_id="wd"))
    view = index.begin(coll)
    assert [r["job_id"] for r in inv.find_active_fresh(
        now=NOW, inventory_view=view, source="workday")] == ["wd"]
    expected = scan()
    original = coll.find
    projections = []

    def track(criteria, projection, **kwargs):
        projections.append(projection)
        return original(criteria, projection, **kwargs)

    monkeypatch.setattr(coll, "find", track)
    assert scan(view) == expected
    assert len(projections) == 2
    assert all(p.get("requirements") for p in projections)
    assert scan(index.begin(coll)) == expected
    assert len(projections) == 2


def test_network_timeout_falls_back_to_original_projection(source, monkeypatch):
    from pymongo.errors import NetworkTimeout
    coll, index, events = source
    assert scan(index.begin(coll)) == scan()
    coll.delete_one({"_id": 3})
    expected = scan()
    events.pending.append(NetworkTimeout("late watermark"))
    original = coll.find
    projections = []

    def track(criteria, projection, **kwargs):
        projections.append(projection)
        return original(criteria, projection, **kwargs)

    monkeypatch.setattr(coll, "find", track)
    assert scan(index.begin(coll)) == expected
    assert projections == [inv._CARD_PROJECTION, inv._CARD_PROJECTION]
    assert not index.cards and not index.windows
