"""What each employer job page said, so the sitemap reader fetches it once.

`ats_providers.job_sitemap` lists a board from its sitemap, which carries only
URLs. The title, place, date and body come from each job page's schema.org
JobPosting, and re-reading thousands of pages every 15 minutes would be both
slow and rude. This collection remembers one row per (member, page).

Collection `job_sitemap_pages`, additive and droppable: dropping it only makes
the reader read every page again, gradually, at `PAGES_PER_RUN` per run.

    _id         "<member_key>|<url>"
    member_key  the crawl member (index)
    url         the job page
    entry       what the page said (`JobSitemapProvider.read_page`)
    expire_at   TTL: a page not re-confirmed for 45 days goes away
"""
from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

COLLECTION = "job_sitemap_pages"
TTL_DAYS = 45

_indexed = False
_index_lock = threading.Lock()


def _db():
    from utils.db_connect import DBConnect
    return DBConnect().get_db()


def ensure_indexes(db=None) -> None:
    global _indexed
    if _indexed:
        return
    with _index_lock:
        if _indexed:
            return
        coll = (db if db is not None else _db())[COLLECTION]
        coll.create_index("member_key", name="member_key")
        coll.create_index("expire_at", name="ttl_expire_at", expireAfterSeconds=0)
        _indexed = True


class MongoPageCache:
    """The `page_cache` the crawler injects into `FetchContext.options`."""

    def __init__(self, member_key: str, db=None) -> None:
        self.member_key = member_key
        self._db = db

    def _coll(self):
        db = self._db if self._db is not None else _db()
        ensure_indexes(db)
        return db[COLLECTION]

    def load(self) -> Dict[str, Dict[str, Any]]:
        try:
            cursor = self._coll().find({"member_key": self.member_key},
                                       {"url": 1, "entry": 1})
            return {d["url"]: dict(d.get("entry") or {}) for d in cursor if d.get("url")}
        except Exception as exc:
            # An unreadable cache is an empty one: the reader then fetches
            # pages again, bounded per run. It never stops the listing.
            logger.warning("job_sitemap_cache: load %s failed (%s)",
                           self.member_key, type(exc).__name__)
            return {}

    def put(self, url: str, entry: Dict[str, Any]) -> None:
        now = datetime.now(timezone.utc)
        try:
            self._coll().update_one(
                {"_id": f"{self.member_key}|{url}"},
                {"$set": {"member_key": self.member_key, "url": url, "entry": dict(entry),
                          "expire_at": now + timedelta(days=TTL_DAYS)}},
                upsert=True)
        except Exception as exc:
            logger.warning("job_sitemap_cache: put %s failed (%s)",
                           self.member_key, type(exc).__name__)


def cache_for(member_key: str, db=None) -> Optional[MongoPageCache]:
    return MongoPageCache(member_key, db=db) if member_key else None
