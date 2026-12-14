import asyncio

import pytest

from ascalon.batcher import Batcher
from ascalon.errors import AscalonError
from ascalon.schema import TableSpec, VectorSpec

VECTOR = [1.0, 2.0, 3.0, 4.0]


@pytest.fixture
async def batcher(make_settings, store):
    batcher = Batcher(store, make_settings(batch_max_wait=0.05))
    yield batcher
    await batcher.close()


async def create(store, key_type="int64"):
    columns = {"id": key_type, "artist": "string", "year": "int32"}
    vectors = {"image": {"dim": 4}, "text": {"dim": 4}}
    body = {"name": "t", "key": "id", "columns": columns, "vectors": vectors}
    await store.create(TableSpec.model_validate(body))


async def read(store):
    found = await (await store.table("t")).query().to_arrow()
    return {row.pop("id"): row for row in found.to_pylist()}


async def test_partial_update_keeps_other_fields(store, batcher):
    await create(store)
    await batcher.submit("t", [{"id": 1, "artist": "Monet", "image": VECTOR}], wait=True)
    assert await batcher.submit("t", [{"id": 1, "text": VECTOR}], wait=True) == "saved"
    await batcher.submit("t", [{"id": 1, "year": 1900}], wait=True)
    row = (await read(store))[1]
    assert row == {"artist": "Monet", "year": 1900, "image": VECTOR, "text": VECTOR}


async def test_partial_insert_leaves_other_fields_null(store, batcher):
    await create(store)
    await batcher.submit("t", [{"id": 1, "text": VECTOR}, {"id": 2}], wait=True)
    rows = await read(store)
    assert rows[1] == {"artist": None, "year": None, "image": None, "text": VECTOR}
    assert rows[2] == {"artist": None, "year": None, "image": None, "text": None}


async def test_key_alone_changes_nothing(store, batcher):
    await create(store)
    await batcher.submit("t", [{"id": 1, "artist": "Monet"}], wait=True)
    await batcher.submit("t", [{"id": 1}], wait=True)
    assert (await read(store))[1]["artist"] == "Monet"


async def test_explicit_null_clears_columns_and_vectors(store, batcher):
    await create(store)
    full = [{"id": i, "artist": "Monet", "image": VECTOR} for i in (1, 2)]
    await batcher.submit("t", full, wait=True)
    other = [4.0, 3.0, 2.0, 1.0]
    changes = [
        {"id": 1, "artist": None, "image": None},
        {"id": 2, "artist": "Manet", "image": other},
    ]
    await batcher.submit("t", changes, wait=True)
    rows = await read(store)
    assert (rows[1]["artist"], rows[1]["image"]) == (None, None)
    assert (rows[2]["artist"], rows[2]["image"]) == ("Manet", other)


async def test_key_with_a_quote(store, batcher):
    await create(store, "string")
    await batcher.submit("t", [{"id": "O'Brien", "year": 1}, {"id": "x"}], wait=True)
    await batcher.submit("t", [{"id": "O'Brien", "year": 2}], wait=True)
    assert (await read(store))["O'Brien"]["year"] == 2
    assert await batcher.delete("t", ["O'Brien", "absent"], None) == 1
    assert set(await read(store)) == {"x"}


async def test_delete_applies_to_rows_queued_before_it(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=60))
    await batcher.submit("t", [{"id": i, "year": i} for i in range(10)], wait=False)
    assert await batcher.delete("t", [0, 1], None) == 2
    await batcher.submit("t", [{"id": 10, "year": 10}], wait=False)
    assert await batcher.delete("t", None, "year > 8") == 2
    assert set(await read(store)) == set(range(2, 9))


async def test_bad_deletes(store, batcher):
    await create(store)
    cases = [(None, None), ([1], "year = 1"), (["text"], None), (None, "nope = 1"), (None, " ")]
    for keys, filter in cases:
        with pytest.raises(AscalonError) as e:
            await batcher.delete("t", keys, filter)
        assert e.value.status == 422
        assert e.value.code == ("invalid_filter" if filter == "nope = 1" else e.value.code)
    assert await batcher.delete("t", [], None) == 0


async def test_delete_while_the_table_is_busy(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=0, write_timeout=0.2))
    release = asyncio.Event()

    async def hold(_):
        await release.wait()

    holder = asyncio.create_task(store.mutate("t", hold))
    await asyncio.sleep(0)
    assert await batcher.submit("t", [{"id": 1}], wait=True) == "queued"
    with pytest.raises(AscalonError) as e:
        await batcher.delete("t", [1], None)
    assert e.value.code == "table_busy"
    release.set()
    await holder
    await batcher.flush("t")
    assert set(await read(store)) == {1}


async def test_column_dropped_with_rows_queued(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=60))
    await batcher.submit("t", [{"id": 1, "artist": "Monet", "year": 1}], wait=False)
    await store.drop_column("t", "artist", vector=False)
    assert batcher.pending("t") == 0
    assert (await read(store))[1] == {"year": 1, "image": None, "text": None}


async def test_table_dropped_with_rows_queued(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=60))
    waiting = asyncio.create_task(batcher.submit("t", [{"id": 1}], wait=True))
    while not batcher.pending("t"):  # noqa: ASYNC110
        await asyncio.sleep(0.01)
    await store.drop("t")
    with pytest.raises(AscalonError) as e:
        await waiting
    assert e.value.code == "table_not_found"
    await create(store)
    await batcher.flush("t")
    assert await read(store) == {}


async def test_dates_are_stored(store, batcher):
    await create(store)
    await store.add_column("t", "seen", "timestamp")
    await batcher.submit("t", [{"id": 1, "seen": "2020-01-01T10:00:00+02:00"}], wait=True)
    table = await store.table("t")
    assert await table.count_rows("seen = timestamp '2020-01-01 08:00:00'") == 1


async def test_rows_checked_before_and_after_a_column_drop_are_all_saved(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=60))
    store.before_change = None  # the first row arrives just after the flush of the drop
    await batcher.submit("t", [{"id": 1, "artist": "Monet", "year": 1}], wait=False)
    await store.drop_column("t", "artist", vector=False)
    await batcher.submit("t", [{"id": 2, "year": 2}], wait=False)
    await batcher.flush("t")
    assert {key: row["year"] for key, row in (await read(store)).items()} == {1: 1, 2: 2}


async def test_vector_replaced_while_rows_are_queued(store, make_settings):
    await create(store)
    batcher = Batcher(store, make_settings(batch_max_wait=60))
    store.before_change = None
    await batcher.submit("t", [{"id": 1, "year": 1, "image": VECTOR}], wait=False)
    await store.drop_column("t", "image", vector=True)
    await store.add_vector("t", "image", VectorSpec(dim=2))
    await batcher.submit("t", [{"id": 2, "image": [1, 2]}], wait=False)
    await batcher.flush("t")
    rows = await read(store)
    assert (rows[1]["year"], rows[1]["image"]) == (1, None)
    assert rows[2]["image"] == [1.0, 2.0]
