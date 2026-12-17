"""Vector search, browsing and counting. Only reads."""

import asyncio
import base64
import logging
import math
import time
from typing import Any

import numpy as np
import pyarrow as pa
from lancedb.table import AsyncTable
from pydantic import Field, model_validator

from ascalon import metrics
from ascalon.errors import AscalonError, translate, translate_filter
from ascalon.schema import (
    DEFAULT_METRIC,
    Body,
    Row,
    check_vector,
    is_vector,
    literal,
    quote,
    validate_rows,
)
from ascalon.store import Store, TableMeta, column_not_found

log = logging.getLogger(__name__)

SLOW_SEARCH = 1.0  # seconds
HINT_EVERY = 600.0  # seconds between two checks of the same vector
_hinted: dict[tuple[str, str], float] = {}  # when each vector was last checked


class SearchRequest(Body):
    """A vector search when `query` or `key` is given, otherwise a listing of rows."""

    vector: str | None = None
    query: list[float] | None = None
    key: int | str | None = None
    filter: str | None = None
    select: list[str] | None = None
    limit: int = Field(10, ge=1, le=10_000)
    offset: int = Field(0, ge=0)
    nprobes: int | None = Field(None, ge=1)
    refine_factor: int | None = Field(None, ge=1)
    exact: bool = False

    @model_validator(mode="after")
    def _consistent(self) -> "SearchRequest":
        if self.query is not None and self.key is not None:
            raise ValueError("give either query or key, not both")
        if self.vector is not None and self.query is None and self.key is None:
            raise ValueError("a vector search needs a query or a key")
        return self


async def search(store: Store, name: str, request: SearchRequest) -> list[Row]:
    metrics.SEARCHES.inc()
    table, meta = await store.table(name), await store.meta(name)
    schema = await table.schema()
    columns = selection(request.select, schema)
    conditions = [f"({request.filter})"] if request.filter else []

    query = table.query()
    vector = None
    if request.query is not None or request.key is not None:
        vector = _vector_column(name, request.vector, schema)
        metric = meta.metrics.get(vector, DEFAULT_METRIC)
        if request.key is not None:
            target, condition = await _vector_of(table, meta, schema, vector, request.key)
            conditions.append(condition)
        else:
            try:
                target = check_vector(request.query, schema.field(vector).type, metric)
            except ValueError as exc:
                raise AscalonError(422, "invalid_request", f"query: {exc}") from None
        query = query.nearest_to(target).column(vector).distance_type(metric)
        if request.nprobes is not None:
            query = query.nprobes(request.nprobes)
        if request.refine_factor is not None:
            query = query.refine_factor(request.refine_factor)
        if request.exact:
            query = query.bypass_vector_index()
        columns = [*columns, "_distance"]
    if conditions:
        query = query.where(" AND ".join(conditions))
    started = time.monotonic()
    try:
        found = await query.select(columns).limit(request.limit).offset(request.offset).to_arrow()
    except Exception as exc:
        raise (translate_filter if request.filter else translate)(exc) from exc
    if vector is not None and not request.exact:
        took = time.monotonic() - started
        await _hint_if_slow(table, name, vector, took, time.monotonic())
    return [{name: plain(value) for name, value in row.items()} for row in found.to_pylist()]


async def _hint_if_slow(table: AsyncTable, name: str, vector: str, took: float, now: float) -> None:
    """Say, now and then, that a slow search compared every row because nobody indexed them.

    Indexing a vector stays a choice: this only points at it.
    """
    if took < SLOW_SEARCH or now - _hinted.get((name, vector), -math.inf) < HINT_EVERY:
        return
    _hinted[(name, vector)] = now  # indexed or not, check again only after a while
    try:
        indices = await table.list_indices()
    except Exception:
        return  # a hint is not worth failing a search that found its rows
    if any(index.columns == [vector] for index in indices):
        return
    log.warning(
        "a search on '%s.%s' took %.1f s: the vector has no index, so it compared every row."
        " PUT /tables/%s/indexes/%s builds one.",
        name,
        vector,
        took,
        name,
        vector,
    )


async def search_batch(store: Store, name: str, requests: list[SearchRequest]) -> list[list[Row]]:
    """Run searches side by side; one that fails fails the whole batch."""

    async def one(position: int, request: SearchRequest) -> list[Row]:
        try:
            return await search(store, name, request)
        except AscalonError as exc:
            message = f"search {position}: {exc.message}"
            raise AscalonError(exc.status, exc.code, message) from exc

    return await asyncio.gather(*(one(i, request) for i, request in enumerate(requests)))


class GetRequest(Body):
    keys: list[int | str] = Field(max_length=10_000)
    select: list[str] | None = None


async def get_rows(store: Store, name: str, request: GetRequest) -> list[Row | None]:
    """One result per key, in the same order: its row, or None if no row has it."""
    table, meta = await store.table(name), await store.meta(name)
    schema = await table.schema()
    columns = selection(request.select, schema)
    key = _checked_key(meta, schema, request.keys)
    wanted = set(request.keys)
    if not wanted:
        return []
    metrics.SEARCHES.inc()
    condition = f"{quote(key)} IN ({', '.join(map(literal, wanted))})"
    query = table.query().where(condition).select(list(dict.fromkeys([key, *columns])))
    try:
        found = await query.limit(len(wanted)).to_arrow()
    except Exception as exc:
        raise translate(exc) from exc
    rows = {row[key]: {c: plain(row[c]) for c in columns} for row in found.to_pylist()}
    return [rows.get(value) for value in request.keys]


async def count(store: Store, name: str, filter: str | None) -> int:
    table = await store.table(name)
    try:
        return await table.count_rows(filter)
    except Exception as exc:
        raise translate_filter(exc) from exc


def selection(select: list[str] | None, schema: pa.Schema) -> list[str]:
    if not select:
        return [field.name for field in schema if not is_vector(field.type)]
    if unknown := set(select) - set(schema.names):
        raise AscalonError(422, "invalid_request", f"select: no such column '{min(unknown)}'")
    return list(dict.fromkeys(select))


def _vector_column(table: str, wanted: str | None, schema: pa.Schema) -> str:
    vectors = [field.name for field in schema if is_vector(field.type)]
    if wanted is None:
        if len(vectors) != 1:
            message = f"say which vector to search: the table has {len(vectors)}"
            raise AscalonError(422, "invalid_request", message)
        return vectors[0]
    if wanted not in vectors:
        raise column_not_found(table, wanted)
    return wanted


def _checked_key(meta: TableMeta, schema: pa.Schema, values: list[int | str]) -> str:
    """The key column, once sure that the table has one and that these values suit it."""
    if meta.key is None:
        raise AscalonError(409, "key_required", f"set the key of table '{meta.name}' first")
    validate_rows([{meta.key: value} for value in values], schema, meta.key, {})
    return meta.key


async def _vector_of(
    table: AsyncTable, meta: TableMeta, schema: pa.Schema, vector: str, value: int | str
) -> tuple[np.ndarray, str]:
    """The vector of one row, and the condition that leaves this row out."""
    key = f"{quote(_checked_key(meta, schema, [value]))} {{}} {literal(value)}"
    found = await table.query().where(key.format("=")).select([vector]).limit(1).to_arrow()
    if not found.num_rows:
        raise AscalonError(404, "row_not_found", f"no row has the key {value!r}")
    row = found.column(vector)[0].as_py()
    if row is None:
        raise AscalonError(409, "vector_missing", f"row {value!r} has no '{vector}' vector")
    return np.array(row, np.float32), key.format("!=")


def plain(value: Any) -> Any:
    """Replace what JSON cannot hold: NaN and infinity by null, bytes by base64."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, list):
        return [plain(item) for item in value]
    if isinstance(value, dict):
        return {name: plain(item) for name, item in value.items()}
    return value
