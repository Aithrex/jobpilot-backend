"""Offline report from worker log lines on stdin. No database or model access.

    docker compose logs api | python scripts/tailor_latency.py

Times include queue time where recorded. Percentiles use nearest rank for
successful jobs. Retries and fallback-model attempts cover all outcomes.
Input tokens cover provider calls reported by completion, excluding cache.
"""
import math
import re
import sys
from collections import defaultdict

_EVENT = re.compile(
    r"\btailor_job job=(\w+) revision=([\w.-]+) ok=([01]) ms=(\d+) "
    r"uncached=(\d+) retries=(\d+) fallbacks=(\d+)\b"
)


def summarize(lines):
    jobs = defaultdict(list)
    for line in lines:
        match = _EVENT.search(line)
        if match:
            job, revision, *values = match.groups()
            jobs[job, revision].append(tuple(map(int, values)))

    result = {}
    for key, rows in jobs.items():
        times = sorted(row[1] for row in rows if row[0])
        n = len(times)
        result[key] = dict(
            completed=n, failed=len(rows) - n,
            p50_ms=times[math.ceil(.50 * n) - 1] if n else None,
            p95_ms=times[math.ceil(.95 * n) - 1] if n else None,
            uncached_per_success=round(sum(row[2] for row in rows if row[0]) / n) if n else None,
            retries=sum(row[3] for row in rows),
            fallbacks=sum(row[4] for row in rows),
        )
    return result


if __name__ == "__main__":
    for (job, revision), metrics in sorted(summarize(sys.stdin).items()):
        print(job, revision, *(f"{k}={v}" for k, v in metrics.items()))
