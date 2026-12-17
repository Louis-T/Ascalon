"""Access to the tables on S3, and the one place where they are changed.

Garage ignores the condition Lance uses to make commits safe, so two commits at
the same time silently lose acknowledged rows. Every change must therefore go
through `Store.mutate`, which lets one change at a time reach a table.
"""

import asyncio
import datetime as dt
import json
import time
from collections import OrderedDict, defaultdict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import lancedb
import pyarrow as pa
import pyarrow.compute as pc
from lancedb.db import AsyncConnection
from lancedb.index import BTree
from lancedb.table import AsyncTable
from pydantic import BaseModel, field_validator

from ascalon.config import Settings
from ascalon.errors import AscalonError, is_missing
from ascalon.schema import (
    DEFAULT_METRIC,
    TableSpec,
    VectorSpec,
    arrow_type,
    is_vector,
    literal,
    type_name,
    vector_type,
)

REGISTRY = "_ascalon"
REGISTRY_SCHEMA = pa.schema([(name, pa.string()) for name in ("name", "key", "metrics", "indexes")])

SNAPSHOTS = 16  # handles on old versions kept open, for all tables together


class IndexRequest(BaseModel):
    """An index someone asked for.

    `trained_rows` is the number of rows it was built on, None until it is built.
    """

    type: str
    params: dict[str, int] = {}
    trained_rows: int | None = None


class TableMeta(BaseModel):
    """What Lance does not record about a table."""

    name: str
    key: str | None = None
    metrics: dict[str, str] = {}
    indexes: dict[str, IndexRequest] = {}

    @field_validator("indexes")
    @classmethod
    def _forget_refusals(cls, indexes: dict[str, IndexRequest]) -> dict[str, IndexRequest]:
        """Drop the "none" that once turned automatic indexing off: there is none left."""
        return {column: request for column, request in indexes.items() if request.type != "none"}


@dataclass(frozen=True)
class Snapshot:
    """A table as it was at one version.

    `created` is the time of that version, in microseconds. Versions start at 1 again
    when a table is dropped and made again: only the time tells the two apart.
    """

    table: AsyncTable
    version: int
    created: int


def table_not_found(name: str) -> AscalonError:
    return AscalonError(404, "table_not_found", f"table '{name}' does not exist")


def column_not_found(table: str, column: str) -> AscalonError:
    return AscalonError(404, "column_not_found", f"table '{table}' has no such column '{column}'")


def cursor_expired(table: str) -> AscalonError:
    message = f"the rows of table '{table}' this cursor was reading are gone; start again"
    return AscalonError(410, "cursor_expired", message)


class Store:
    def __init__(self, db: AsyncConnection, settings: Settings, session: lancedb.Session) -> None:
        self.db = db
        self.session = session
        self.settings = settings
        # One handle per table, shared by everyone. A handle only sees commits made
        # through it, so a second one would miss rows that were reported as saved.
        self._tables: dict[str, AsyncTable] = {}
        self._opening: dict[str, asyncio.Task[AsyncTable]] = {}
        # Only a cache, the least recently used first.
        self._snapshots: OrderedDict[tuple[str, int], Snapshot] = OrderedDict()
        # When each version was created, and when a snapshot of it was last asked for.
        self._reads: dict[tuple[str, int], tuple[int, float]] = {}
        self._metas: dict[str, TableMeta] = {}
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._running: set[asyncio.Task] = set()
        # Called before a column is dropped, so rows waiting to be saved go first.
        self.before_change: Callable[[str], Awaitable[None]] | None = None
        # Called with the table, and the column unless the whole table went, as soon as
        # it is gone and before its name can be used again.
        self.on_drop: list[Callable[[str, str | None], None]] = []

    @classmethod
    async def open(cls, settings: Settings) -> "Store":
        session = lancedb.Session(index_cache_size_bytes=settings.index_cache_bytes)
        db = await lancedb.connect_async(
            settings.s3_uri, storage_options=settings.storage_options(), session=session
        )
        store = cls(db, settings, session)
        await store._load_registry()
        return store

    async def close(self) -> None:
        """Give the changes in progress a few seconds, then disconnect."""
        if self._running:
            await asyncio.wait(self._running, timeout=5)
        self.db.close()

    async def names(self) -> list[str]:
        return [name for name in await self._all_names() if not name.startswith("_")]

    async def table(self, name: str) -> AsyncTable:
        if name.startswith("_"):
            raise table_not_found(name)
        return await self._open(name)

    async def snapshot(self, name: str, version: int | None = None) -> Snapshot:
        """The table at a version, by default the current one, whatever changes later.

        It has its own handle: checking out the shared one would move every request.
        """
        shared = await self.table(name)  # refuses unknown and hidden tables
        if version is None:
            version = await shared.version()
        if kept := self._snapshots.get((name, version)):
            self._snapshots.move_to_end((name, version))
            self._reads[name, version] = (kept.created, time.monotonic())
            return kept
        snapshot = await self._open_snapshot(name, version)
        self._forget_old_reads()
        self._reads[name, version] = (snapshot.created, time.monotonic())
        # Not kept if the table may have been dropped and made again in the meantime.
        if self._tables.get(name) is shared:
            self._snapshots[name, version] = snapshot
            if len(self._snapshots) > SNAPSHOTS:
                self._snapshots.popitem(last=False)
        return snapshot

    async def _open_snapshot(self, name: str, version: int) -> Snapshot:
        try:
            table = await self.db.open_table(name)
            await table.checkout(version)
            versions = await table.list_versions()
        except Exception as exc:
            if isinstance(exc, ValueError) and "was not found" in str(exc):  # dropped just now
                raise table_not_found(name) from None
            if "no longer exists" in str(exc) or is_missing(exc):
                raise cursor_expired(name) from None
            raise
        for found in versions:
            if found["version"] == version:
                created = int(found["timestamp"].timestamp() * 1_000_000)
                return Snapshot(table, version, created)
        raise cursor_expired(name)  # cleaned just now

    def retention(self, name: str) -> dt.timedelta:
        """The age from which the versions of a table can be deleted.

        Longer than the setting while a scroll reads an older version: one that had been
        current for long when the scroll started. After a restart this is known again
        from the next page on.
        """
        keep = self.settings.version_retention
        self._forget_old_reads()
        for (table, _), (created, _) in self._reads.items():
            if table == name:
                keep = max(keep, time.time() - created / 1_000_000 + 1)
        return dt.timedelta(seconds=keep)

    def _forget_old_reads(self) -> None:
        limit = time.monotonic() - self.settings.version_retention
        for key in [key for key, (_, last) in self._reads.items() if last < limit]:
            del self._reads[key]

    def forget_snapshot(self, name: str, version: int) -> None:
        self._snapshots.pop((name, version), None)

    async def mutate[T](
        self,
        name: str,
        change: Callable[[AsyncTable], Awaitable[T]],
        timeout: float | None = None,
    ) -> T:
        """Run one change to a table, alone. `timeout` limits the wait, not the change."""
        await self.table(name)  # refuses unknown and hidden tables
        return await self._change(name, change, timeout)

    async def _change[T](
        self,
        name: str,
        change: Callable[[AsyncTable], Awaitable[T]],
        timeout: float | None = None,
    ) -> T:
        async def run() -> T:
            return await change(await self._open(name))

        return await self._alone(name, run, timeout)

    async def meta(self, name: str) -> TableMeta:
        await self.table(name)
        return self._metas.get(name) or TableMeta(name=name)

    async def save_meta(self, meta: TableMeta) -> None:
        await self.update_meta(meta.name, lambda _: meta)

    async def update_meta(self, name: str, change: Callable[[TableMeta], TableMeta]) -> None:
        """Replace a registry entry with `change(current)`; concurrent updates all apply."""

        async def upsert(registry: AsyncTable) -> None:
            meta = change((self._metas.get(name) or TableMeta(name=name)).model_copy(deep=True))
            row = {
                "name": name,
                "key": meta.key,
                "metrics": json.dumps(meta.metrics),
                "indexes": json.dumps({k: v.model_dump() for k, v in meta.indexes.items()}),
            }
            data = pa.Table.from_pylist([row], schema=REGISTRY_SCHEMA)
            merge = registry.merge_insert("name")
            await merge.when_matched_update_all().when_not_matched_insert_all().execute(data)
            self._metas[name] = meta

        await self._change(REGISTRY, upsert)

    async def describe(self, name: str) -> dict[str, Any]:
        table, meta = await self.table(name), await self.meta(name)
        schema = await table.schema()
        return {
            "name": name,
            "key": meta.key,
            "rows": await table.count_rows(),
            "columns": {f.name: type_name(f.type) for f in schema if not is_vector(f.type)},
            "vectors": {
                f.name: {
                    "dim": f.type.list_size,
                    "metric": meta.metrics.get(f.name, DEFAULT_METRIC),
                }
                for f in schema
                if is_vector(f.type)
            },
        }

    async def create(self, spec: TableSpec) -> None:
        async def run() -> None:
            if spec.name in await self._all_names():
                raise AscalonError(409, "table_exists", f"table '{spec.name}' already exists")
            indexes = {
                c: IndexRequest(type=i.type, params=i.params) for c, i in spec.indexes.items()
            }
            # Registered first: an entry without a table is harmless and removed at
            # startup, while a table without its entry would have lost its key.
            await self.save_meta(
                TableMeta(
                    name=spec.name,
                    key=spec.key,
                    metrics={n: v.metric for n, v in spec.vectors.items()},
                    indexes=indexes | {spec.key: IndexRequest(type="btree", trained_rows=0)},
                )
            )
            try:
                table = await self.db.create_table(spec.name, schema=spec.arrow_schema())
            except Exception:
                await self._forget(spec.name)
                raise
            await table.create_index(spec.key, config=BTree())
            self._invalidate(spec.name)
            self._tables[spec.name] = table

        await self._alone(spec.name, run, self.settings.write_timeout)

    async def drop(self, name: str) -> None:
        async def run(_: AsyncTable) -> None:
            await self.db.drop_table(name)
            self._invalidate(name)
            self._dropped(name, None)
            await self._forget(name)

        await self.table(name)
        await self.mutate(name, run, self.settings.write_timeout)

    async def set_key(self, name: str, key: str) -> None:
        async def run(table: AsyncTable) -> None:
            if (await self.meta(name)).key is not None:
                raise AscalonError(409, "key_already_set", f"table '{name}' already has a key")
            schema = await table.schema()
            if key not in schema.names:
                raise column_not_found(name, key)
            if schema.field(key).type not in (pa.int64(), pa.string()):
                raise AscalonError(422, "invalid_key", "the key must be int64 or string")
            values = (await table.query().select([key]).to_arrow()).column(key)
            if values.null_count or pc.count_distinct(values).as_py() != len(values):  # pyright: ignore[reportAttributeAccessIssue]
                raise AscalonError(422, "invalid_key", f"'{key}' has null or repeated values")
            await table.create_index(key, config=BTree())

            def keyed(meta: TableMeta) -> TableMeta:
                meta.key = key
                meta.indexes[key] = IndexRequest(type="btree", trained_rows=len(values))
                return meta

            await self.update_meta(name, keyed)

        await self.mutate(name, run, self.settings.write_timeout)

    async def add_column(self, name: str, column: str, kind: str) -> None:
        async def run(table: AsyncTable) -> None:
            await self._add_field(table, pa.field(column, arrow_type(kind)))

        await self.mutate(name, run, self.settings.write_timeout)

    async def add_vector(self, name: str, vector: str, spec: VectorSpec) -> None:
        def measured(meta: TableMeta) -> TableMeta:
            meta.metrics[vector] = spec.metric
            meta.indexes.pop(vector, None)
            return meta

        async def run(table: AsyncTable) -> None:
            await self._check_absent(table, vector)
            # Metric first: a vector without one would silently use the default.
            await self.update_meta(name, measured)
            await self._add_field(table, pa.field(vector, vector_type(spec.dim)))

        await self.mutate(name, run, self.settings.write_timeout)

    async def drop_column(self, name: str, column: str, *, vector: bool) -> None:
        def forgotten(meta: TableMeta) -> TableMeta:
            meta.metrics.pop(column, None)
            meta.indexes.pop(column, None)
            return meta

        async def run(table: AsyncTable) -> None:
            schema = await table.schema()
            if column not in schema.names or is_vector(schema.field(column).type) != vector:
                raise column_not_found(name, column)
            if column == (await self.meta(name)).key:
                raise AscalonError(422, "key_required", "the key cannot be dropped")
            await table.drop_columns([column])
            self._dropped(name, column)
            await self.update_meta(name, forgotten)

        await self.table(name)
        if self.before_change:
            await self.before_change(name)
        await self.mutate(name, run, self.settings.write_timeout)

    def _dropped(self, name: str, column: str | None) -> None:
        for callback in self.on_drop:
            callback(name, column)

    async def _add_field(self, table: AsyncTable, field: pa.Field) -> None:
        await self._check_absent(table, field.name)
        await table.add_columns(field)

    async def _check_absent(self, table: AsyncTable, column: str) -> None:
        if column in (await table.schema()).names:
            raise AscalonError(409, "column_exists", f"column '{column}' already exists")

    async def _forget(self, name: str) -> None:
        await self._change(REGISTRY, lambda registry: registry.delete(f"name = {literal(name)}"))
        self._metas.pop(name, None)

    async def _alone[T](
        self, name: str, run: Callable[[], Awaitable[T]], timeout: float | None
    ) -> T:
        lock = self._locks[name]
        try:
            async with asyncio.timeout(timeout):
                await lock.acquire()
        except TimeoutError:
            message = f"table '{name}' is being changed, probably by an index build; try later"
            raise AscalonError(409, "table_busy", message) from None

        async def locked() -> T:
            try:
                return await run()
            except AscalonError:
                raise  # refused before any commit
            except BaseException:
                # The commit may have reached S3 anyway: read the table afresh next time.
                self._invalidate(name)
                raise
            finally:
                lock.release()

        # In its own task, so a caller that goes away cannot interrupt a commit
        # and let the next change start beside it.
        task = asyncio.create_task(locked())
        self._running.add(task)
        task.add_done_callback(self._running.discard)
        return await asyncio.shield(task)

    async def _open(self, name: str) -> AsyncTable:
        while name not in self._tables:
            opening = self._opening.get(name)
            if opening is None:
                opening = asyncio.create_task(self._open_fresh(name))
                self._opening[name] = opening
            table = await asyncio.shield(opening)
            # Skipped if the table changed while it was being opened: then open it again.
            if self._opening.get(name) is opening:
                del self._opening[name]
                self._tables[name] = table
        return self._tables[name]

    async def _open_fresh(self, name: str) -> AsyncTable:
        try:
            return await self.db.open_table(name)
        except BaseException as exc:
            if self._opening.get(name) is asyncio.current_task():
                del self._opening[name]
            if isinstance(exc, ValueError) and "was not found" in str(exc):
                raise table_not_found(name) from None
            raise

    def _invalidate(self, name: str) -> None:
        """Forget the handles of a table, even one that is still being opened."""
        for key in [key for key in self._snapshots if key[0] == name]:
            del self._snapshots[key]
        self._tables.pop(name, None)
        self._opening.pop(name, None)

    async def _all_names(self) -> list[str]:
        return sorted([name async for name in self.db.list_tables()])

    async def _load_registry(self) -> None:
        existing = await self._all_names()
        if REGISTRY not in existing:
            await self.db.create_table(REGISTRY, schema=REGISTRY_SCHEMA)
        registry = await self._open(REGISTRY)
        for row in (await registry.query().to_arrow()).to_pylist():
            self._metas[row["name"]] = TableMeta(
                name=row["name"],
                key=row["key"],
                metrics=json.loads(row["metrics"]),
                indexes=json.loads(row["indexes"]),
            )
        for name in self._metas.keys() - set(existing):
            await self._forget(name)
        await self._change(REGISTRY, lambda table: table.optimize())
