import pyarrow as pa
import pytest
from pydantic import ValidationError

from ascalon.errors import AscalonError
from ascalon.schema import TableSpec, VectorSpec
from ascalon.store import Store


def spec(name="t", vectors=0, **values) -> TableSpec:
    return TableSpec.model_validate(
        {
            "name": name,
            "key": "id",
            "columns": {"id": "int64", "artist": "string", "tags": "list<string>"},
            "vectors": {f"v{i}": {"dim": 4} for i in range(vectors)},
        }
        | values
    )


async def refused(call, status, code):
    with pytest.raises(AscalonError) as e:
        await call
    assert (e.value.status, e.value.code) == (status, code)


async def fill(store: Store, count=10):
    rows = pa.table({"id": pa.array(range(count), pa.int64())})
    await store.mutate("t", lambda t: t.add(rows))


@pytest.mark.parametrize("vectors", [0, 1, 3])
async def test_create(store, vectors):
    await store.create(spec(vectors=vectors))
    info = await store.describe("t")
    assert info["key"] == "id"
    assert info["rows"] == 0
    assert info["columns"] == {"id": "int64", "artist": "string", "tags": "list<string>"}
    assert info["vectors"] == {f"v{i}": {"dim": 4, "metric": "cosine"} for i in range(vectors)}
    indices = await (await store.table("t")).list_indices()
    assert [i.columns for i in indices] == [["id"]]


async def test_duplicate_name(store):
    await store.create(spec())
    await refused(store.create(spec()), 409, "table_exists")


async def test_create_then_reopen(store, settings):
    await store.create(spec(vectors=1, indexes={"artist": {"type": "bitmap"}}))
    again = await Store.open(settings)
    meta = await again.meta("t")
    assert meta.metrics == {"v0": "cosine"}
    assert {k: v.type for k, v in meta.indexes.items()} == {"id": "btree", "artist": "bitmap"}
    await again.close()


async def test_drop_then_create_again(store):
    await store.create(spec(vectors=1))
    await store.drop("t")
    assert await store.names() == []
    await refused(store.table("t"), 404, "table_not_found")
    await refused(store.drop("t"), 404, "table_not_found")
    await store.create(spec())
    assert (await store.meta("t")).metrics == {}


async def test_vector_added_to_a_filled_table_is_null(store):
    await store.create(spec())
    await fill(store)
    await store.add_vector("t", "image", VectorSpec(dim=4, metric="dot"))
    assert (await store.describe("t"))["vectors"] == {"image": {"dim": 4, "metric": "dot"}}
    assert await (await store.table("t")).count_rows("image is null") == 10
    await refused(store.add_vector("t", "image", VectorSpec(dim=4)), 409, "column_exists")


async def test_every_column_type_can_be_added(store):
    await store.create(spec())
    await fill(store)
    types = ["string", "int32", "int64", "float32", "float64", "bool", "timestamp", "date"]
    types += ["list<string>", "list<int32>", "list<int64>"]
    for i, kind in enumerate(types):
        await store.add_column("t", f"c{i}", kind)
        assert await (await store.table("t")).count_rows(f"c{i} is null") == 10
        assert (await store.describe("t"))["columns"][f"c{i}"] == kind


async def test_drop_column_also_drops_its_index_request(store):
    await store.create(spec(vectors=1, indexes={"artist": {"type": "btree"}}))
    await store.drop_column("t", "artist", vector=False)
    assert "artist" not in (await store.describe("t"))["columns"]
    assert set((await store.meta("t")).indexes) == {"id"}
    await store.drop_column("t", "v0", vector=True)
    assert (await store.meta("t")).metrics == {}


async def test_columns_that_cannot_be_dropped(store):
    await store.create(spec(vectors=1))
    await refused(store.drop_column("t", "id", vector=False), 422, "key_required")
    await refused(store.drop_column("t", "nope", vector=False), 404, "column_not_found")
    await refused(store.drop_column("t", "v0", vector=False), 404, "column_not_found")
    await refused(store.drop_column("t", "artist", vector=True), 404, "column_not_found")


async def test_set_key_on_a_table_made_elsewhere(store):
    data = pa.table({"id": [1, 2, 3], "twice": ["a", "a", "b"], "gap": ["a", None, "b"]})
    await store.db.create_table("t", data)
    assert (await store.describe("t"))["key"] is None
    await refused(store.set_key("t", "twice"), 422, "invalid_key")
    await refused(store.set_key("t", "gap"), 422, "invalid_key")
    await refused(store.set_key("t", "nope"), 404, "column_not_found")
    await store.set_key("t", "id")
    assert (await store.describe("t"))["key"] == "id"
    await refused(store.set_key("t", "id"), 409, "key_already_set")


async def test_registry_forgets_tables_removed_elsewhere(store, settings):
    await store.create(spec(vectors=1))
    await store.db.drop_table("t")
    again = await Store.open(settings)
    await again.db.create_table("t", schema=pa.schema([("id", pa.int64())]))
    assert (await again.meta("t")).key is None
    await again.close()


def test_bad_column_names_are_refused():
    with pytest.raises(ValidationError):
        spec(columns={"id": "int64", "a b": "string"})
