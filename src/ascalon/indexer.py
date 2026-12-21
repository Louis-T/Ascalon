"""Builds the indexes people ask for, and keeps tables in good shape.

Requests are kept in the registry, jobs only in memory. After a restart, comparing
the requests with what Lance has recreates the work that was lost.
"""

import asyncio
import datetime as dt
import logging
import time
import uuid
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, cast

import numpy as np
import pyarrow as pa
from lancedb.index import Bitmap, BTree, HnswSq, IvfFlat, IvfPq, IvfRq, LabelList
from lancedb.table import AsyncTable, CompactionOptions
from pydantic import BaseModel, Field

from ascalon import metrics
from ascalon.config import Settings
from ascalon.errors import AscalonError, translate
from ascalon.schema import (
    DEFAULT_METRIC,
    VECTOR_INDEXES,
    IndexBody,
    check_index,
    is_vector,
    quote,
)
from ascalon.store import IndexRequest, Store, TableMeta, column_not_found

if TYPE_CHECKING:
    from lancedb._lancedb import OptimizeStats

log = logging.getLogger(__name__)

RETRAIN_GROWTH = 4
JOBS_KEPT = 1000
MANY_SMALL_FILES = 20
# What one cleaning reads and writes again at most, in files of ASCALON_FILE_BYTES; the
# next one goes on. It bounds the memory a cleaning takes and how long it keeps S3 busy.
CLEANING_FILES = 16
# How long a count of small files is kept: it reads the address of every row. Meanwhile,
# each new file, made by a write, counts as small.
SMALL_FILES_KEPT = 60.0
# The longest wait before cleaning again a table whose cleanings fail, unless the
# maintenance interval is longer.
MAX_RETRY_DELAY = 3600.0
_clock = time.monotonic

_CONFIGS: dict[str, Any] = {
    "btree": BTree,
    "bitmap": Bitmap,
    "label_list": LabelList,
    "ivf_pq": IvfPq,
    "ivf_flat": IvfFlat,
    "ivf_rq": IvfRq,
    "ivf_hnsw_sq": HnswSq,
}


@dataclass
class ColumnState:
    column: str
    is_vector: bool
    rows: int  # with a value in this column
    request: IndexRequest | None
    built_type: str | None
    unindexed: int


def decide(state: ColumnState, settings: Settings) -> Literal["build", "refresh", "nothing"]:
    request = state.request
    if request is None and state.built_type is None:
        return "nothing"  # nothing is indexed unless asked for, apart from the key
    if state.is_vector and state.rows == 0:
        return "nothing"
    if request:
        trained = request.trained_rows
        if state.built_type != request.type or trained is None:
            return "build"
        if state.is_vector and state.rows >= RETRAIN_GROWTH * trained:
            return "build"
    return "refresh" if state.unindexed >= settings.unindexed_rows_limit else "nothing"


def needs_cleaning(rows: int, deleted: int, small_files: int, unindexed: int, limit: int) -> bool:
    """Whether an optimize is worth it: many small files, or a tenth of the rows deleted."""
    return small_files >= MANY_SMALL_FILES or deleted * 10 > rows + deleted or unindexed > limit


def file_rows(row_bytes: int, file_bytes: int) -> int:
    """The rows of a file a cleaning makes: `file_bytes` at most, down to a power of two.

    Lance merges again every file under this count, and leaves larger ones alone, or
    every cleaning would rewrite the whole table into them. Taken straight from the
    average row size, the count moved with every byte of that average, and each time it
    rose, every file merged until then was merged again: the whole table rewritten.
    """
    rows = max(1, file_bytes // max(1, row_bytes))
    return 1 << (rows.bit_length() - 1)


def count_small_files(batches: Iterable[pa.Array], target: int) -> int:
    """The files holding fewer than `target` rows, from the addresses of their rows.

    The upper 32 bits of an address are the number of its file.
    """
    rows: Counter[int] = Counter()
    for batch in batches:
        files, counts = np.unique(batch.to_numpy() >> np.uint64(32), return_counts=True)
        rows.update(dict(zip(files.tolist(), counts.tolist(), strict=True)))
    return sum(count < target for count in rows.values())


def retry_delay(failures: int, interval: float) -> float:
    """How long to wait before cleaning again after `failures` failed cleanings in a row.

    It doubles each time, so a slow S3 is not kept busy by cleanings bound to fail.
    """
    return max(interval, min(interval * 2.0 ** min(failures, 32), MAX_RETRY_DELAY))


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


class Job(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    table: str
    kind: Literal["index", "optimize"]
    column: str | None = None
    keep_seconds: float | None = None  # age of the versions an optimize keeps, if not the default
    status: Literal["queued", "running", "done", "failed"] = "queued"
    error: str | None = None
    result: dict[str, int] | None = None
    created_at: dt.datetime = Field(default_factory=_now)
    started_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None


class Indexer:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._jobs: dict[str, Job] = {}
        self._queue: asyncio.Queue[Job] = asyncio.Queue()
        self._failures: dict[tuple[str, str], str] = {}
        self._commits: Counter[str] = Counter()
        self._checked: set[str] = set()  # tables without changes since their last check
        # Tables whose last cleanings failed: how many in a row, and when to try again.
        self._cleaning_failures: dict[str, tuple[int, float]] = {}
        # When the small files of each table were counted, its files then, and the count.
        self._small_files: dict[str, tuple[float, int, int]] = {}
        self._tasks = [asyncio.create_task(self._work())]
        store.on_drop.append(self._forget)

    def start_maintenance(self) -> None:
        self._tasks.append(asyncio.create_task(self._maintain()))

    async def close(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    async def wait_idle(self) -> None:
        await self._queue.join()

    def on_commit(self, table: str) -> None:
        self._commits[table] += 1
        self._checked.discard(table)

    async def request(self, table: str, column: str, body: IndexBody) -> Job:
        """Record the wish for an index and queue its build."""
        meta = await self.store.meta(table)
        schema = await (await self.store.table(table)).schema()
        if column not in schema.names:
            raise column_not_found(table, column)
        try:
            check_index(column, body.type, schema.field(column).type, meta.key)
        except ValueError as exc:
            raise AscalonError(422, "invalid_request", str(exc)) from None
        await self._record(table, column, IndexRequest(type=body.type, params=body.params))
        return self._enqueue(table, "index", column)

    async def remove(self, table: str, column: str) -> None:
        async def run(handle: AsyncTable) -> None:
            schema = await handle.schema()
            meta = await self.store.meta(table)
            if column not in schema.names:
                raise column_not_found(table, column)
            if column == meta.key:
                raise AscalonError(422, "key_required", "the index of the key cannot be removed")
            request = meta.indexes.get(column)
            names = [i.name for i in await handle.list_indices() if i.columns == [column]]
            if not names and request is None:
                raise AscalonError(404, "index_not_found", f"column '{column}' has no index")
            await self._record(table, column, None)
            for name in names:
                await handle.drop_index(name)
            self._failures.pop((table, column), None)

        await self.store.mutate(table, run, self.settings.write_timeout)

    async def optimize(self, table: str, keep_seconds: float | None = None) -> Job:
        await self.store.table(table)
        return self._enqueue(table, "optimize", None, keep_seconds)

    async def maintenance(self, table: str) -> dict[str, Any]:
        """What an optimize would clean, and how the last one went."""
        jobs = [job for job in self._jobs.values() if (job.table, job.kind) == (table, "optimize")]
        return await self.condition(table) | {"last_optimize": jobs[-1] if jobs else None}

    async def versions(self, table: str) -> int:
        """How many versions are kept. Slow on a busy table: it reads one file for each."""
        return len(await (await self.store.table(table)).list_versions())

    async def condition(self, table: str) -> dict[str, Any]:
        """The part of the maintenance report that is cheap on any table."""
        handle = await self.store.table(table)
        # LanceDB declares a class here but returns a dictionary.
        stats = cast(dict[str, Any], await handle.stats())
        files = stats["fragment_stats"]
        small, deleted = (
            await self._count_small_files(table, handle, stats),
            stats["num_deleted_rows"] or 0,
        )
        unindexed = sum(index.num_unindexed_rows or 0 for index in await handle.list_indices())
        limit = self.settings.unindexed_rows_limit
        return {
            "bytes": stats["total_bytes"],
            "files": files["num_fragments"],
            "small_files": small,
            "deleted_rows": deleted,
            "unindexed_rows": unindexed,
            "needs_cleaning": needs_cleaning(stats["num_rows"], deleted, small, unindexed, limit),
        }

    async def _count_small_files(
        self, table: str, handle: AsyncTable, stats: dict[str, Any]
    ) -> int:
        """The files a cleaning would merge, by their rows.

        Lance's own count calls small any file under 100,000 rows, so every file a
        cleaning makes. The addresses come from the table's metadata, without reading
        its data.
        """
        files = stats["fragment_stats"]["num_fragments"]
        if kept := self._small_files.get(table):
            counted, files_then, small = kept
            # Fewer files than when counted: a cleaning merged some.
            if _clock() - counted < SMALL_FILES_KEPT and files >= files_then:
                return small + files - files_then
        target = file_rows(
            stats["total_bytes"] // max(1, stats["num_rows"]), self.settings.file_bytes
        )
        reader = await handle.query().select(["_rowaddr"]).to_batches()
        small = count_small_files([batch["_rowaddr"] async for batch in reader], target)
        self._small_files[table] = (_clock(), files, small)
        return small

    def jobs(self) -> list[Job]:
        return list(self._jobs.values())

    def job(self, id: str) -> Job:
        if id not in self._jobs:
            raise AscalonError(404, "job_not_found", f"no job '{id}'; jobs are lost on restart")
        return self._jobs[id]

    async def status(self, table: str) -> dict[str, dict[str, Any]]:
        """The indexes of a table by column, whether requested, built or both."""
        requests = (await self.store.meta(table)).indexes
        built = await self._built(await self.store.table(table))
        active = {j.column: j.status for j in self._active() if j.table == table}
        found = {}
        for column in [*requests, *(built.keys() - requests.keys())]:
            request = requests.get(column)
            type_, unindexed = built.get(column, (None, None))
            error = self._failures.get((table, column))
            as_requested = type_ is not None and (
                request is None or (request.type == type_ and request.trained_rows is not None)
            )
            if active.get(column) == "running":
                state = "building"
            elif active.get(column) == "queued":
                state = "pending"
            elif error:
                state = "failed"
            else:
                state = "ready" if as_requested else "pending"
            found[column] = {
                "type": request.type if request else type_,
                "params": request.params if request else {},
                "state": state,
                "unindexed_rows": unindexed,
                "error": error,
            }
        return found

    async def reconcile(self) -> None:
        """Queue the work needed by every table that changed since the last call."""
        for table in await self.store.names():
            if table not in self._checked:
                try:
                    await self.reconcile_table(table)
                except Exception as exc:
                    error = translate(exc)
                    if error.code != "table_not_found":
                        log.warning("cannot check table '%s': %s", table, error)

    async def reconcile_table(self, table: str) -> None:
        self._checked.add(table)  # before reading: a commit from now on undoes it
        try:
            refresh = self._commits[table] >= self.settings.compact_after_commits
            for state in await self._states(table):
                if (table, state.column) in self._failures:
                    continue
                action = decide(state, self.settings)
                if action == "build":
                    self._enqueue(table, "index", state.column)
                refresh |= action == "refresh"
            if refresh and self._cleaning_waits(table):
                self._checked.discard(table)  # to try again at a later pass
            elif refresh:
                self._enqueue(table, "optimize", None)
        except BaseException:
            self._checked.discard(table)
            raise

    def _cleaning_waits(self, table: str) -> bool:
        """Whether a cleaning of the table runs already, or failed too recently."""
        if any((job.table, job.kind) == (table, "optimize") for job in self._active()):
            return True
        _, until = self._cleaning_failures.get(table, (0, 0.0))
        return _clock() < until

    def _cleaned(self, job: Job) -> None:
        self._small_files.pop(job.table, None)
        if job.status == "done":
            self._cleaning_failures.pop(job.table, None)
            return
        failures = self._cleaning_failures.get(job.table, (0, 0.0))[0] + 1
        delay = retry_delay(failures, self.settings.maintenance_interval)
        self._cleaning_failures[job.table] = (failures, _clock() + delay)
        log.warning("next automatic cleaning of '%s' in %d s at the earliest", job.table, delay)

    async def _maintain(self) -> None:
        if self.settings.prewarm:
            await self._prewarm_all()
        while True:
            try:
                await self.reconcile()
            except Exception as exc:
                log.warning("maintenance: %s", translate(exc))
            await asyncio.sleep(self.settings.maintenance_interval)

    def _active(self) -> list[Job]:
        return [job for job in self._jobs.values() if job.status in ("queued", "running")]

    def _enqueue(
        self,
        table: str,
        kind: Literal["index", "optimize"],
        column: str | None,
        keep_seconds: float | None = None,
    ) -> Job:
        wanted = (table, kind, column, keep_seconds)
        for job in self._active():
            same = (job.table, job.kind, job.column, job.keep_seconds) == wanted
            if same and job.status == "queued":
                return job
        job = Job(table=table, kind=kind, column=column, keep_seconds=keep_seconds)
        self._jobs[job.id] = job
        finished = [j.id for j in self._jobs.values() if j.status in ("done", "failed")]
        for old in finished[: max(0, len(self._jobs) - JOBS_KEPT)]:
            del self._jobs[old]
        if column:
            self._failures.pop((table, column), None)
        self._queue.put_nowait(job)
        return job

    async def _work(self) -> None:
        while True:
            job = await self._queue.get()
            job.status, job.started_at = "running", _now()
            start = time.perf_counter()
            try:
                if job.column is not None:
                    await self._build(job.table, job.column)
                else:
                    job.result = await self._optimize(job.table, job.keep_seconds)
                job.status = "done"
            except Exception as exc:
                error = translate(exc)
                job.status, job.error = "failed", error.message
                if job.column and error.code not in ("table_not_found", "column_not_found"):
                    self._failures[job.table, job.column] = error.message
                log.warning(
                    "%s of '%s' %s failed: %s", job.kind, job.table, job.column or "", error
                )
            finally:
                job.finished_at = _now()
                metrics.JOB_SECONDS.labels(job.kind, job.status).observe(
                    time.perf_counter() - start
                )
                if job.kind == "optimize" and job.status in ("done", "failed"):
                    self._cleaned(job)
                self._queue.task_done()
            if job.status == "done" and self.settings.prewarm:
                await self._prewarm(job.table)

    async def _build(self, table: str, column: str) -> None:
        async def run(handle: AsyncTable) -> None:
            schema = await handle.schema()
            if column not in schema.names:
                raise column_not_found(table, column)
            meta = await self.store.meta(table)
            request = meta.indexes.get(column)
            if request is None:
                return  # removed while the job was waiting
            rows = await handle.count_rows(f"{quote(column)} IS NOT NULL")
            options: dict[str, Any] = dict(request.params)
            if request.type in VECTOR_INDEXES:
                if rows == 0:
                    return
                options["distance_type"] = meta.metrics.get(column, DEFAULT_METRIC)
            log.info("building %s on '%s.%s', %d rows", request.type, table, column, rows)
            config = _CONFIGS[request.type](**options)
            name = f"{column}_{request.type}"
            await handle.create_index(column, config=config, replace=True, name=name)
            # Lance keeps an index of another type beside the new one.
            for index in await handle.list_indices():
                if index.columns == [column] and index.name != name:
                    await handle.drop_index(index.name)

            def trained(meta: TableMeta) -> TableMeta:
                current = meta.indexes.get(column)
                # Another request may have arrived meanwhile; its own job will follow.
                if current and (current.type, current.params) == (request.type, request.params):
                    current.trained_rows = rows
                return meta

            await self.store.update_meta(table, trained)

        await self.store.mutate(table, run)

    async def _optimize(self, table: str, keep_seconds: float | None) -> dict[str, int]:
        asked = dt.timedelta(seconds=keep_seconds) if keep_seconds else None
        commits = self._commits[table]

        file_bytes = self.settings.file_bytes

        async def run(handle: AsyncTable) -> "list[OptimizeStats]":
            # A dict, despite its type; the class it should be also takes [].
            size = cast(dict[str, Any], await handle.stats())
            row_bytes = size["total_bytes"] // max(1, size["num_rows"])
            options: CompactionOptions = {
                "target_rows_per_fragment": file_rows(row_bytes, file_bytes),
                "max_source_bytes": int(CLEANING_FILES * file_bytes),
            }
            keep = asked or self.store.retention(table)
            runs = [await handle.optimize(cleanup_older_than=keep, compaction_options=options)]
            files = size["fragment_stats"]
            if runs[0].compaction.fragments_removed == 0 and (
                files["num_small_fragments"] > 1 or size["num_deleted_rows"]
            ):
                # Lance does nothing when its first merge exceeds the limit, such as a
                # large file with deleted rows: that one is worth rewriting whole.
                del options["max_source_bytes"]
                runs.append(
                    await handle.optimize(cleanup_older_than=keep, compaction_options=options)
                )
            return runs

        runs = await self.store.mutate(table, run)
        self._commits[table] -= commits
        return {
            "files_merged": sum(stats.compaction.fragments_removed for stats in runs),
            "versions_deleted": sum(stats.prune.old_versions_removed for stats in runs),
            "bytes_freed": sum(stats.prune.bytes_removed for stats in runs),
        }

    async def _states(self, table: str) -> list[ColumnState]:
        handle = await self.store.table(table)
        meta = await self.store.meta(table)
        built = await self._built(handle)
        total = await handle.count_rows()
        states = []
        for field in await handle.schema():
            vector = is_vector(field.type)
            request = meta.indexes.get(field.name)
            type_, unindexed = built.get(field.name, (None, 0))
            if not (vector or request or type_):
                continue
            state = ColumnState(field.name, vector, 0, request, type_, unindexed)
            if vector:
                # Counting the filled rows makes Lance read the whole column, nulls rebuilt as
                # full vectors: gigabytes for a large table, even an empty column. The table's
                # row count costs nothing and is never smaller, so the exact one is needed
                # only when that count alone would call for a build.
                state.rows = total
                if decide(state, self.settings) == "build":
                    state.rows = await handle.count_rows(f"{quote(field.name)} IS NOT NULL")
            states.append(state)
        return states

    async def _built(self, handle: AsyncTable) -> dict[str, tuple[str, int]]:
        """Type and number of uncovered rows of the indexes Lance has, by column."""
        names = {name.replace("_", ""): name for name in _CONFIGS}
        found = {}
        for index in await handle.list_indices():
            if len(index.columns) == 1:
                plain = index.index_type.lower().replace("_", "")
                found[index.columns[0]] = (names.get(plain, plain), index.num_unindexed_rows or 0)
        return found

    async def _record(self, table: str, column: str, request: IndexRequest | None) -> None:
        def change(meta: TableMeta) -> TableMeta:
            if request is None:
                meta.indexes.pop(column, None)
            else:
                meta.indexes[column] = request
            return meta

        await self.store.update_meta(table, change)

    async def _prewarm_all(self) -> None:
        try:
            for table in await self.store.names():
                await self._prewarm(table)
        except Exception as exc:
            log.warning("prewarm: %s", translate(exc))

    async def _prewarm(self, table: str) -> None:
        """Load vector indexes into memory, so the next search need not wait for S3."""
        try:
            handle = await self.store.table(table)
            for index in await handle.list_indices():
                if index.index_type.lower().startswith(("ivf", "hnsw")):
                    await handle.prewarm_index(index.name)
        except Exception as exc:
            log.warning("cannot prewarm '%s': %s", table, translate(exc))

    def _forget(self, table: str, column: str | None) -> None:
        for key in [k for k in self._failures if k[0] == table and column in (None, k[1])]:
            del self._failures[key]
        if column is None:
            self._commits.pop(table, None)
            self._checked.discard(table)
            self._cleaning_failures.pop(table, None)
            self._small_files.pop(table, None)
