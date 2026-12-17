from types import SimpleNamespace

import pyarrow as pa
import pytest
from pydantic import ValidationError

from ascalon.config import Settings
from ascalon.indexer import ColumnState, Indexer, decide, needs_cleaning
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
