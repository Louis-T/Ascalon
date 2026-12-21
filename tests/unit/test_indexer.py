import asyncio
from types import SimpleNamespace

import pyarrow as pa
import pytest
from pydantic import ValidationError

from ascalon.config import Settings
from ascalon.indexer import (
    ColumnState,
    Indexer,
    count_small_files,
    decide,
    file_rows,
    needs_cleaning,
    retry_delay,
)
from ascalon.schema import IndexBody, vector_type
from ascalon.store import IndexRequest, TableMeta

SETTINGS = Settings.model_validate({"s3_uri": "s3://b", "s3_access_key": "a", "s3_secret_key": "b"})


def vector(rows, request=None, built=None, unindexed=0):
    return ColumnState("v", True, rows, request, built, unindexed)


def metadata(rows, request=None, built=None, unindexed=0):
    return ColumnState("c", False, rows, request, built, unindexed)


def asked(type="ivf_pq", trained=None):
    return IndexRequest(type=type, trained_rows=trained)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (vector(10_000_000), "nothing"),  # never indexed unless asked
        (vector(0, asked()), "nothing"),
        (vector(10, asked()), "build"),
        (vector(1000, asked("ivf_flat", 1000), "ivf_pq"), "build"),
        (vector(1000, asked(trained=None), "ivf_pq"), "build"),
        (vector(1000, asked(trained=1000)), "build"),
        (vector(3999, asked(trained=1000), "ivf_pq"), "nothing"),
        (vector(4000, asked(trained=1000), "ivf_pq"), "build"),
        (vector(100_000, asked(trained=90_000), "ivf_pq", 50_000), "refresh"),
        (vector(100_000, asked(trained=90_000), "ivf_pq", 49_999), "nothing"),
        (vector(200_000, None, "ivf_hnsw_sq"), "nothing"),
        (vector(200_000, None, "ivf_hnsw_sq", 50_000), "refresh"),
        (metadata(1_000_000), "nothing"),
        (metadata(0, asked("btree")), "build"),
        (metadata(1_000_000, asked("btree", 10), "btree"), "nothing"),
        (metadata(1_000_000, asked("btree", 10), "btree", 50_000), "refresh"),
    ],
)
def test_decide(state, expected):
    assert decide(state, SETTINGS) == expected


def test_parameters_depend_on_the_type():
    assert IndexBody(type="ivf_hnsw_sq", params={"m": 10, "ef_construction": 50}).params["m"] == 10
    for bad in (
        {"type": "btree", "params": {"m": 1}},
        {"type": "ivf_pq", "params": {"m": 1}},
        {"type": "ivf_pq", "params": {"num_partitions": 0}},
        {"type": "none"},
    ):
        with pytest.raises(ValidationError):
            IndexBody.model_validate(bad)


@pytest.mark.parametrize(
    ("rows", "deleted", "small_files", "unindexed", "expected"),
    [
        (0, 0, 0, 0, False),
        (1000, 0, 19, 0, False),
        (1000, 0, 20, 0, True),
        (900, 100, 0, 0, False),
        (899, 101, 0, 0, True),
        (1000, 0, 0, 50, False),
        (1000, 0, 0, 51, True),
    ],
)
def test_needs_cleaning(rows, deleted, small_files, unindexed, expected):
    assert needs_cleaning(rows, deleted, small_files, unindexed, limit=50) is expected


class FakeTable:
    """`rows` rows, `filled` of them with a vector, maybe under an index. Records its counts."""

    def __init__(self, rows, filled, indexed):
        self.rows, self.filled, self.indexed = rows, filled, indexed
        self.filters = []

    async def schema(self):
        return pa.schema([pa.field("id", pa.int64()), pa.field("v", vector_type(4))])

    async def list_indices(self):
        index = SimpleNamespace(columns=["v"], index_type="IVF_PQ", num_unindexed_rows=0)
        return [index] if self.indexed else []

    async def count_rows(self, filter=None):
        self.filters.append(filter)
        return self.rows if filter is None else self.filled


class FakeStore:
    def __init__(self, table, request=None):
        self.handle = table
        self.request = request
        self.on_drop = []

    async def table(self, name):
        return self.handle

    async def meta(self, name):
        return TableMeta(name=name, indexes={"v": self.request} if self.request else {})


@pytest.mark.parametrize(
    ("rows", "filled", "request_", "indexed", "counted", "seen"),
    [
        # Not asked for: never counted, however large.
        (1_000_000, 0, None, False, False, 1_000_000),
        # Cannot have grown enough since training to retrain.
        (3_999, 3_999, asked(trained=1000), True, False, 3_999),
        (4_000, 3_000, asked(trained=1000), True, True, 3_000),
        # Asked but never built.
        (10, 10, asked(), False, True, 10),
    ],
)
async def test_vectors_are_counted_only_when_the_count_can_change_the_decision(
    rows, filled, request_, indexed, counted, seen
):
    table = FakeTable(rows, filled, indexed)
    indexer = Indexer(FakeStore(table, request_), SETTINGS)  # pyright: ignore[reportArgumentType]
    try:
        [state] = await indexer._states("t")
    finally:
        await indexer.close()
    assert state.rows == seen
    assert ("`v` IS NOT NULL" in table.filters) == counted


def test_a_refusal_from_automatic_indexing_is_forgotten():
    meta = TableMeta.model_validate(
        {"name": "t", "indexes": {"v": {"type": "none"}, "w": {"type": "ivf_pq"}}}
    )
    assert list(meta.indexes) == ["w"]


@pytest.mark.parametrize(
    ("failures", "expected"),
    [(1, 600), (2, 1200), (3, 2400), (4, 3600), (10, 3600), (100, 3600)],
)
def test_cleaning_waits_longer_after_each_failure(failures, expected):
    assert retry_delay(failures, interval=300) == expected


def test_a_long_interval_is_never_shortened():
    assert retry_delay(1, interval=7200) == 7200


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr("ascalon.indexer._clock", clock)
    return clock


async def cleanings(outcomes, clock):
    """An indexer whose table always needs cleaning, and whose cleanings end as told."""
    indexer = Indexer(FakeStore(FakeTable(0, 0, False)), SETTINGS)  # pyright: ignore[reportArgumentType]

    async def no_states(table):
        return []

    async def optimize(table, keep_seconds):
        if outcomes.pop(0) == "fail":
            raise RuntimeError('Generic S3 error: store: "S3" timed out')
        return {}

    indexer._states = no_states  # pyright: ignore[reportAttributeAccessIssue]
    indexer._optimize = optimize  # pyright: ignore[reportAttributeAccessIssue]
    return indexer


async def check(indexer, table="t"):
    """One maintenance pass on a table that changed enough to need cleaning, then its jobs."""
    indexer._commits[table] = SETTINGS.compact_after_commits
    indexer._checked.discard(table)
    await indexer.reconcile_table(table)
    await indexer.wait_idle()
    return [job.status for job in indexer.jobs()]


async def test_a_failed_cleaning_is_not_tried_again_before_its_delay(clock):
    indexer = await cleanings(["fail", "fail", "ok"], clock)
    try:
        assert await check(indexer) == ["failed"]
        clock.now += 599
        assert await check(indexer) == ["failed"]
        clock.now += 1
        assert await check(indexer) == ["failed", "failed"]
        clock.now += 1199
        assert await check(indexer) == ["failed", "failed"]
        clock.now += 1
        assert await check(indexer) == ["failed", "failed", "done"]
        # A success ends the wait.
        indexer._optimize = lambda table, keep_seconds: asyncio.sleep(0, {})  # pyright: ignore[reportAttributeAccessIssue]
        assert await check(indexer) == ["failed", "failed", "done", "done"]
    finally:
        await indexer.close()


async def test_a_table_waiting_after_a_failure_is_checked_again(clock):
    indexer = await cleanings(["fail", "ok"], clock)
    try:
        await check(indexer)
        await indexer.reconcile_table("t")
        assert "t" not in indexer._checked
    finally:
        await indexer.close()


async def test_a_cleaning_asked_for_runs_despite_the_wait(clock):
    indexer = await cleanings(["fail", "ok"], clock)
    try:
        await check(indexer)
        await indexer.optimize("t")
        await indexer.wait_idle()
        assert [job.status for job in indexer.jobs()] == ["failed", "done"]
    finally:
        await indexer.close()


async def test_no_cleaning_is_queued_behind_a_running_one(clock):
    indexer = await cleanings(["ok"], clock)
    release = asyncio.Event()

    async def slow(table, keep_seconds):
        await release.wait()
        return {}

    indexer._optimize = slow  # pyright: ignore[reportAttributeAccessIssue]
    try:
        indexer._commits["t"] = SETTINGS.compact_after_commits
        await indexer.reconcile_table("t")
        await asyncio.sleep(0)  # the worker starts it
        indexer._checked.discard("t")
        await indexer.reconcile_table("t")
        assert [job.status for job in indexer.jobs()] == ["running"]
        release.set()
        await indexer.wait_idle()
    finally:
        await indexer.close()


@pytest.mark.parametrize(
    ("row_bytes", "file_bytes", "expected"),
    [
        (4476, 128 * 2**20, 16_384),
        (4478, 128 * 2**20, 16_384),  # the average moves, the target does not
        (8192, 128 * 2**20, 16_384),
        (8193, 128 * 2**20, 8_192),
        (4478, 512 * 2**20, 65_536),
        (2**30, 128 * 2**20, 1),  # a row larger than a file
    ],
)
def test_file_rows_are_a_power_of_two(row_bytes, file_bytes, expected):
    assert file_rows(row_bytes, file_bytes) == expected


def addresses(*files):
    """Row addresses of files numbered 0, 1, ... holding the given numbers of rows."""
    return [(number << 32) + row for number, rows in enumerate(files) for row in range(rows)]


@pytest.mark.parametrize(
    ("files", "target", "expected"),
    [
        ((), 32, 0),
        ((32, 32, 31), 32, 1),
        ((5, 40, 0, 3), 32, 2),  # a file with every row deleted has no address left
        ((100_000,), 16_384, 0),
    ],
)
def test_small_files_are_counted_against_the_target(files, target, expected):
    rows = addresses(*files)
    halves = [
        pa.array(rows[: len(rows) // 2], pa.uint64()),
        pa.array(rows[len(rows) // 2 :], pa.uint64()),
    ]
    assert count_small_files(halves, target) == expected
