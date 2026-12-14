from ascalon.batcher import Batcher
from ascalon.schema import TableSpec
from ascalon.search import SearchRequest, search
from ascalon.stats import Sampler


async def test_s3_and_cache_counters_move(store, make_settings):
    sampler = Sampler(store)
    sampler.sample(now=0.0)
    await store.create(TableSpec(name="t", key="id", columns={"id": "int64"}))
    batcher = Batcher(store, make_settings(batch_max_wait=0))
    await batcher.submit("t", [{"id": 1}], wait=True)
    for _ in range(2):
        await search(store, "t", SearchRequest.model_validate({}))
    sampler.sample(now=1.0)
    point = sampler.points()[-1]
    assert point["s3_requests"] > 0
    assert point["s3_bytes"] > 0
    assert 0 <= point["cache_hit_rate"] <= 1
    assert point["searches"] == 2
    await batcher.close()
