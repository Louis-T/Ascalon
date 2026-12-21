import asyncio
import datetime as dt

import numpy as np
import pytest

from ascalon.batcher import Batcher
from ascalon.errors import AscalonError
from ascalon.indexer import Indexer
from ascalon.schema import IndexBody, TableSpec
from ascalon.search import SearchRequest, search
from ascalon.store import Store

DIM = 16


@pytest.fixture
def small(make_settings):
    """Limits low enough to be reached by small tables."""
    return make_settings(batch_max_wait=0, unindexed_rows_limit=200, maintenance_interval=3600)


@pytest.fixture
async def batcher(store, small):
    batcher = Batcher(store, small)
    yield batcher
    await batcher.close()


@pytest.fixture
async def indexer(store, small, batcher):
    indexer = Indexer(store, small)
    batcher.on_commit = indexer.on_commit
    yield indexer
    await indexer.close()


async def create(store, name="t", **values):
    body = {
        "name": name,
        "key": "id",
        "columns": {"id": "int64", "year": "int32", "tags": "list<string>"},
        "vectors": {"image": {"dim": DIM}},
    }
    await store.create(TableSpec.model_validate(body | values))


def rows(count, first=0):
    vectors = np.random.default_rng(first).random((count, DIM)).tolist()
    return [
        {"id": first + i, "year": i % 50, "tags": [f"t{i % 5}"], "image": v}
        for i, v in enumerate(vectors)
    ]


async def settle(indexer):
    await indexer.reconcile()
    await indexer.wait_idle()


def files_of(indexer, monkeypatch, file_bytes):
    """Make the indexer's cleanings aim at files of `file_bytes`."""
    settings = indexer.settings.model_copy(update={"file_bytes": file_bytes})
    monkeypatch.setattr(indexer, "settings", settings)


async def refused(call, status, code):
    with pytest.raises(AscalonError) as e:
        await call
    assert (e.value.status, e.value.code) == (status, code)


@pytest.mark.parametrize(
    ("column", "type", "params"),
    [
        ("year", "btree", {}),
        ("year", "bitmap", {}),
        ("tags", "label_list", {}),
        ("image", "ivf_pq", {"num_partitions": 2, "num_sub_vectors": 4}),
        ("image", "ivf_flat", {"num_partitions": 2}),
        ("image", "ivf_rq", {}),
        ("image", "ivf_hnsw_sq", {"num_partitions": 1, "m": 8, "ef_construction": 50}),
    ],
)
async def test_every_type_builds(store, batcher, indexer, column, type, params):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    job = await indexer.request("t", column, IndexBody(type=type, params=params))
    assert job.status in ("queued", "running")
    await indexer.wait_idle()
    assert (indexer.job(job.id).status, indexer.job(job.id).error) == ("done", None)
    status = (await indexer.status("t"))[column]
    assert status == {
        "type": type,
        "params": params,
        "state": "ready",
        "unindexed_rows": 0,
        "error": None,
    }


async def test_changing_the_type_replaces_the_index(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    for type in ("btree", "bitmap"):
        await indexer.request("t", "year", IndexBody(type=type))
        await indexer.wait_idle()
    indices = await (await store.table("t")).list_indices()
    assert [i.index_type for i in indices if i.columns == ["year"]] == ["Bitmap"]


async def test_bad_requests(store, indexer):
    await create(store)
    await refused(indexer.request("t", "year", IndexBody(type="ivf_pq")), 422, "invalid_request")
    await refused(indexer.request("t", "image", IndexBody(type="btree")), 422, "invalid_request")
    await refused(indexer.request("t", "nope", IndexBody(type="btree")), 404, "column_not_found")
    await refused(indexer.remove("t", "id"), 422, "key_required")
    await refused(indexer.remove("t", "nope"), 404, "column_not_found")
    await refused(indexer.remove("t", "year"), 404, "index_not_found")
    await refused(indexer.remove("t", "image"), 404, "index_not_found")


async def test_vector_is_not_indexed_unless_asked(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(600), wait=True)
    await settle(indexer)
    assert "image" not in await indexer.status("t")


async def test_removed_vector_index_stays_removed(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(600), wait=True)
    await indexer.request("t", "image", IndexBody(type="ivf_pq"))
    await indexer.wait_idle()
    await indexer.remove("t", "image")
    await batcher.submit("t", rows(10, first=600), wait=True)
    await settle(indexer)
    assert "image" not in await indexer.status("t")
    await indexer.request("t", "image", IndexBody(type="ivf_flat"))
    await indexer.wait_idle()
    assert (await indexer.status("t"))["image"]["state"] == "ready"


async def test_removed_requested_index_stays_removed(store, batcher, indexer):
    await create(store)
    await indexer.request("t", "year", IndexBody(type="btree"))
    await indexer.wait_idle()
    await indexer.remove("t", "year")
    await batcher.submit("t", rows(10), wait=True)
    await settle(indexer)
    assert set(await indexer.status("t")) == {"id"}


async def test_requested_vector_index_waits_for_rows(store, batcher, indexer):
    await create(store, indexes={"image": {"type": "ivf_flat"}})
    await settle(indexer)
    assert (await indexer.status("t"))["image"]["state"] == "pending"
    await batcher.submit("t", rows(20), wait=True)
    await settle(indexer)
    assert (await indexer.status("t"))["image"]["state"] == "ready"


async def test_missing_index_is_built_after_a_restart(store, batcher, settings, small):
    await create(store, indexes={"year": {"type": "bitmap"}, "image": {"type": "ivf_flat"}})
    await batcher.submit("t", rows(50), wait=True)
    again = await Store.open(settings)
    indexer = Indexer(again, small)
    await settle(indexer)
    status = await indexer.status("t")
    assert {name: s["state"] for name, s in status.items()} == dict.fromkeys(
        ("id", "year", "image"), "ready"
    )
    await indexer.close()
    await again.close()


async def test_rows_added_after_a_build_are_found_then_indexed(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    await indexer.request("t", "image", IndexBody(type="ivf_pq"))
    await settle(indexer)  # also brings the index of the key up to date
    added = rows(199, first=1000)
    await batcher.submit("t", added, wait=True)
    await settle(indexer)
    assert (await indexer.status("t"))["image"]["unindexed_rows"] == 199
    request = SearchRequest.model_validate(
        {"query": added[5]["image"], "limit": 1, "refine_factor": 10}
    )
    assert (await search(store, "t", request))[0]["id"] == 1005
    await batcher.submit("t", rows(1, first=2000), wait=True)
    await settle(indexer)
    assert (await indexer.status("t"))["image"]["unindexed_rows"] == 0


async def test_failed_build_is_reported_and_not_retried_in_a_loop(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    bad = IndexBody(type="ivf_pq", params={"num_sub_vectors": 7})  # 16 is not divisible by 7
    job = await indexer.request("t", "image", bad)
    await indexer.wait_idle()
    assert indexer.job(job.id).status == "failed"
    assert (await indexer.status("t"))["image"]["state"] == "failed"
    await batcher.submit("t", rows(1, first=900), wait=True)
    await settle(indexer)
    assert [job.id for job in indexer.jobs() if job.kind == "index"] == [job.id]


async def test_one_job_at_a_time_and_no_duplicates(store, batcher, indexer):
    for name in ("t", "u"):
        await create(store, name)
        await batcher.submit(name, rows(300), wait=True)
    jobs = [await indexer.request(name, "year", IndexBody(type="btree")) for name in ("t", "u")]
    again = await indexer.request("u", "year", IndexBody(type="btree"))
    assert again.id == jobs[1].id
    await indexer.wait_idle()
    first, second = (indexer.job(job.id) for job in jobs)
    assert first.finished_at and second.started_at
    assert first.finished_at <= second.started_at


async def test_optimize(store, batcher, indexer):
    await create(store)
    for i in range(5):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    job = await indexer.optimize("t")
    await indexer.wait_idle()
    assert indexer.job(job.id).status == "done"
    stats = await (await store.table("t")).stats()
    assert stats["fragment_stats"]["num_fragments"] == 1
    await refused(indexer.optimize("nope"), 404, "table_not_found")


async def test_many_commits_are_compacted(store, make_settings, batcher):
    await create(store)
    indexer = Indexer(store, make_settings(compact_after_commits=3))
    batcher.on_commit = indexer.on_commit
    for i in range(3):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    await settle(indexer)
    assert [job.kind for job in indexer.jobs()] == ["optimize"]
    await indexer.close()


async def test_dropped_table_is_forgotten(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    bad = IndexBody(type="ivf_pq", params={"num_sub_vectors": 7})
    await indexer.request("t", "image", bad)
    await indexer.wait_idle()
    await store.drop("t")
    await create(store, indexes={"image": {"type": "ivf_pq"}})
    await batcher.submit("t", rows(500), wait=True)
    await settle(indexer)
    assert (await indexer.status("t"))["image"]["state"] == "ready"


async def test_writes_wait_for_a_build_and_searches_do_not(store, batcher, indexer, monkeypatch):
    await create(store)
    await batcher.submit("t", rows(300), wait=True)
    building, finish = asyncio.Event(), asyncio.Event()
    table = await store.table("t")
    original = type(table).create_index

    async def slow(self, *args, **kwargs):
        building.set()
        await finish.wait()
        return await original(self, *args, **kwargs)

    monkeypatch.setattr(type(table), "create_index", slow)
    await indexer.request("t", "year", IndexBody(type="btree"))
    await building.wait()
    assert (await indexer.status("t"))["year"]["state"] == "building"
    writing = asyncio.create_task(batcher.submit("t", [{"id": 5000}], wait=True))
    assert len(await search(store, "t", SearchRequest.model_validate({"key": 1, "limit": 5}))) == 5
    assert not writing.done()
    finish.set()
    assert await writing == "saved"
    await indexer.wait_idle()


async def test_optimize_reports_its_result(store, batcher, indexer):
    await create(store)
    for i in range(5):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    job = await indexer.optimize("t")
    await indexer.wait_idle()
    assert job.result == {"files_merged": 5, "versions_deleted": 0, "bytes_freed": 0}


async def test_optimize_leaves_large_files_alone(store, batcher, indexer, monkeypatch):
    # Merging new rows into the large files would rewrite the whole table every time.
    await create(store)
    await batcher.submit("t", rows(100), wait=True)
    for i in range(5):
        await batcher.submit("t", rows(10, first=100 + i * 10), wait=True)
    stats = await (await store.table("t")).stats()
    row_bytes = stats["total_bytes"] // stats["num_rows"]
    files_of(indexer, monkeypatch, 50 * row_bytes)  # 100 rows is large
    job = await indexer.optimize("t")
    await indexer.wait_idle()
    assert job.result is not None
    assert job.result["files_merged"] == 5
    assert (await (await store.table("t")).count_rows()) == 150


async def test_merged_files_stay_when_the_average_row_size_moves(
    store, batcher, indexer, monkeypatch
):
    # A target that grew by one row made every file merged before it small again.
    await create(store)
    for i in range(20):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    stats = await (await store.table("t")).stats()
    row_bytes = stats["total_bytes"] // stats["num_rows"]
    files_of(indexer, monkeypatch, 40 * row_bytes)
    first = await indexer.optimize("t")
    await indexer.wait_idle()
    assert first.result is not None
    assert first.result["files_merged"] == 20
    await batcher.submit("t", rows(10, first=200), wait=True)
    await batcher.submit("t", rows(10, first=210), wait=True)
    files_of(indexer, monkeypatch, 41 * row_bytes)
    second = await indexer.optimize("t")
    await indexer.wait_idle()
    assert second.result is not None
    assert second.result["files_merged"] <= 3  # the two new ones, and the rest of the last
    assert (await (await store.table("t")).count_rows()) == 220


async def test_a_cleaning_rewrites_a_limited_amount(store, batcher, indexer, monkeypatch):
    await create(store)
    for i in range(10):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    stats = await (await store.table("t")).stats()
    row_bytes = stats["total_bytes"] // stats["num_rows"]
    files_of(indexer, monkeypatch, 40 * row_bytes)  # 32 rows a file
    monkeypatch.setattr("ascalon.indexer.CLEANING_FILES", 45 / 40)
    merged = []
    for _ in range(5):
        job = await indexer.optimize("t")
        await indexer.wait_idle()
        assert job.result is not None
        merged.append(job.result["files_merged"])
    assert 0 < max(merged) < 10
    assert sum(merged) >= 10
    assert merged[-1] == 0
    assert (await (await store.table("t")).count_rows()) == 100


async def test_a_file_over_the_limit_is_still_cleaned(store, batcher, indexer, monkeypatch):
    # Lance does nothing at all when the first merge exceeds the limit.
    await create(store)
    await batcher.submit("t", rows(100), wait=True)
    await (await store.table("t")).delete("id < 30")
    for i in range(3):
        await batcher.submit("t", rows(10, first=100 + i * 10), wait=True)
    stats = await (await store.table("t")).stats()
    row_bytes = stats["total_bytes"] // stats["num_rows"]
    files_of(indexer, monkeypatch, 40 * row_bytes)
    monkeypatch.setattr("ascalon.indexer.CLEANING_FILES", 20 / 40)
    job = await indexer.optimize("t")
    await indexer.wait_idle()
    assert job.result is not None
    assert job.result["files_merged"] >= 1
    assert (await (await store.table("t")).stats())["num_deleted_rows"] == 0
    assert (await (await store.table("t")).count_rows()) == 100


async def test_free_space_deletes_old_versions(store, batcher, indexer, small, monkeypatch):
    await create(store)
    await batcher.submit("t", rows(10), wait=True)
    table = await store.table("t")
    original, kept = table.optimize, []

    async def optimize(*, cleanup_older_than, **options):
        kept.append(cleanup_older_than)
        # The real limit is at least a minute: too long for a test.
        return await original(cleanup_older_than=dt.timedelta(microseconds=1000), **options)

    monkeypatch.setattr(table, "optimize", optimize)
    await indexer.optimize("t")
    job = await indexer.optimize("t", keep_seconds=60)
    await indexer.wait_idle()
    assert kept == [dt.timedelta(seconds=small.version_retention), dt.timedelta(seconds=60)]
    assert job.keep_seconds == 60
    first = indexer.jobs()[0].result
    assert first["versions_deleted"] > 0
    assert first["bytes_freed"] > 0


async def test_jobs_with_other_retention_are_kept_apart(store, indexer):
    await create(store)
    normal, short = await indexer.optimize("t"), await indexer.optimize("t", keep_seconds=60)
    assert normal.id != short.id
    assert (await indexer.optimize("t")).id == normal.id
    assert (await indexer.optimize("t", keep_seconds=60)).id == short.id


async def test_files_of_the_target_size_are_not_small(store, batcher, indexer, monkeypatch):
    # Lance calls small any file under 100,000 rows, whatever a cleaning aims at.
    clock = [0.0]
    monkeypatch.setattr("ascalon.indexer._clock", lambda: clock[0])
    monkeypatch.setattr("ascalon.indexer.file_rows", lambda row_bytes, file_bytes: 32)
    await create(store)
    for i in range(10):
        await batcher.submit("t", rows(10, first=i * 10), wait=True)
    assert (await indexer.maintenance("t"))["small_files"] == 10
    await indexer.optimize("t")
    await indexer.wait_idle()
    report = await indexer.maintenance("t")  # counted again after a cleaning
    lance = (await (await store.table("t")).stats())["fragment_stats"]["num_small_fragments"]
    assert (report["small_files"], lance) == (0, report["files"])
    # Counting reads every row address: once a minute at most. Meanwhile each new file,
    # made by a write, counts as small.
    await batcher.submit("t", rows(10, first=100), wait=True)
    assert (await indexer.maintenance("t"))["small_files"] == 1
    await batcher.submit("t", rows(40, first=110), wait=True)
    assert (await indexer.maintenance("t"))["small_files"] == 2
    clock[0] += 60
    assert (await indexer.maintenance("t"))["small_files"] == 1  # 40 rows is not small


async def test_maintenance_report(store, batcher, indexer):
    await create(store)
    await batcher.submit("t", rows(100), wait=True)
    await indexer.request("t", "year", IndexBody(type="btree"))
    await indexer.wait_idle()
    await batcher.submit("t", rows(50, first=100), wait=True)
    await batcher.delete("t", list(range(20)), None)
    report = await indexer.maintenance("t")
    assert report["bytes"] > 0
    assert (report["files"], report["small_files"], report["deleted_rows"]) == (2, 2, 20)
    # 50 for the index of `year`, 150 for the key's, which covered an empty table.
    assert report["unindexed_rows"] == sum(
        index["unindexed_rows"] for index in (await indexer.status("t")).values()
    )
    assert report["unindexed_rows"] >= 50
    assert "versions" not in report  # counting them reads one file each
    assert await indexer.versions("t") > 1
    assert (report["needs_cleaning"], report["last_optimize"]) == (True, None)
    job = await indexer.optimize("t")
    await indexer.wait_idle()
    report = await indexer.maintenance("t")
    assert (report["deleted_rows"], report["unindexed_rows"]) == (0, 0)
    assert (report["needs_cleaning"], report["last_optimize"]) == (False, job)
    # Lance merges files covered by the same indexes, and updates the indexes last.
    await indexer.optimize("t")
    await indexer.wait_idle()
    assert (await indexer.maintenance("t"))["files"] == 1
