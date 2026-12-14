import asyncio
from datetime import timedelta

import pytest
from pyarrow.fs import S3FileSystem
from stack import S3_ACCESS_KEY, S3_ENDPOINT, S3_SECRET_KEY

from ascalon.batcher import Batcher
from ascalon.errors import AscalonError
from ascalon.indexer import Indexer
from ascalon.schema import TableSpec
from ascalon.scroll import ScrollRequest, scroll
from ascalon.search import SearchRequest, search
from ascalon.store import Store


@pytest.fixture
async def batcher(make_settings, store):
    batcher = Batcher(store, make_settings(batch_max_wait=0))
    yield batcher
    await batcher.close()


@pytest.fixture
async def empty(store):
    await create(store)


@pytest.fixture
async def points(empty, batcher):
    """Keys 0 to 24, saved in 3 commits."""
    for keys in (range(10), range(10, 20), range(20, 25)):
        await save(batcher, keys)


async def create(store):
    body = {"name": "t", "key": "id", "columns": {"id": "int64", "year": "int32"}}
    vectors = {"image": {"dim": 2, "metric": "l2"}}
    await store.create(TableSpec.model_validate(body | {"vectors": vectors}))


async def save(batcher, keys, year=1900):
    rows = [{"id": i, "year": year, "image": [i, 0]} for i in keys]
    await batcher.submit("t", rows, wait=True)


async def ask(store, **request):
    return await scroll(store, "t", ScrollRequest.model_validate(request))


async def walk(store, between=None, **request):
    """Every page, as lists of rows. `between` runs after the first one."""
    page = await ask(store, **request)
    pages = [page["rows"]]
    if between:
        await between()
    while page["cursor"]:
        page = await ask(store, cursor=page["cursor"])
        pages.append(page["rows"])
    return pages


def keys_of(pages):
    return sorted(row["id"] for page in pages for row in page)


async def clean(store):
    """Rewrite the files, then delete every version but the last."""
    await store.mutate("t", lambda table: table.delete("id = 1"))
    await store.mutate("t", lambda table: table.optimize(cleanup_older_than=timedelta(0)))


async def expired(call):
    with pytest.raises(AscalonError) as e:
        await call
    assert (e.value.status, e.value.code) == (410, "cursor_expired")


async def test_every_row_once(store, points):
    pages = await walk(store, limit=10)
    assert [len(page) for page in pages] == [10, 10, 5]
    assert keys_of(pages) == list(range(25))


async def test_exact_multiple(store, empty, batcher):
    await save(batcher, range(20))
    assert [len(page) for page in await walk(store, limit=10)] == [10, 10]


async def test_empty_table(store, empty):
    assert await ask(store) == {"rows": [], "cursor": None}


async def test_changes_during_a_scroll(store, points, batcher):
    async def change():
        await save(batcher, range(100, 120))
        await save(batcher, [24], year=2000)
        await batcher.delete("t", list(range(5, 15)), None)
        await store.mutate("t", lambda table: table.optimize(cleanup_older_than=timedelta(days=1)))

    pages = await walk(store, change, limit=10)
    assert keys_of(pages) == list(range(25))
    assert {row["year"] for page in pages for row in page} == {1900}
    now = await search(store, "t", SearchRequest.model_validate({"limit": 100}))
    assert len(now) == 35
    assert {"id": 24, "year": 2000} in now


async def test_column_dropped_during_a_scroll(store, points):
    async def drop():
        await store.drop_column("t", "year", vector=False)

    pages = await walk(store, drop, limit=10)
    assert all(row.keys() == {"id", "year"} for page in pages for row in page)
    assert keys_of(pages) == list(range(25))


async def test_selected_fields(store, points):
    for page in await walk(store, limit=10):
        assert all(row.keys() == {"id", "year"} for row in page)
    for page in await walk(store, limit=10, select=["id", "image"]):
        assert all(row == {"id": row["id"], "image": [row["id"], 0]} for row in page)
    with pytest.raises(AscalonError) as e:
        await ask(store, select=["nope"])
    assert (e.value.status, e.value.code) == (422, "invalid_request")


async def test_resume_in_another_store(store, settings, points):
    cursor = (await ask(store, limit=10))["cursor"]
    other = await Store.open(settings)
    try:
        assert await ask(other, cursor=cursor) == await ask(store, cursor=cursor)
    finally:
        await other.close()


async def test_same_cursor_twice(store, points):
    cursor = (await ask(store, limit=10))["cursor"]
    page = await ask(store, cursor=cursor)
    assert len(page["rows"]) == 10
    assert await ask(store, cursor=cursor) == page


@pytest.mark.parametrize("kept", [True, False])
async def test_cleaned_version(store, points, kept):
    page = await ask(store, limit=10)
    if not kept:
        store._snapshots.clear()
    await clean(store)
    await expired(ask(store, cursor=page["cursor"]))


async def test_table_made_again(store, batcher):
    await create(store)
    await save(batcher, range(5))
    cursor = (await ask(store, limit=2))["cursor"]
    version = await (await store.table("t")).version()
    await store.drop("t")
    await create(store)
    await save(batcher, range(50, 55))
    assert await (await store.table("t")).version() == version
    await expired(ask(store, cursor=cursor))


async def test_files_deleted_before_their_version(store, settings, points):
    """What a page meets while its table is being dropped or cleaned."""
    cursor = (await ask(store, limit=10))["cursor"]
    s3 = S3FileSystem(
        access_key=S3_ACCESS_KEY,
        secret_key=S3_SECRET_KEY,
        endpoint_override=S3_ENDPOINT,
        region="garage",
    )
    s3.delete_dir_contents(f"{settings.s3_uri.removeprefix('s3://')}/t.lance/data")
    other = await Store.open(settings)  # has nothing in memory
    try:
        await expired(ask(other, cursor=cursor))
    finally:
        await other.close()


@pytest.mark.parametrize("keep", [None, 0.001])
async def test_automatic_cleaning_spares_a_scroll_in_progress(make_settings, store, points, keep):
    """Its version is older than the retention: the table had not changed for long."""
    settings = make_settings().model_copy(update={"version_retention": 2.0})
    store.settings = settings
    await asyncio.sleep(3)
    cursor = (await ask(store, limit=10))["cursor"]
    store._snapshots.clear()
    await store.mutate("t", lambda table: table.delete("id = 1"))
    indexer = Indexer(store, settings)
    await indexer._optimize("t", keep)
    if keep:  # asked for explicitly
        await expired(ask(store, cursor=cursor))
        return
    assert len((await ask(store, cursor=cursor))["rows"]) == 10
    store._snapshots.clear()
    await asyncio.sleep(3)  # abandoned for longer than the retention
    await store.mutate("t", lambda table: table.delete("id = 2"))
    await indexer._optimize("t", None)
    await expired(ask(store, cursor=cursor))
