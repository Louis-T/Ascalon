import datetime as dt
from typing import Any

import pyarrow as pa
import pytest
from pydantic import ValidationError

from ascalon.errors import AscalonError
from ascalon.schema import (
    TableSpec,
    VectorSpec,
    arrow_type,
    index_fits,
    literal,
    quote,
    to_arrow,
    type_name,
    validate_rows,
    vector_type,
)

SCHEMA = pa.schema(
    [
        pa.field("id", pa.int64(), nullable=False),
        pa.field("name", arrow_type("string")),
        pa.field("year", arrow_type("int32")),
        pa.field("price", arrow_type("float32")),
        pa.field("sold", arrow_type("bool")),
        pa.field("seen", arrow_type("timestamp")),
        pa.field("day", arrow_type("date")),
        pa.field("tags", arrow_type("list<string>")),
        pa.field("cos", vector_type(3)),
        pa.field("l2", vector_type(3)),
    ]
)
METRICS = {"cos": "cosine", "l2": "l2"}


def check(*rows: dict[str, Any]) -> list[dict[str, Any]]:
    return validate_rows(list(rows), SCHEMA, "id", METRICS)


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "no key"},
        {"id": None},
        {"id": "1"},
        {"id": 1, "nope": 1},
        {"id": 1, "year": "1900"},
        {"id": 1, "year": 2**31},
        {"id": 1, "year": 1.5},
        {"id": 1, "year": True},
        {"id": 1, "sold": 1},
        {"id": 1, "price": "1"},
        {"id": 1, "price": float("nan")},
        {"id": 1, "price": 1e300},
        {"id": 1, "name": 3},
        {"id": 1, "name": "\ud800"},
        {"id": 1, "seen": "yesterday"},
        {"id": 1, "day": "2020-13-01"},
        {"id": 1, "tags": "a"},
        {"id": 1, "tags": ["a", 1]},
        {"id": 1, "tags": ["a", None]},
        {"id": 1, "l2": [1.0, 2.0]},
        {"id": 1, "l2": [1.0, 2.0, "3"]},
        {"id": 1, "l2": [1.0, 2.0, None]},
        {"id": 1, "l2": [[1.0], [2.0], [3.0]]},
        {"id": 1, "l2": [1.0, 2.0, float("nan")]},
        {"id": 1, "l2": [1.0, 2.0, float("inf")]},
        {"id": 1, "l2": [1.0, 2.0, 1e300]},
        {"id": 1, "l2": "abc"},
        {"id": 1, "cos": [0.0, 0.0, 0.0]},
    ],
)
def test_bad_row_is_refused_with_its_position(bad):
    with pytest.raises(AscalonError) as e:
        check({"id": 0}, bad)
    assert (e.value.status, e.value.code) == (422, "invalid_row")
    assert "row 1" in e.value.message


def test_good_rows():
    rows = check(
        {"id": 1, "l2": [0, 0, 0], "cos": None, "price": 3, "tags": []},
        {"id": 2, "seen": "2020-01-01T10:00:00+02:00", "day": "2020-01-02"},
        {"id": 3, "seen": "2020-01-01T10:00:00Z"},
        {"id": 4, "seen": "2020-01-01T10:00:00"},
    )
    assert rows[1]["seen"] == dt.datetime(2020, 1, 1, 8, tzinfo=dt.UTC)
    assert rows[1]["day"] == dt.date(2020, 1, 2)
    assert rows[2]["seen"] == rows[3]["seen"] == dt.datetime(2020, 1, 1, 10, tzinfo=dt.UTC)


def test_to_arrow_keeps_nulls_and_types():
    rows = check({"id": 1, "l2": [1, 2, 3], "tags": ["a"]}, {"id": 2, "l2": None, "tags": None})
    table = to_arrow(rows, SCHEMA)
    assert table.schema.names == ["id", "l2", "tags"]
    assert table.schema.field("l2").type == vector_type(3)
    assert table.to_pylist() == [
        {"id": 1, "l2": [1.0, 2.0, 3.0], "tags": ["a"]},
        {"id": 2, "l2": None, "tags": None},
    ]


@pytest.mark.parametrize(
    "name",
    [
        "string",
        "int32",
        "int64",
        "float32",
        "float64",
        "bool",
        "timestamp",
        "date",
        "list<string>",
        "list<int32>",
        "list<int64>",
    ],
)
def test_type_names_round_trip(name):
    assert type_name(arrow_type(name)) == name


def test_sql_quoting():
    assert literal("O'Brien") == "'O''Brien'"
    assert literal(5) == "5"
    assert quote("order") == "`order`"


def spec(**values: Any) -> TableSpec:
    base: dict[str, Any] = {
        "name": "t",
        "key": "id",
        "columns": {"id": "int64", "name": "string"},
        "vectors": {"image": {"dim": 8}},
    }
    return TableSpec.model_validate(base | values)


def test_spec_defaults():
    assert spec().vectors["image"] == VectorSpec(dim=8, metric="cosine")
    assert spec(vectors={}).vectors == {}


@pytest.mark.parametrize(
    "bad",
    [
        {"name": "_hidden"},
        {"name": "Upper"},
        {"name": "a" * 64},
        {"key": "missing"},
        {"columns": {"id": "float32"}},
        {"columns": {"id": "int64", "x": "varchar"}},
        {"columns": {"id": "int64", "_distance": "float32"}},
        {"columns": {"id": "int64", "image": "string"}},
        {"vectors": {"image": {"dim": 0}}},
        {"vectors": {"image": {"dim": 8193}}},
        {"vectors": {"image": {"dim": 8, "metric": "manhattan"}}},
        {"indexes": {"nope": {"type": "btree"}}},
        {"indexes": {"name": {"type": "ivf_pq"}}},
        {"indexes": {"image": {"type": "btree"}}},
        {"indexes": {"id": {"type": "bitmap"}}},
        {"surprise": 1},
    ],
)
def test_bad_spec_is_refused(bad):
    with pytest.raises(ValidationError):
        spec(**bad)


def test_index_fits():
    assert index_fits("label_list", arrow_type("list<string>"))
    assert not index_fits("btree", arrow_type("list<string>"))
    assert index_fits("ivf_pq", vector_type(8))
    assert not index_fits("bitmap", vector_type(8))
