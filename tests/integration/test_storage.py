import asyncio
from datetime import timedelta

import pyarrow as pa
import pytest

from ascalon import storage
from ascalon.errors import AscalonError
from ascalon.schema import TableSpec
from ascalon.storage import SpaceUsed


@pytest.fixture
async def filled(store):
    """Table "t" with one version that is old, and an empty table "e"."""
    for name in ("t", "e"):
        await store.create(TableSpec(name=name, key="id", columns={"id": "int64"}))
    for start in (0, 50_000):
        data = pa.table({"id": pa.array(range(start, start + 50_000), pa.int64())})
        await store.mutate("t", lambda table, data=data: table.add(data))
    await store.mutate("t", lambda table: table.delete("id < 90000"))
    await store.mutate("t", lambda table: table.optimize(cleanup_older_than=timedelta(days=1)))


def by_name(found):
    return {table["name"]: table for table in found["tables"]}


async def test_space_used(store, settings, filled):
    found = await SpaceUsed(store, settings).get()
    tables = by_name(found)
    assert tables.keys() == {"t", "e"}
    table = tables["t"]
    stats = await (await store.table("t")).stats()
    assert table["used_bytes"] == stats["total_bytes"]  # pyright: ignore[reportIndexIssue]
    assert table["other_bytes"] > table["used_bytes"]  # the rows deleted are still there
    assert table["bytes"] == table["used_bytes"] + table["other_bytes"]
    # The registry is counted, but is not a table people know.
    assert found["bytes"] > sum(table["bytes"] for table in found["tables"])
    assert found["files"] > sum(table["files"] for table in found["tables"])


async def test_space_after_a_full_cleaning(store, settings, filled):
    space = SpaceUsed(store, settings)
    before = by_name(await space.get())["t"]
    await store.mutate("t", lambda table: table.optimize(cleanup_older_than=timedelta(0)))
    after = by_name(await space.get(refresh=True))["t"]
    assert after["used_bytes"] == before["used_bytes"]
    assert after["other_bytes"] < before["other_bytes"] / 10


async def test_nothing_stored(store, settings):
    await store.db.drop_table("_ascalon")
    found = await SpaceUsed(store, settings).get()
    assert (found["bytes"], found["files"], found["tables"]) == (0, 0, [])


async def test_one_listing_serves_everyone(store, settings, filled, monkeypatch):
    listings = []
    original = storage.list_files

    def list_files(*args):
        listings.append(1)
        return original(*args)

    monkeypatch.setattr(storage, "list_files", list_files)
    space = SpaceUsed(store, settings)
    await asyncio.gather(*(space.get(refresh=True) for _ in range(5)))
    assert len(listings) == 1
    assert (await space.get())["age_seconds"] < 60
    assert len(listings) == 1
    await space.get(refresh=True)
    assert len(listings) == 2
    monkeypatch.setattr(storage, "KEPT", 0)
    await space.get()
    assert len(listings) == 3


async def test_unreadable_table_does_not_hide_the_others(store, settings, filled, monkeypatch):
    original = store.table

    async def table(name):
        if name == "t":
            raise RuntimeError("cannot read it")
        return await original(name)

    monkeypatch.setattr(store, "table", table)
    tables = by_name(await SpaceUsed(store, settings).get())
    assert tables["t"]["bytes"] > 0
    assert (tables["t"]["used_bytes"], tables["t"]["other_bytes"]) == (None, None)
    assert tables["e"]["used_bytes"] is not None


async def test_storage_failure_is_not_kept(store, settings, filled, monkeypatch):
    space = SpaceUsed(store, settings)
    with monkeypatch.context() as patch:
        patch.setattr(settings, "s3_endpoint", "http://127.0.0.1:1")
        with pytest.raises(AscalonError) as e:
            await space.get()
    assert (e.value.status, e.value.code) == (503, "storage_unavailable")
    assert (await space.get())["bytes"] > 0
