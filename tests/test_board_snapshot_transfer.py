"""Bound the DB transfer of large For-you tabs without changing any card."""
from datetime import datetime, timedelta, timezone
import zlib

from bson import BSON
import mongomock
import pytest

from services import board_snapshot as bs


@pytest.fixture
def mock_db(monkeypatch):
    db = mongomock.MongoClient().db
    monkeypatch.setattr(bs, "_db", lambda: db)
    return db


def _payload():
    return {"user_email": "viewer@example.test", "titles": ["Electrical Engineer"]}


def _large(n=1500):
    return {
        "total": n, "ok": True,
        "jobs": [
            {"job_id": f"site-{i % 100}:{i}", "company": f"Office {i % 100}",
             "title": f"Electrical Engineer {i}", "match_score": 46 + i % 51,
             "apply_link": f"https://example.test/openings/{i}",
             "matched_skills": ["PLC", "Relays", "Switchgear"],
             "seniority": "mid", "days_ago": i % 30,
             "fit": {"role_alignment": {"tier": "same_family"},
                     "eligibility": "eligible", "hard_constraints": []},
             "description": "Protection and control of distribution systems. " * 8}
            for i in range(n)
        ],
    }


def _save(result):
    payload = _payload()
    bs.save(payload["user_email"], "careers", bs.signature(bs.params_of(payload)),
            result, built_by="test")


def test_transfer_is_one_projected_read_and_retains_every_card(mock_db, monkeypatch):
    result = _large()
    _save(result)
    coll = mock_db[bs.SNAPSHOTS]
    original = coll.find_one({"source": "careers"})
    assert original["result"] == result  # radar and refresh evidence still read this
    transfers = []
    aggregate = coll.aggregate

    def record(*args, **kwargs):
        batch = list(aggregate(*args, **kwargs))
        transfers.append(sum(len(BSON.encode(doc)) for doc in batch))
        return batch

    monkeypatch.setattr(coll, "aggregate", record)
    assert bs.load(_payload())["sources"]["careers"] == result
    raw_bytes = len(BSON.encode(result))
    assert len(transfers) == 1
    print(f"1,500-card tab, original BSON {raw_bytes} bytes, projected BSON {transfers[0]} bytes")
    assert transfers[0] < raw_bytes // 4


def test_legacy_writer_does_not_resurrect_previous_cards(mock_db):
    _save(_large())
    coll = mock_db[bs.SNAPSHOTS]
    newer = {"jobs": [{"job_id": "new"}]}
    coll.update_one({"source": "careers"}, {"$set": {
        "result": newer, "built_at": datetime.now(timezone.utc) + timedelta(seconds=2)}})
    assert bs.load(_payload())["sources"]["careers"] == newer
    _save({"jobs": []})
    assert bs.load(_payload())["sources"]["careers"] == {"jobs": []}
    assert not coll.find_one({"source": "careers"}).get("packed")


def test_missing_packed_bytes_use_original_document(mock_db):
    result = _large()
    _save(result)
    coll = mock_db[bs.SNAPSHOTS]
    coll.update_one({"source": "careers"}, {"$unset": {"packed.data": ""}})
    assert bs.load(_payload())["sources"]["careers"] == result


def test_packed_tab_honors_score_version_and_original_bson_types(mock_db):
    result = _large()
    result["checked_at"] = datetime.now(timezone.utc)
    _save(result)
    coll = mock_db[bs.SNAPSHOTS]
    doc = coll.find_one({"source": "careers"})
    assert doc["packed"]["data"]
    assert bs.load(_payload())["sources"]["careers"] == doc["result"]
    coll.update_one({"source": "careers"}, {"$set": {"score_version": "obsolete"}})
    assert not bs.load(_payload())["available"]


@pytest.mark.parametrize("corrupt", [b"broken", zlib.compress(b"bad BSON")])
def test_bad_replica_preserves_current_result_and_scope(mock_db, corrupt):
    result = _large()
    _save(result)
    coll = mock_db[bs.SNAPSHOTS]
    coll.update_one({"source": "careers"}, {"$set": {"packed.data": corrupt}})
    assert bs.load(_payload())["sources"]["careers"] == result
    assert not bs.load(dict(_payload(), titles=["Other"]))["available"]
    assert not bs.load(dict(_payload(), user_email="other@example.test"))["available"]


def test_bounds_for_an_oversized_tab(mock_db, monkeypatch):
    monkeypatch.setattr(bs, "_PACK_LIMIT", 256_000)
    with pytest.raises(ValueError):
        bs._unpack(zlib.compress(b"x" * 500_000))
    result = _large()
    _save(result)
    assert not mock_db[bs.SNAPSHOTS].find_one({"source": "careers"}).get("packed")
    assert bs.load(_payload())["sources"]["careers"] == result
