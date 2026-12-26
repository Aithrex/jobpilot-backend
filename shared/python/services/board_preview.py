"""Small, read-only first response before full For-you searches run.

Only opted-in snapshot misses use this path. No crawl, AI, logo writes or
persistence. Keep one shared DB deadline and a hard candidate cap per source.
"""
import logging
import time

import pymongo

from services import inventory_feed as feed

logger = logging.getLogger(__name__)
DB_BUDGET_SECONDS = 2.0
# Finish scoring an in-flight tab even when its last database read used
# the remainder of the query budget. Leave room for transport and rendering.
SCORE_BUDGET_SECONDS = 2.8


def build(payload):
    if not feed.enabled() or not payload.get("titles") or not payload.get("user_email"):
        return {}
    start = time.monotonic()
    sources = {}
    inputs = feed.PreviewInputs(str(payload["user_email"]))
    with pymongo.timeout(DB_BUDGET_SECONDS):
        for key, source in (("careers", feed.SOURCE_CAREER), ("workday", feed.SOURCE_WORKDAY)):
            if time.monotonic() - start >= DB_BUDGET_SECONDS:
                break
            try:
                tab = feed.build_feed(source, payload, preview_until=start + SCORE_BUDGET_SECONDS,
                                      preview_inputs=inputs)
            except Exception as exc:
                logger.warning("board preview skipped source=%s error=%s", key, type(exc).__name__)
                continue
            if tab and tab.get("jobs"):
                sources[key] = tab
    logger.info("board preview sources=%d rows=%d duration_ms=%d", len(sources),
                sum(len(t["jobs"]) for t in sources.values()), (time.monotonic() - start) * 1000)
    return sources
