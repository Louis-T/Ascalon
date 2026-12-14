"""Table definitions, the column types Ascalon knows, and the checks on incoming rows."""

import datetime as dt
import math
from collections.abc import Callable, Mapping
from typing import Annotated, Any, Literal

import numpy as np
import pyarrow as pa
from pydantic import BaseModel, ConfigDict, Field, model_validator

from ascalon.errors import AscalonError

type Row = dict[str, Any]
type Metric = Literal["cosine", "l2", "dot"]
type Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]
type ColumnType = Literal[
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
]
type MetadataIndex = Literal["btree", "bitmap", "label_list"]
type VectorIndex = Literal["ivf_pq", "ivf_flat", "ivf_rq", "ivf_hnsw_sq"]

DEFAULT_METRIC = "l2"  # Lance's default, for tables Ascalon did not create.
VECTOR_INDEXES = ("ivf_pq", "ivf_flat", "ivf_rq", "ivf_hnsw_sq")

_INDEX_PARAMS = {
    "ivf_pq": ("num_partitions", "num_sub_vectors"),
    "ivf_flat": ("num_partitions",),
    "ivf_rq": ("num_partitions",),
    "ivf_hnsw_sq": ("num_partitions", "m", "ef_construction"),
}

_ARROW_TYPES: dict[str, pa.DataType] = {
    "string": pa.string(),
    "int32": pa.int32(),
    "int64": pa.int64(),
    "float32": pa.float32(),
    "float64": pa.float64(),
    "bool": pa.bool_(),
    "timestamp": pa.timestamp("us", tz="UTC"),
    "date": pa.date32(),
    "list<string>": pa.list_(pa.string()),
    "list<int32>": pa.list_(pa.int32()),
    "list<int64>": pa.list_(pa.int64()),
}


class Body(BaseModel):
    """Base of everything callers send: unknown fields are mistakes."""

    model_config = ConfigDict(extra="forbid")


class VectorSpec(Body):
    dim: int = Field(ge=1, le=8192)
    metric: Metric = "cosine"


class IndexBody(Body):
    type: MetadataIndex | VectorIndex
    params: dict[str, Annotated[int, Field(ge=1)]] = {}

    @model_validator(mode="after")
    def _known_params(self) -> "IndexBody":
        allowed = _INDEX_PARAMS.get(self.type, ())
        if unknown := self.params.keys() - set(allowed):
            raise ValueError(f"an index of type {self.type} has no parameter '{min(unknown)}'")
        return self


class TableSpec(Body):
    name: Name
    key: str
    columns: dict[Name, ColumnType]
    vectors: dict[Name, VectorSpec] = {}
    indexes: dict[str, IndexBody] = {}

    @model_validator(mode="after")
    def _consistent(self) -> "TableSpec":
        if self.key not in self.columns:
            raise ValueError(f"key '{self.key}' is not one of the columns")
        if self.columns[self.key] not in ("int64", "string"):
            raise ValueError("the key must be int64 or string")
        if both := self.columns.keys() & self.vectors.keys():
            raise ValueError(f"'{min(both)}' is both a column and a vector")
        schema = self.arrow_schema()
        for column, index in self.indexes.items():
            if column not in schema.names:
                raise ValueError(f"index on unknown column '{column}'")
            check_index(column, index.type, schema.field(column).type, self.key)
        return self

    def arrow_schema(self) -> pa.Schema:
        columns = [
            pa.field(name, arrow_type(kind), nullable=name != self.key)
            for name, kind in self.columns.items()
        ]
        vectors = [pa.field(name, vector_type(v.dim)) for name, v in self.vectors.items()]
        return pa.schema(columns + vectors)


def arrow_type(name: str) -> pa.DataType:
    return _ARROW_TYPES[name]


def type_name(kind: pa.DataType) -> str:
    """The name of a column type; Arrow's own name when Ascalon has none."""
    return next((name for name, known in _ARROW_TYPES.items() if known == kind), str(kind))


def vector_type(dim: int) -> pa.DataType:
    return pa.list_(pa.float32(), dim)


def is_vector(kind: pa.DataType) -> bool:
    return pa.types.is_fixed_size_list(kind) and pa.types.is_floating(kind.value_type)


def index_fits(index: str, kind: pa.DataType) -> bool:
    if index in VECTOR_INDEXES:
        return is_vector(kind)
    if index == "label_list":
        return pa.types.is_list(kind)
    return not pa.types.is_nested(kind)


def check_index(column: str, index: str, kind: pa.DataType, key: str | None) -> None:
    if not index_fits(index, kind):
        raise ValueError(f"an index of type {index} does not suit column '{column}'")
    if column == key and index != "btree":
        raise ValueError("the key always has a btree index")


def quote(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def literal(value: str | int) -> str:
    return str(value) if isinstance(value, int) else "'" + value.replace("'", "''") + "'"


def validate_rows(
    rows: list[Row], schema: pa.Schema, key: str, metrics: Mapping[str, str]
) -> list[Row]:
    """Check every value and return the rows with dates parsed. Positions start at 0."""
    checks = {
        field.name: _checker(field.type, metrics.get(field.name, DEFAULT_METRIC))
        for field in schema
    }
    cleaned = []
    for position, row in enumerate(rows):
        column = key
        try:
            if row.get(key) is None:
                raise ValueError("the key is missing")
            clean = {}
            for column, value in row.items():
                if column not in checks:
                    raise ValueError("no such column")
                clean[column] = None if value is None else checks[column](value)
            cleaned.append(clean)
        except ValueError as exc:
            message = f"row {position}, '{column}': {exc}"
            raise AscalonError(422, "invalid_row", message) from None
    return cleaned


def to_arrow(rows: list[Row], schema: pa.Schema) -> pa.Table:
    """Build a table from checked rows that all have the same fields."""
    fields = [schema.field(name) for name in rows[0]]
    arrays = []
    for field in fields:
        values = [row[field.name] for row in rows]
        if is_vector(field.type):
            arrays.append(_vector_array(values, field.type))
        else:
            arrays.append(pa.array(values, field.type))
    return pa.Table.from_arrays(arrays, schema=pa.schema(fields))


def _vector_array(values: list[np.ndarray | None], kind: pa.DataType) -> pa.Array:
    flat = np.zeros((len(values), kind.list_size), np.float32)
    for i, value in enumerate(values):
        if value is not None:
            flat[i] = value
    items = pa.array(flat.reshape(-1)).cast(kind.value_type)
    missing = pa.array([value is None for value in values])
    return pa.FixedSizeListArray.from_arrays(items, type=kind, mask=missing)


def _checker(kind: pa.DataType, metric: str) -> Callable[[Any], Any]:
    """The function that checks one non-null value of a column."""
    if is_vector(kind):
        return lambda value: check_vector(value, kind, metric)
    if pa.types.is_list(kind):
        return _list(_checker(kind.value_type, metric))
    if pa.types.is_boolean(kind):
        return _boolean
    if pa.types.is_integer(kind):
        info = np.iinfo(kind.to_pandas_dtype())
        return lambda value: _integer(value, int(info.min), int(info.max))
    if pa.types.is_floating(kind):
        limit = float(np.finfo(kind.to_pandas_dtype()).max)
        return lambda value: _number(value, limit)
    if pa.types.is_string(kind) or pa.types.is_large_string(kind):
        return _text
    if pa.types.is_timestamp(kind):
        return _timestamp
    if pa.types.is_date32(kind):
        return _date
    return _unsupported


def _unsupported(_: Any) -> Any:
    raise ValueError("Ascalon cannot write this column type")


def _boolean(value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError("expected true or false")
    return value


def _integer(value: Any, low: int, high: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("expected an integer")
    if not low <= value <= high:
        raise ValueError("integer out of range")
    return value


def _number(value: Any, limit: float) -> float:
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError("expected a number")
    if not abs(value) <= limit:  # also false for NaN
        raise ValueError("number out of range")
    return float(value)


def _text(value: Any) -> str:
    if not isinstance(value, str):
        raise ValueError("expected text")
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("text is not valid Unicode") from None
    return value


def _timestamp(value: Any) -> dt.datetime:
    try:
        moment = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("expected an ISO 8601 date and time") from None
    return moment.replace(tzinfo=dt.UTC) if moment.tzinfo is None else moment.astimezone(dt.UTC)


def _date(value: Any) -> dt.date:
    try:
        return dt.date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError("expected an ISO 8601 date") from None


def _list(check: Callable[[Any], Any]) -> Callable[[Any], list[Any]]:
    def check_all(value: Any) -> list[Any]:
        if not isinstance(value, list):
            raise ValueError("expected a list")
        return [check(item) for item in value]

    return check_all


def check_vector(value: Any, kind: pa.DataType, metric: str) -> np.ndarray:
    """Return the vector as an array, or raise ValueError."""
    dim = kind.list_size
    if not isinstance(value, list):
        raise ValueError("expected a list of numbers")
    if len(value) != dim:
        raise ValueError(f"expected {dim} numbers, got {len(value)}")
    if not all(type(item) in (float, int) for item in value):
        raise ValueError("expected a list of numbers")
    with np.errstate(over="ignore"):
        try:
            vector = np.array(value, np.float32)
        except OverflowError:
            raise ValueError("number out of range") from None
    norm = float(np.linalg.norm(vector.astype(np.float64)))
    if not math.isfinite(norm):
        raise ValueError("numbers must be finite")
    if metric == "cosine" and norm == 0:
        raise ValueError("a vector of zeros has no cosine distance")
    return vector
