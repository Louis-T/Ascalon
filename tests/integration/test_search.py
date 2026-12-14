import numpy as np
import pyarrow as pa
import pytest
from pydantic import ValidationError

from ascalon.batcher import Batcher
from ascalon.errors import AscalonError
from ascalon.schema import TableSpec
from ascalon.search import GetRequest, SearchRequest, count, get_rows, search


@pytest.fixture
async def batcher(make_settings, store):
    batcher = Batcher(store, make_settings(batch_max_wait=0))
    yield batcher
    await batcher.close()


async def create(store, vectors, key_type="int64"):
    body = {"name": "t", "key": "id", "columns": {"id": key_type, "year": "int32"}}
    await store.create(TableSpec.model_validate(body | {"vectors": vectors}))


async def ask(store, **request):
    return await search(store, "t", SearchRequest.model_validate(request))


async def ids(store, **request):
    return [row["id"] for row in await ask(store, **request)]


async def refused(call, status, code):
    with pytest.raises(AscalonError) as e:
        await call
    assert (e.value.status, e.value.code) == (status, code)


@pytest.fixture
async def points(store, batcher):
    """Keys 0 to 9 at (key, 0); key 10 has no vector."""
    await create(store, {"image": {"dim": 2, "metric": "l2"}})
    rows = [{"id": i, "year": 1900 + i, "image": [i, 0]} for i in range(10)]
    await batcher.submit("t", [*rows, {"id": 10, "year": 1910}], wait=True)


@pytest.mark.parametrize(
    ("metric", "order"), [("l2", [1, 2, 3]), ("cosine", [2, 1, 3]), ("dot", [3, 2, 1])]
)
async def test_nearest_first_for_each_metric(store, batcher, metric, order):
    await create(store, {"image": {"dim": 2, "metric": metric}})
    rows = [
        {"id": 1, "image": [1, 0.1]},
        {"id": 2, "image": [3, 0]},
        {"id": 3, "image": [10, 10]},
    ]
    await batcher.submit("t", rows, wait=True)
    assert await ids(store, query=[1, 0]) == order


async def test_rows_without_a_vector_never_appear(store, points):
    assert sorted(await ids(store, query=[0, 0], limit=100)) == list(range(10))


async def test_filter_applies_before_the_search(store, points):
    assert await ids(store, query=[0, 0], filter="year >= 1907", limit=2) == [7, 8]


async def test_empty_vector_column(store, batcher):
    await create(store, {"image": {"dim": 2}})
    await batcher.submit("t", [{"id": 1}], wait=True)
    assert await ask(store, query=[1, 0]) == []


async def test_search_by_key_leaves_that_row_out(store, points):
    assert await ids(store, key=4, limit=2) in ([3, 5], [5, 3])
    assert await ids(store, key=4, filter="year > 1904 OR year = 1900", limit=1) == [5]
    await refused(ask(store, key=99), 404, "row_not_found")
    await refused(ask(store, key=10), 409, "vector_missing")


async def test_key_with_a_quote(store, batcher):
    await create(store, {"image": {"dim": 2}}, "string")
    rows = [{"id": "O'Brien", "image": [1, 0]}, {"id": "x", "image": [1, 1]}]
    await batcher.submit("t", rows, wait=True)
    assert await ids(store, key="O'Brien") == ["x"]
    await refused(ask(store, key=5), 422, "invalid_row")


async def test_selected_fields(store, points):
    row = (await ask(store, query=[3, 0], limit=1))[0]
    assert row == {"id": 3, "year": 1903, "_distance": 0.0}
    row = (await ask(store, query=[3, 0], limit=1, select=["image"]))[0]
    assert row == {"image": [3.0, 0.0], "_distance": 0.0}
    assert (await ask(store, filter="id = 3"))[0] == {"id": 3, "year": 1903}
    await refused(ask(store, select=["nope"]), 422, "invalid_request")


async def test_browsing_returns_every_row_once(store, points):
    pages = [await ids(store, limit=4, offset=offset) for offset in (0, 4, 8, 12)]
    assert sorted(key for page in pages for key in page) == list(range(11))
    assert [len(page) for page in pages] == [4, 4, 3, 0]


async def test_offset_in_a_vector_search(store, points):
    assert await ids(store, query=[0, 0], limit=2, offset=3) == [3, 4]


async def test_which_vector(store, batcher):
    await create(store, {"a": {"dim": 2}, "b": {"dim": 3}})
    await batcher.submit("t", [{"id": 1, "b": [1, 2, 3]}], wait=True)
    assert await ids(store, vector="b", query=[1, 2, 3]) == [1]
    await refused(ask(store, query=[1, 2, 3]), 422, "invalid_request")
    await refused(ask(store, vector="c", query=[1, 2, 3]), 404, "column_not_found")
    await refused(ask(store, vector="year", query=[1]), 404, "column_not_found")


async def test_bad_searches(store, points):
    await refused(ask(store, query=[1, 2, 3]), 422, "invalid_request")
    await refused(ask(store, query=[1, float("nan")]), 422, "invalid_request")
    await refused(ask(store, query=[1, 2], filter="year >> 3"), 422, "invalid_filter")
    await refused(ask(store, filter="nope = 3"), 422, "invalid_filter")
    for bad in ({"query": [1, 2], "key": 1}, {"limit": 0}, {"limit": 10_001}, {"vector": "a"}):
        with pytest.raises(ValidationError):
            SearchRequest.model_validate(bad)


async def test_count(store, points):
    assert await count(store, "t", None) == 11
    assert await count(store, "t", "image is null") == 1
    await refused(count(store, "t", "nope = 1"), 422, "invalid_filter")


async def get(store, keys, **request):
    return await get_rows(store, "t", GetRequest.model_validate({"keys": keys, **request}))


async def test_get_one_result_per_key(store, points):
    row = {i: {"id": i, "year": 1900 + i} for i in (2, 7, 10)}
    assert await get(store, [7, 99, 2, 7, 10]) == [row[7], None, row[2], row[7], row[10]]
    assert await get(store, [98, 99]) == [None, None]
    assert await get(store, []) == []


async def test_get_selected_fields(store, points):
    found = await get(store, [3, 99, 10], select=["image"])
    assert found == [{"image": [3.0, 0.0]}, None, {"image": None}]
    await refused(get(store, [1], select=["nope"]), 422, "invalid_request")


async def test_get_many_rows(store, batcher):
    await create(store, {})
    await batcher.submit("t", [{"id": i} for i in range(12_000)], wait=True)
    keys = list(range(11_999, 1_999, -1))
    found = await get(store, keys)
    assert [row["id"] for row in found if row] == keys
    with pytest.raises(ValidationError):
        GetRequest.model_validate({"keys": list(range(10_001))})


async def test_get_by_text_key(store, batcher):
    await create(store, {}, "string")
    await batcher.submit("t", [{"id": "O'Brien"}, {"id": "x"}], wait=True)
    found = await get(store, ["O'Brien", "') OR true --"], select=["id"])
    assert found == [{"id": "O'Brien"}, None]
    await refused(get(store, [5]), 422, "invalid_row")


async def test_get_needs_a_key(store):
    await store.db.create_table("t", pa.table({"id": [1]}))
    await refused(get(store, [1]), 409, "key_required")


async def test_zero_query_with_cosine(store, batcher):
    await create(store, {"image": {"dim": 2}})
    await refused(ask(store, query=[0, 0]), 422, "invalid_request")


async def test_values_json_cannot_hold(store):
    data = pa.table({"id": [1], "x": [np.nan], "raw": [b"\xff"]})
    await store.db.create_table("t", data)
    assert await ask(store) == [{"id": 1, "x": None, "raw": "/w=="}]
