import pytest
from pydantic import ValidationError

from ascalon.config import Settings
from ascalon.indexer import ColumnState, decide, needs_cleaning
from ascalon.schema import IndexBody
from ascalon.store import IndexRequest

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
        (vector(99_999), "nothing"),
        (vector(100_000), "build"),
        (vector(1_000_000, asked("none")), "nothing"),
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
