"""Groups incoming rows into few, large commits."""

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any, Literal

import pyarrow as pa
from lancedb.table import AsyncTable

from ascalon import metrics
from ascalon.config import Settings
from ascalon.errors import AscalonError, translate, translate_filter
from ascalon.schema import Row, literal, quote, to_arrow, validate_rows
from ascalon.store import Store, table_not_found

log = logging.getLogger(__name__)

RETRY_DELAYS = (0.5, 1.0, 2.0, 4.0)


def merge_rows(rows: list[Row], key: str) -> list[list[Row]]:
    """One row per key, the last value of each field winning, grouped by set of fields."""
    merged: dict[Any, Row] = {}
    for row in rows:
        merged.setdefault(row[key], {}).update(row)
    groups: dict[frozenset[str], list[Row]] = {}
    for row in merged.values():
        groups.setdefault(frozenset(row), []).append(row)
    return list(groups.values())


class _Batch:
    """Rows saved together. Callers wait on `done`."""

    def __init__(self, schema: pa.Schema) -> None:
        self.rows: list[Row] = []
        self.schema = schema
        self.created = time.monotonic()
        self.sealed = False
        self.done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        # Nobody may be waiting: a failure is then only logged.
        self.done.add_done_callback(lambda done: done.cancelled() or done.exception())

    def finish(self, error: AscalonError | None = None) -> None:
        if self.done.done():
            return
        if error:
            self.done.set_exception(error)
        else:
            self.done.set_result(None)


class _Queue:
    """The batches of one table, oldest first. The last one accepts rows until sealed."""

    def __init__(self) -> None:
        self.batches: list[_Batch] = []
        self.flushing = asyncio.Lock()
        self.full = asyncio.Event()
        self.flusher: asyncio.Task[None] | None = None
        self.outage: AscalonError | None = None

    @property
    def size(self) -> int:
        return sum(len(batch.rows) for batch in self.batches)


class Batcher:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self.on_commit: Callable[[str], None] | None = None
        self._queues: dict[str, _Queue] = {}
        store.before_change = lambda table: self.flush(table, settings.write_timeout)
        store.on_drop.append(lambda table, column: self.discard(table) if column is None else None)

    def pending(self, table: str) -> int:
        queue = self._queues.get(table)
        return queue.size if queue else 0

    async def submit(self, table: str, rows: list[Row], wait: bool) -> Literal["saved", "queued"]:
        key = await self._key(table)
        schema = await (await self.store.table(table)).schema()
        meta = await self.store.meta(table)
        rows = validate_rows(rows, schema, key, meta.metrics)
        if not rows:
            return "saved"
        queue = self._queues.setdefault(table, _Queue())
        limit = self.settings.queue_limit
        if len(rows) > limit:
            raise AscalonError(422, "too_many_rows", f"a request may hold {limit} rows at most")
        if queue.size + len(rows) > limit:
            raise AscalonError(429, "queue_full", "too many rows are waiting to be saved")

        # Rows checked against different schemas are kept apart: _upsert compares the
        # schema of a batch with the table's to find the columns dropped meanwhile.
        last = queue.batches[-1] if queue.batches else None
        if last is None or last.sealed or not last.schema.equals(schema):
            queue.batches.append(_Batch(schema))
        batch = queue.batches[-1]
        batch.rows += rows
        if len(batch.rows) >= self.settings.batch_size:
            queue.full.set()
        if queue.flusher is None or queue.flusher.done():
            queue.flusher = asyncio.create_task(self._flush_when_due(table, queue))
        self._measure(table)
        if not wait:
            return "queued"
        try:
            async with asyncio.timeout(self.settings.write_timeout):
                await asyncio.shield(batch.done)
        except TimeoutError:
            if queue.outage:
                raise queue.outage from None
            return "queued"
        return "saved"

    async def delete(self, table: str, keys: list[Any] | None, filter: str | None) -> int:
        """Delete by keys or by filter, after saving the rows queued before this call."""
        if (keys is None) == (not (filter and filter.strip())):
            raise AscalonError(422, "invalid_request", "give either keys or a filter")
        if keys is not None:
            key = await self._key(table)
            schema = await (await self.store.table(table)).schema()
            rows = validate_rows([{key: value} for value in keys], schema, key, {})
            if not rows:
                return 0
            filter = f"{quote(key)} IN ({', '.join(literal(row[key]) for row in rows)})"
        condition = filter or ""

        await self.store.table(table)  # no queue for an unknown table
        timeout = self.settings.write_timeout
        queue = self._queues.setdefault(table, _Queue())
        await self._lock(queue, timeout)
        try:
            await self._flush_locked(table, queue, timeout)
            result = await self.store.mutate(table, lambda t: t.delete(condition), timeout)
        except Exception as exc:
            raise translate_filter(exc) from exc
        finally:
            queue.flushing.release()
        self._committed(table)
        return result.num_deleted_rows  # pyright: ignore[reportAttributeAccessIssue]

    async def flush(self, table: str, timeout: float | None = None) -> None:
        """Save everything queued so far. `timeout` limits the wait for a busy table."""
        if queue := self._queues.get(table):
            await self._lock(queue, timeout)
            try:
                await self._flush_locked(table, queue, timeout)
            finally:
                queue.flushing.release()

    def discard(self, table: str) -> None:
        """Forget the rows of a table that no longer exists."""
        if queue := self._queues.pop(table, None):
            if queue.flusher:
                queue.flusher.cancel()
            for batch in queue.batches:
                batch.finish(table_not_found(table))
            queue.batches.clear()
        metrics.forget_table(table)

    async def close(self) -> None:
        """Save everything, within the shutdown timeout."""
        try:
            async with asyncio.timeout(self.settings.shutdown_timeout):
                await asyncio.gather(*(self.flush(table) for table in list(self._queues)))
        except TimeoutError:
            left = sum(queue.size for queue in self._queues.values())
            log.error("shutdown timeout: %d queued rows were not saved", left)
        for queue in self._queues.values():
            if queue.flusher:
                queue.flusher.cancel()

    async def _key(self, table: str) -> str:
        key = (await self.store.meta(table)).key
        if key is None:
            raise AscalonError(409, "key_required", f"set the key of table '{table}' first")
        return key

    async def _flush_when_due(self, table: str, queue: _Queue) -> None:
        while queue.batches:
            age = time.monotonic() - queue.batches[0].created
            try:
                async with asyncio.timeout(max(0, self.settings.batch_max_wait - age)):
                    await queue.full.wait()
            except TimeoutError:
                pass
            queue.full.clear()
            await self.flush(table)

    async def _lock(self, queue: _Queue, timeout: float | None) -> None:
        try:
            async with asyncio.timeout(timeout):
                await queue.flushing.acquire()
        except TimeoutError:
            message = "earlier rows are still waiting to be saved; try later"
            raise AscalonError(409, "table_busy", message) from None

    async def _flush_locked(self, table: str, queue: _Queue, timeout: float | None) -> None:
        for batch in list(queue.batches):
            batch.sealed = True
            error = await self._save(table, queue, batch, timeout)
            # The table may have been dropped meanwhile, which empties the queue.
            if batch in queue.batches:
                queue.batches.remove(batch)
            batch.finish(error)
            self._measure(table)

    async def _save(
        self, table: str, queue: _Queue, batch: _Batch, timeout: float | None
    ) -> AscalonError | None:
        """Save a batch, retrying during an outage. Raises only if the table stays busy."""
        for delay in (*RETRY_DELAYS, None):
            start = time.perf_counter()
            try:
                await self.store.mutate(table, lambda t: self._upsert(table, t, batch), timeout)
            except Exception as exc:
                error = translate(exc)
                if error.code == "table_busy":
                    raise
                metrics.FLUSH_FAILURES.inc()
                if error.code == "storage_unavailable" and delay is not None:
                    queue.outage = error
                    await asyncio.sleep(delay)
                    continue
                queue.outage = None
                metrics.ROWS_LOST.inc(len(batch.rows))
                log.error("table '%s': %d rows not saved: %s", table, len(batch.rows), error)
                return error
            queue.outage = None
            metrics.FLUSH_SECONDS.observe(time.perf_counter() - start)
            metrics.ROWS_SAVED.inc(len(batch.rows))
            self._committed(table)
            return None

    async def _upsert(self, name: str, table: AsyncTable, batch: _Batch) -> None:
        key = await self._key(name)
        schema = await table.schema()
        # A column may have been dropped after these rows were checked.
        gone = {f.name for f in batch.schema if f.name not in schema.names} | {
            f.name
            for f in batch.schema
            if f.name in schema.names and f.type != schema.field(f.name).type
        }
        rows = [{k: v for k, v in row.items() if k not in gone} for row in batch.rows]
        for group in merge_rows(rows, key):
            merge = table.merge_insert(key).when_matched_update_all().when_not_matched_insert_all()
            # Without this option Lance refuses null vectors. Bad ones were refused earlier.
            await merge.execute(to_arrow(group, schema), on_bad_vectors="null")

    def _committed(self, table: str) -> None:
        if self.on_commit:
            self.on_commit(table)

    def _measure(self, table: str) -> None:
        metrics.PENDING_ROWS.labels(table).set(self.pending(table))
