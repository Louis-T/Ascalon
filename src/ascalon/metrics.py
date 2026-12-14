"""Prometheus metrics."""

from collections import defaultdict
from collections.abc import Iterator

from lancedb import _lancedb
from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily, Metric
from prometheus_client.registry import Collector

# LanceDB counts only what happens after this call, so it comes before any connection.
_lancedb.register_lancedb_metrics_recorder()

SEARCHES = Counter("ascalon_searches_total", "Searches and listings; a batch of n counts n")

REQUESTS = Histogram(
    "ascalon_request_seconds", "HTTP request duration", ["method", "route", "status"]
)
ERRORS = Counter("ascalon_errors_total", "Errors returned to callers", ["code"])

ROWS_SAVED = Counter("ascalon_rows_saved_total", "Rows received and saved")
ROWS_LOST = Counter("ascalon_rows_lost_total", "Rows received but given up after repeated failures")
FLUSH_SECONDS = Histogram(
    "ascalon_flush_seconds",
    "Time to save one batch, including the wait for the table",
    buckets=(0.01, 0.05, 0.1, 0.5, 1, 5, 10, 30, 60, 300, 1800),
)
FLUSH_FAILURES = Counter("ascalon_flush_failures_total", "Failed attempts to save a batch")
PENDING_ROWS = Gauge("ascalon_pending_rows", "Rows waiting to be saved", ["table"])


def forget_table(table: str) -> None:
    PENDING_ROWS.remove_by_labels({"table": table})


JOB_SECONDS = Histogram(
    "ascalon_job_seconds",
    "Duration of index builds and optimizations, including the wait for the table",
    ["kind", "status"],
    buckets=(0.1, 1, 10, 60, 300, 900, 1800, 3600, 7200, 14400),
)


def lancedb_points() -> list[_lancedb.MetricPoint]:
    """LanceDB's own counters: storage requests and cache lookups."""
    return _lancedb.snapshot_lancedb_metrics()


class _LanceDB(Collector):
    """Adds LanceDB's counters and gauges to /metrics."""

    def collect(self) -> Iterator[Metric]:
        by_name = defaultdict(list)
        for point in lancedb_points():
            if point.kind in ("counter", "gauge"):
                by_name[point.kind, point.name].append(point)
        for (kind, name), points in by_name.items():
            labels = sorted({label for point in points for label in point.attributes})
            family = CounterMetricFamily if kind == "counter" else GaugeMetricFamily
            metric = family(name, "Reported by LanceDB", labels=labels)
            for point in points:
                values = [point.attributes.get(label, "") for label in labels]
                metric.add_metric(values, point.value or 0)
            yield metric


REGISTRY.register(_LanceDB())
