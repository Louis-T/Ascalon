import asyncio
from typing import Any

import pyarrow as pa
import pytest

from ascalon.batcher import Batcher, merge_rows
from ascalon.config import Settings
from ascalon.errors import AscalonError
from ascalon.store import TableMeta


def test_merge_keeps_last_value_per_field():
    rows = [{"id": 1, "a": 1, "b": 1}, {"id": 1, "a": 2}]
    assert merge_rows(rows, "id") == [[{"id": 1, "a": 2, "b": 1}]]


def test_merge_keeps_explicit_null():
    assert merge_rows([{"id": 1, "a": 1}, {"id": 1, "a": None}], "id") == [[{"id": 1, "a": None}]]


def test_merge_groups_by_fields_whatever_their_order():
    rows = [{"id": 1, "a": 1}, {"id": 2, "b": 1}, {"a": 3, "id": 3}]
    assert [len(group) for group in merge_rows(rows, "id")] == [2, 1]


class FakeTable:
    """Records upserts; each entry of `failures` makes one of them fail."""

    def __init__(self) -> None:
        self.saved: list[list[dict[str, Any]]] = []
        self.failures: list[Exception] = []

    async def schema(self) -> pa.Schema:
        return pa.schema([pa.field("id", pa.int64()), pa.field("a", pa.int64())])

    def merge_insert(self, _: str) -> "FakeTable":
        return self

    when_matched_update_all = when_not_matched_insert_all = lambda self: self

    async def execute(self, data: pa.Table, **_: Any) -> None:
        if self.failures:
            raise self.failures.pop(0)
        self.saved.append(data.to_pylist())


class FakeStore:
    def __init__(self, table: FakeTable) -> None:
        self.fake = table
        self.lock = asyncio.Lock()
        self.key: str | None = "id"
        self.on_drop: list[Any] = []

    async def table(self, _: str) -> FakeTable:
        return self.fake

    async def meta(self, name: str) -> TableMeta:
        return TableMeta(name=name, key=self.key)

    async def mutate(self, _: str, change: Any, timeout: float | None = None) -> Any:
        try:
            async with asyncio.timeout(timeout):
                await self.lock.acquire()
        except TimeoutError:
            raise AscalonError(409, "table_busy", "busy") from None
        try:
            return await change(self.fake)
        finally:
            self.lock.release()


OUTAGE = "lance error: LanceError(IO): Generic S3 error"


@pytest.fixture
def table() -> FakeTable:
    return FakeTable()


@pytest.fixture
def make(table, monkeypatch):
    monkeypatch.setattr("ascalon.batcher.RETRY_DELAYS", (0.01, 0.01, 0.01, 0.01))

    def make(**values: Any) -> Batcher:
        base = {"s3_uri": "s3://b", "s3_access_key": "a", "s3_secret_key": "b"}
        return Batcher(FakeStore(table), Settings.model_validate(base | values))  # pyright: ignore[reportArgumentType]

    return make


def rows(*ids: int) -> list[dict[str, Any]]:
    return [{"id": i} for i in ids]


async def refused(call, status, code):
    with pytest.raises(AscalonError) as e:
        await call
    assert (e.value.status, e.value.code) == (status, code)


async def test_flush_on_size(make, table):
    batcher = make(batch_size=3, batch_max_wait=60)
    await batcher.submit("t", rows(1, 2), wait=False)
    await asyncio.sleep(0.02)
    assert table.saved == []
    assert batcher.pending("t") == 2
    assert await batcher.submit("t", rows(3), wait=True) == "saved"
    assert table.saved == [rows(1, 2, 3)]
    assert batcher.pending("t") == 0


async def test_flush_on_age(make, table):
    batcher = make(batch_max_wait=0.05)
    assert await batcher.submit("t", rows(1), wait=False) == "queued"
    await asyncio.sleep(0.15)
    assert table.saved == [rows(1)]


async def test_slow_flush_is_reported_as_queued_then_saved(make, table):
    batcher = make(batch_max_wait=0, write_timeout=0.05)
    async with batcher.store.lock:
        assert await batcher.submit("t", rows(1), wait=True) == "queued"
        assert batcher.pending("t") == 1
    await asyncio.sleep(0.05)
    assert table.saved == [rows(1)]


async def test_queue_limits(make, table):
    batcher = make(queue_limit=3, batch_max_wait=60)
    await refused(batcher.submit("t", rows(1, 2, 3, 4), wait=False), 422, "too_many_rows")
    await batcher.submit("t", rows(1, 2), wait=False)
    await refused(batcher.submit("t", rows(3, 4), wait=False), 429, "queue_full")
    assert batcher.pending("t") == 2


async def test_outage_is_retried(make, table):
    table.failures = [RuntimeError(OUTAGE), RuntimeError(OUTAGE)]
    assert await make(batch_max_wait=0).submit("t", rows(1), wait=True) == "saved"
    assert table.saved == [rows(1)]


async def test_long_outage_is_reported_and_the_rows_leave_the_queue(make, table):
    table.failures = [RuntimeError(OUTAGE) for _ in range(5)]
    batcher = make(batch_max_wait=0)
    await refused(batcher.submit("t", rows(1), wait=True), 503, "storage_unavailable")
    assert batcher.pending("t") == 0
    assert await batcher.submit("t", rows(2), wait=True) == "saved"
    assert table.saved == [rows(2)]


async def test_timeout_during_an_outage_is_not_called_queued(make, table, monkeypatch):
    monkeypatch.setattr("ascalon.batcher.RETRY_DELAYS", (0.3,) * 4)
    table.failures = [RuntimeError(OUTAGE)]
    batcher = make(batch_max_wait=0, write_timeout=0.1)
    await refused(batcher.submit("t", rows(1), wait=True), 503, "storage_unavailable")


async def test_other_errors_are_not_retried(make, table):
    table.failures = [RuntimeError("bug")]
    await refused(make(batch_max_wait=0).submit("t", rows(1), wait=True), 500, "internal")
    assert table.saved == []


async def test_discard(make, table):
    batcher = make(batch_max_wait=60)
    waiting = asyncio.create_task(batcher.submit("t", rows(1), wait=True))
    await asyncio.sleep(0.02)
    batcher.discard("t")
    await refused(waiting, 404, "table_not_found")
    assert batcher.pending("t") == 0


async def test_close_saves_what_is_queued(make, table):
    batcher = make(batch_max_wait=60)
    await batcher.submit("t", rows(1), wait=False)
    await batcher.close()
    assert table.saved == [rows(1)]


async def test_table_without_a_key(make, table):
    batcher = make()
    batcher.store.key = None
    await refused(batcher.submit("t", rows(1), wait=True), 409, "key_required")


async def test_commits_are_announced(make, table):
    batcher = make(batch_max_wait=0)
    seen = []
    batcher.on_commit = seen.append
    await batcher.submit("t", rows(1), wait=True)
    assert seen == ["t"]
