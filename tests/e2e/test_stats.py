import re
import time


def searches(client):
    text = client.get("/metrics").text
    return float(re.findall(r"^ascalon_searches_total (\S+)", text, re.M)[0])


def test_each_search_of_a_batch_counts(client, table):
    before = searches(client)
    client.post(f"{table}/search/batch", json={"searches": [{}, {}, {}]}).raise_for_status()
    assert searches(client) == before + 3


def test_lancedb_metrics_are_exposed(client, table):
    client.get(table)
    text = client.get("/metrics").text
    assert re.search(r'^lance_object_store_requests_total\{.*operation="\w+".*\} \d', text, re.M)
    assert "lance_cache_lookups_total" in text


def test_stats(client):
    deadline = time.monotonic() + 12
    while not (stats := client.get("/stats").json())["points"] and time.monotonic() < deadline:
        time.sleep(0.5)
    assert stats["interval"] == 5
    point = stats["points"][-1]
    assert abs(point["time"] - time.time()) < 60
    assert point["memory_bytes"] > 0


def test_overview(client, table):
    client.post(f"{table}/rows", json={"rows": [{"id": i} for i in range(30)]}).raise_for_status()
    body = client.get("/overview").json()
    assert body["storage"] == "ok"
    (found,) = [t for t in body["tables"] if f"/tables/{t['name']}" == table]
    assert found.pop("bytes") > 0
    assert found == {
        "name": table.removeprefix("/tables/"),
        "key": "id",
        "rows": 30,
        "pending_rows": 0,
        "indexes": {"ready": 1, "pending": 0, "building": 0, "failed": 0},
        "needs_cleaning": False,
        "error": None,
    }
