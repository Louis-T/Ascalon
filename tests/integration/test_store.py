import asyncio
from datetime import timedelta

import pyarrow as pa
import pytest

from ascalon.errors import AscalonError
from ascalon.store import SNAPSHOTS, IndexRequest, Store, TableMeta


def ids(*values: int) -> pa.Table:
    return pa.table({"id": pa.array(values, pa.int64())})


async def test_concurrent_writes_are_all_kept(store, ids_table):
    async def add(i):
        await store.mutate("t", lambda t, i=i: t.add(ids(i)))

    await asyncio.gather(*(add(i) for i in range(100)))
    assert await (await store.table("t")).count_rows() == 100


async def test_cancelled_caller_does_not_release_the_lock(store, ids_table):
    started, finish = asyncio.Event(), asyncio.Event()
    order = []

    async def slow(table):
        started.set()
        await finish.wait()
        await table.add(ids(1))
        order.append("first")

    async def second(table):
        order.append("second")

    caller = asyncio.create_task(store.mutate("t", slow))
    await started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    follower = asyncio.create_task(store.mutate("t", second))
    await asyncio.sleep(0.1)
    assert order == []
    finish.set()
    await follower
    assert order == ["first", "second"]
    assert await (await store.table("t")).count_rows() == 1


async def test_busy_table_times_out(store, ids_table):
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold(_):
        started.set()
        await finish.wait()

    async def noop(_):
        pass

    holder = asyncio.create_task(store.mutate("t", hold))
    await started.wait()
    with pytest.raises(AscalonError) as e:
        await store.mutate("t", noop, timeout=0.1)
    assert (e.value.status, e.value.code) == (409, "table_busy")
    finish.set()
    await holder
    await store.mutate("t", noop, timeout=0.1)


async def test_failed_change_releases_the_lock(store, ids_table):
    async def fail(_):
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await store.mutate("t", fail)
    await store.mutate("t", lambda t: t.add(ids(1)), timeout=1)


async def test_tables_do_not_block_each_other(store, ids_table):
    await store.db.create_table("other", schema=pa.schema([("id", pa.int64())]))
    started, finish = asyncio.Event(), asyncio.Event()

    async def hold(_):
        started.set()
        await finish.wait()

    holder = asyncio.create_task(store.mutate("t", hold))
    await started.wait()
    await store.mutate("other", lambda t: t.add(ids(1)), timeout=5)
    finish.set()
    await holder


async def test_registry_survives_reopen(store, ids_table, settings):
    meta = TableMeta(
        name="t",
        key="id",
        metrics={"image": "cosine"},
        indexes={"image": IndexRequest(type="ivf_pq", params={"m": 1}, trained_rows=5)},
    )
    await store.save_meta(meta)
    again = await Store.open(settings)
    assert await again.meta("t") == meta
    await again.close()


async def test_registry_table_is_hidden(store, ids_table):
    assert await store.names() == ["t"]
    with pytest.raises(AscalonError) as e:
        await store.table("_ascalon")
    assert (e.value.status, e.value.code) == (404, "table_not_found")


async def test_unknown_table(store):
    for call in (store.table("nope"), store.meta("nope")):
        with pytest.raises(AscalonError) as e:
            await call
        assert (e.value.status, e.value.code) == (404, "table_not_found")


async def test_table_made_elsewhere_has_no_key(store, ids_table):
    assert await store.meta("t") == TableMeta(name="t")


async def test_every_page_of_names_is_read(store):
    for i in range(25):
        await store.db.create_table(f"t{i:02}", schema=pa.schema([("id", pa.int64())]))
    assert len(await store.names()) == 25


async def test_first_opens_share_one_handle(store, ids_table):
    first, *others = await asyncio.gather(*(store.table("t") for _ in range(5)))
    assert all(table is first for table in others)


async def test_rows_saved_right_after_a_restart_are_visible(ids_table, settings):
    for i in range(10):
        store = await Store.open(settings)
        readers = [store.table("t") for _ in range(5)]
        await asyncio.gather(*readers, store.mutate("t", lambda t, i=i: t.add(ids(i))))
        assert await (await store.table("t")).count_rows() == i + 1
        await store.close()


async def test_refused_change_keeps_the_handle(store, ids_table):
    before = await store.table("t")

    async def refuse(_):
        raise AscalonError(409, "no", "no")

    with pytest.raises(AscalonError):
        await store.mutate("t", refuse)
    assert await store.table("t") is before


async def test_handle_outdated_while_opening_is_not_kept(store, ids_table, monkeypatch):
    opened, go_on = asyncio.Event(), asyncio.Event()
    original = store.db.open_table

    async def slow(name):
        table = await original(name)
        opened.set()
        await go_on.wait()
        return table

    monkeypatch.setattr(store.db, "open_table", slow)
    reader = asyncio.create_task(store.table("t"))
    await opened.wait()
    await store.db.drop_table("t")
    store._invalidate("t")
    go_on.set()
    with pytest.raises(AscalonError) as e:
        await reader
    assert e.value.code == "table_not_found"


async def test_registry_cannot_be_changed_by_name(store):
    with pytest.raises(AscalonError) as e:
        await store.mutate("_ascalon", lambda t: t.delete("true"))
    assert e.value.code == "table_not_found"


async def test_unknown_names_leave_nothing_behind(store):
    with pytest.raises(AscalonError):
        await store.mutate("nope", lambda t: t.delete("true"))
    assert "nope" not in store._locks


async def add(store, *values):
    await store.mutate("t", lambda table: table.add(ids(*values)))


async def test_snapshot_does_not_move(store, ids_table):
    await add(store, 1, 2, 3)
    first = await store.snapshot("t")
    await add(store, 4, 5)
    assert await first.table.count_rows() == 3
    assert await (await store.table("t")).count_rows() == 5
    store.forget_snapshot("t", first.version)
    again = await store.snapshot("t", first.version)
    assert (again.version, again.created) == (first.version, first.created)
    assert await again.table.count_rows() == 3
    assert await (await store.snapshot("t")).table.count_rows() == 5


async def test_snapshot_is_kept(store, ids_table):
    first = await store.snapshot("t")
    assert (await store.snapshot("t", first.version)).table is first.table
    store.forget_snapshot("t", first.version)
    assert (await store.snapshot("t", first.version)).table is not first.table


async def test_snapshot_of_a_cleaned_version(store, ids_table):
    await add(store, 1, 2, 3)
    old = (await store.snapshot("t")).version
    store.forget_snapshot("t", old)
    await store.mutate("t", lambda table: table.delete("id = 1"))
    await store.mutate("t", lambda table: table.optimize(cleanup_older_than=timedelta(0)))
    for version in (old, 999):
        with pytest.raises(AscalonError) as e:
            await store.snapshot("t", version)
        assert (e.value.status, e.value.code) == (410, "cursor_expired")


async def test_snapshot_after_a_drop(store, ids_table):
    await add(store, 1)
    old = await store.snapshot("t")
    await store.drop("t")
    await store.db.create_table("t", schema=pa.schema([("id", pa.int64())]))
    await add(store, 2)
    new = await store.snapshot("t", old.version)
    assert new.version == old.version
    assert new.created != old.created
    assert (await new.table.query().limit(10).to_arrow()).column("id").to_pylist() == [2]


async def test_many_snapshots(store, ids_table):
    versions = []
    for i in range(SNAPSHOTS + 4):
        await add(store, i)
        versions.append(await (await store.table("t")).version())
    found = await asyncio.gather(*(store.snapshot("t", version) for version in versions))
    counts = [await snapshot.table.count_rows() for snapshot in found]
    assert counts == list(range(1, SNAPSHOTS + 5))
    assert len(store._snapshots) == SNAPSHOTS


async def test_snapshot_of_the_registry(store):
    with pytest.raises(AscalonError) as e:
        await store.snapshot("_ascalon")
    assert e.value.code == "table_not_found"


async def test_snapshot_whose_files_are_being_deleted(store, ids_table, monkeypatch):
    class Vanishing:
        async def checkout(self, _):
            raise RuntimeError("lance error: Not found: t.lance/_versions/1.manifest")

    async def open_table(_):
        return Vanishing()

    await store.table("t")
    monkeypatch.setattr(store.db, "open_table", open_table)
    with pytest.raises(AscalonError) as e:
        await store.snapshot("t", 1)
    assert (e.value.status, e.value.code) == (410, "cursor_expired")
