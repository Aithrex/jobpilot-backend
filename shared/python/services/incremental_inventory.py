"""Process-local index for complete personalized inventory reads.

Mongo owns membership, date ties, ordering, and each slice's independent limit.
A Mongo change stream advances the index once per source build. The index never
accepts a time-only watermark: closures, deletes and in-place edits matter.
Losing a resume point, excessive churn or an unsupported database falls back
to the ordinary find. No database writes or resident background threads.
"""
from __future__ import annotations

import logging
import os
import threading
from collections import OrderedDict

import pymongo
from bson import BSON
from pymongo.collection import Collection

logger = logging.getLogger(__name__)
_MAX_BYTES = 64 * 1024 * 1024
_MAX_WINDOWS = 96
_MAX_EVENTS = 50000
_MAX_IDS = 120000
_PIPELINE = [{"$project": {"operationType": 1, "documentKey._id": 1}}]


class InventoryIndex:
    def __init__(self):
        self.lock = threading.Lock()
        self.epoch = 0
        self._reset()

    def _reset(self):
        self.epoch += 1
        self.collection = self.token = None
        self.cards = OrderedDict()
        self.windows = OrderedDict()
        self.changed = {}
        self.size = self.ids = 0

    def _remove(self, key):
        self.size -= len(self.cards.pop(key, b""))

    def begin(self, collection):
        # One short-lived cursor per board source. Reopen from the last
        # post-batch token, including when no changes had been returned.
        with self.lock:
            if self.collection != collection:
                self._reset()
                self.collection = collection
            try:
                options = {"resume_after": self.token} if self.token else {}
                with pymongo.timeout(1.5), collection.watch(
                        _PIPELINE, max_await_time_ms=25, batch_size=2048, **options) as events:
                    previous = self.token
                    for count in range(_MAX_EVENTS + 1):
                        event = events.try_next()
                        if event is None and previous and events.resume_token == previous:
                            # A transparent reconnect can return None without
                            # a getMore. Require a fresh server watermark.
                            event = events.try_next()
                            if event is None and events.resume_token == previous:
                                if count:
                                    self._reset()
                                return None
                        if event is None:
                            if not events.alive or not events.resume_token:
                                raise ValueError("missing inventory watermark")
                            self.token = events.resume_token
                            if count:
                                self.epoch += 1
                                if len(self.changed) > 5000:
                                    self.changed.clear()
                                    self.windows.clear()
                                    self.ids = 0
                            return InventoryView(self, self.epoch, collection)
                        if event["operationType"] not in ("insert", "update", "replace", "delete"):
                            raise ValueError("inventory invalidated")
                        previous = events.resume_token
                        doc_id = event["documentKey"]["_id"]
                        self._remove(doc_id)
                        self.changed[doc_id] = self.epoch + 1
                    raise ValueError("inventory replay limit")
            except Exception as exc:
                self._reset()
                logger.warning("inventory index reset reason=%s", type(exc).__name__)
                return None


class InventoryView:
    def __init__(self, index, epoch, collection):
        self.index, self.epoch, self.collection = index, epoch, collection

    def read(self, query, projection, order, limit, options):
        """Hydrate the current ordered membership, fetching only missing cards."""
        index = self.index
        # Normalize time to Mongo millisecond precision, independent of tzinfo.
        shape = BSON.encode(query).decode()
        cutoff = shape[order].pop("$gte")
        key = (BSON.encode(shape), order, limit)
        coll = self.collection
        packed = None
        with index.lock:
            if self.epoch != index.epoch:
                return None
            window = index.windows.get(key)
            if window:
                previous, earliest, ids, checked = window
                if previous <= cutoff and (earliest is None or earliest >= cutoff):
                    delta = [k for k, changed in index.changed.items() if changed > checked]
                    # Re-run the ordered read if a prior member changed or
                    # was evicted. A deletion may expose the next row at the cap.
                    if not set(delta).intersection(ids) and all(k in index.cards for k in ids):
                        packed = [index.cards[k] for k in ids]
            # A busy index may contain only other employers or sources.
            # Use the original single read until this slice has reusable cards.
            cold = window is None or not any(k in index.cards for k in window[2])
        if packed is not None:
            # Mongo evaluates the original predicate against changed IDs.
            # Even a previously empty title slice sees newly matching jobs.
            if not delta or not list(coll.find(
                    {"$and": [query, {"_id": {"$in": delta}}]},
                    {"_id": 1}, **options).hint("_id_").limit(1)):
                with index.lock:
                    if self.epoch != index.epoch:
                        return None
                    if index.windows.get(key) is window:
                        index.windows[key] = (cutoff, earliest, ids, self.epoch)
                        index.windows.move_to_end(key)
                return [BSON(data).decode() for data in packed]
        if cold:
            rows = list(coll.find(query, dict(projection, _id=1), **options)
                        .sort(order, -1).limit(limit))
            ids = [r["_id"] for r in rows]
            cached = {}
        else:
            # Never re-sort a tied day on the client. Keep Mongo's complete
            # result order even when only a single posting was invalidated.
            ids = [r["_id"] for r in coll.find(query, {"_id": 1}, **options)
                   .sort(order, -1).limit(limit)]
            with index.lock:
                if self.epoch != index.epoch:
                    return None
                cached = {k: index.cards[k] for k in ids if k in index.cards}
                for k in cached:
                    index.cards.move_to_end(k)
            missing = [k for k in ids if k not in cached]
            rows = []
            if missing:
                rows = list(coll.find({"$and": [query, {"_id": {"$in": missing}}]},
                                      dict(projection, _id=1), **options).hint("_id_"))
                if len(rows) != len(missing):
                    # A posting changed between the membership and hydration reads.
                    return None
        fresh = {row.pop("_id"): row for row in rows}
        encoded = {k: BSON.encode(row) for k, row in fresh.items()}
        answer = [fresh[k] if k in fresh else BSON(cached[k]).decode() for k in ids]
        earliest = min((row[order] for row in answer), default=None)
        with index.lock:
            if self.epoch != index.epoch:
                return None
            for k, data in encoded.items():
                index._remove(k)
                index.cards[k] = data
                index.size += len(data)
            while index.size > _MAX_BYTES:
                index._remove(next(iter(index.cards)))
            if key in index.windows:
                index.ids -= len(index.windows.pop(key)[2])
            index.windows[key] = (cutoff, earliest, ids, self.epoch)
            index.ids += len(ids)
            while len(index.windows) > _MAX_WINDOWS or index.ids > _MAX_IDS:
                index.ids -= len(index.windows.popitem(last=False)[1][2])
        return answer


_index = InventoryIndex()


def begin(collection):
    if not isinstance(collection, Collection) or os.getenv("BOARD_INVENTORY_INDEX", "1") == "0":
        return None
    return _index.begin(collection)
