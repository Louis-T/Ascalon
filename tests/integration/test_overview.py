from ascalon.api import Services, get_overview
from ascalon.batcher import Batcher
from ascalon.indexer import Indexer
from ascalon.schema import TableSpec


async def test_unreadable_table_does_not_hide_the_others(store, settings, monkeypatch):
    for name in ("good", "bad"):
        await store.create(TableSpec(name=name, key="id", columns={"id": "int64"}))
    services = Services(store, Batcher(store, settings), Indexer(store, settings))
    original = store.table

    async def table(name):
        if name == "bad":
            raise RuntimeError("cannot read it")
        return await original(name)

    monkeypatch.setattr(store, "table", table)
    body = await get_overview(services)
    bad, good = sorted(body["tables"], key=lambda t: t["name"])
    assert (bad["name"], bad["rows"], bool(bad["error"])) == ("bad", None, True)
    assert (good["name"], good["rows"], good["error"]) == ("good", 0, None)
    await services.indexer.close()
    await services.batcher.close()
