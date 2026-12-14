"""One hour of statistics, kept in memory for the stats page."""

import asyncio
import logging
import math
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from prometheus_client.metrics import MetricWrapperBase

from ascalon import metrics
from ascalon.store import Store

log = logging.getLogger(__name__)

INTERVAL = 5
POINTS = 3600 // INTERVAL

_SEARCHES = ("/tables/{table}/search", "/tables/{table}/search/batch")
_WRITES = ("/tables/{table}/rows",)

type Buckets = dict[float, float]


class Sampler:
    """Turns ever-growing counters into rates, one point per interval."""

    def __init__(self, store: Store) -> None:
        self.store = store
        self._points: deque[dict[str, Any]] = deque(maxlen=POINTS)
        self._last: tuple[float, dict[str, float], dict[str, Buckets]] | None = None
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    def points(self) -> list[dict[str, Any]]:
        return list(self._points)

    def sample(self, now: float) -> None:
        """Add a point. `now` only measures the time since the previous sample."""
        totals = _totals()
        times = {"search": _durations(_SEARCHES), "write": _durations(_WRITES)}
        last, self._last = self._last, (now, totals, times)
        if last is None:
            return
        before, old_totals, old_times = last
        moved = {name: value - old_totals[name] for name, value in totals.items()}
        rates = {name: value / (now - before) for name, value in moved.items()}
        lookups = moved["cache_hits"] + moved["cache_misses"]
        point: dict[str, Any] = {
            "time": time.time(),
            "memory_bytes": _memory(),
            "cache_bytes": self.store.session.size_bytes,
            "cache_hit_rate": moved["cache_hits"] / lookups if lookups else None,
        }
        for name in ("searches", "rows_saved", "errors", "s3_requests", "s3_bytes", "s3_errors"):
            point[name] = rates[name]
        for kind, buckets in times.items():
            bounds = sorted(buckets)
            old = [old_times[kind].get(bound, 0) for bound in bounds]
            new = [buckets[bound] for bound in bounds]
            point[f"{kind}_p50"] = quantile(old, new, bounds, 0.5)
            point[f"{kind}_p95"] = quantile(old, new, bounds, 0.95)
        self._points.append(point)

    async def _run(self) -> None:
        while True:
            try:
                self.sample(time.monotonic())
            except Exception:
                log.exception("cannot take a sample of the statistics")
            await asyncio.sleep(INTERVAL)


def quantile(
    before: Sequence[float], after: Sequence[float], bounds: Sequence[float], q: float
) -> float | None:
    """Estimate a quantile of what a cumulative histogram recorded between two moments."""
    counts = [new - old for old, new in zip(before, after, strict=True)]
    if not counts or counts[-1] <= 0:
        return None
    rank = q * counts[-1]
    low, below = 0.0, 0.0
    for bound, count in zip(bounds, counts, strict=True):
        if count >= rank:
            if math.isinf(bound):
                return low
            return low + (bound - low) * (rank - below) / (count - below)
        low, below = bound, count
    return low


def _total(metric: MetricWrapperBase) -> float:
    return sum(s.value for m in metric.collect() for s in m.samples if s.name.endswith("_total"))


def _durations(routes: tuple[str, ...]) -> Buckets:
    found: Buckets = {}
    for metric in metrics.REQUESTS.collect():
        for sample in metric.samples:
            if sample.name.endswith("_bucket") and sample.labels["route"] in routes:
                bound = float(sample.labels["le"])
                found[bound] = found.get(bound, 0) + sample.value
    return found


def _totals() -> dict[str, float]:
    totals = {
        "searches": _total(metrics.SEARCHES),
        "rows_saved": _total(metrics.ROWS_SAVED),
        "errors": _total(metrics.ERRORS),
    }
    totals |= dict.fromkeys(
        ("s3_requests", "s3_bytes", "s3_errors", "cache_hits", "cache_misses"), 0.0
    )
    names = {
        "lance_object_store_requests_total": "s3_requests",
        "lance_object_store_request_bytes_total": "s3_bytes",
        "lance_object_store_errors_total": "s3_errors",
    }
    outcomes = {"hit": "cache_hits", "miss": "cache_misses"}
    for point in metrics.lancedb_points():
        name = names.get(point.name)
        if point.name == "lance_cache_lookups_total":
            name = outcomes.get(point.attributes.get("outcome", ""))
        if name:
            totals[name] += point.value or 0
    return totals


def _memory() -> float | None:
    """Physical memory used by this process. Only Linux tells."""
    try:
        status = Path("/proc/self/status").read_text()
    except OSError:
        return None
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return None
