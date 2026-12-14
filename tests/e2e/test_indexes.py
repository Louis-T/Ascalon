import time

import numpy as np
import pytest


def wait_for(client, job, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        job = client.get(f"/jobs/{job['id']}").json()
        if job["status"] in ("done", "failed"):
            assert job["status"] == "done", job
            return
        time.sleep(0.2)
    pytest.fail(f"job still {job['status']}")


def build(client, table, column, **body):
    response = client.put(f"{table}/indexes/{column}", json=body)
    assert response.status_code == 202
    wait_for(client, response.json())


def upsert(client, table, rows):
    for start in range(0, len(rows), 2000):
        response = client.post(f"{table}/rows", json={"rows": rows[start : start + 2000]})
        assert response.json() == {"status": "saved"}


def ids(client, table, **body):
    rows = client.post(f"{table}/search", json=body | {"select": ["id"]}).json()["rows"]
    return [row["id"] for row in rows]


def test_vector_added_later(client, table):
    upsert(client, table, [{"id": i, "year": i} for i in range(1000)])
    client.put(f"{table}/vectors/late", json={"dim": 4, "metric": "l2"})
    assert ids(client, table, vector="late", query=[1, 0, 0, 0]) == []
    upsert(client, table, [{"id": i, "late": [i, 0, 0, 0]} for i in range(300)])
    query = {"vector": "late", "query": [250, 0, 0, 0], "limit": 1}
    assert ids(client, table, **query) == [250]
    build(client, table, "late", type="ivf_flat")
    assert ids(client, table, **query, nprobes=100) == [250]
    everything = ids(client, table, vector="late", query=[0] * 4, limit=1000, nprobes=100)
    assert sorted(everything) == list(range(300))
    assert client.post(f"{table}/count", json={"filter": "year is null"}).json()["count"] == 0


def test_metadata_indexes_do_not_change_results(client, table):
    upsert(client, table, [{"id": i, "artist": f"a{i % 7}", "year": i % 30} for i in range(2000)])
    body = {"filter": "artist = 'a3' AND year > 20", "limit": 10_000}
    expected = sorted(ids(client, table, **body))
    assert expected
    for kind in ("btree", "bitmap"):
        build(client, table, "artist", type=kind)
        status = client.get(table).json()["indexes"]["artist"]
        assert (status["type"], status["state"]) == (kind, "ready")
        assert sorted(ids(client, table, **body)) == expected
    assert client.delete(f"{table}/indexes/artist").status_code == 200
    assert "artist" not in client.get(table).json()["indexes"]
    assert sorted(ids(client, table, **body)) == expected


def test_indexed_search_agrees_with_exact_search(client, table):
    client.put(f"{table}/vectors/big", json={"dim": 64, "metric": "cosine"})
    random = np.random.default_rng(0)
    # In clusters, like embeddings. Uniform noise is a worst case no compressed index suits.
    centers = random.normal(size=(200, 64))

    def sample(count):
        chosen = centers[random.integers(0, len(centers), count)]
        return (chosen + 0.3 * random.normal(size=chosen.shape)).round(4).tolist()

    vectors = sample(10_500)
    rows = [{"id": i, "big": v} for i, v in enumerate(vectors)]
    upsert(client, table, rows[:10_000])
    build(client, table, "big", type="ivf_pq")
    upsert(client, table, rows[10_000:])
    recalls, late = [], 0
    for query in sample(50):
        body = {"vector": "big", "query": query, "limit": 10}
        exact = set(ids(client, table, **body, exact=True))
        near = set(ids(client, table, **body, nprobes=50, refine_factor=20))
        recalls.append(len(exact & near) / 10)
        late += any(i >= 10_000 for i in near)
    assert np.mean(recalls) >= 0.9
    assert late > 0


def test_indexes_requested_at_creation(client, table):
    name = table.rsplit("/", 1)[1] + "_x"
    body = {"name": name, "key": "id", "columns": {"id": "int64", "year": "int32"}}
    client.post("/tables", json=body | {"indexes": {"year": {"type": "btree"}}})
    deadline = time.monotonic() + 30
    while client.get(f"/tables/{name}").json()["indexes"]["year"]["state"] != "ready":
        assert time.monotonic() < deadline
        time.sleep(0.1)
    client.delete(f"/tables/{name}")


def test_optimize_and_jobs(client, table):
    response = client.post(f"{table}/optimize")
    assert response.status_code == 202
    wait_for(client, response.json())
    assert response.json()["id"] in [job["id"] for job in client.get("/jobs").json()["jobs"]]
    missing = client.get("/jobs/nope")
    assert (missing.status_code, missing.json()["error"]["code"]) == (404, "job_not_found")


def test_cleaning(client, table):
    upsert(client, table, [{"id": i} for i in range(10)])
    report = client.get(f"{table}/maintenance").json()
    assert (report["files"], report["last_optimize"]) == (1, None)
    assert client.post(f"{table}/optimize", json={"keep_seconds": 59}).status_code == 422
    for body in ({}, {"json": {"keep_seconds": 60}}):
        response = client.post(f"{table}/optimize", **body)
        assert response.status_code == 202
        wait_for(client, response.json())
        job = client.get(f"/jobs/{response.json()['id']}").json()
        assert set(job["result"]) == {"files_merged", "versions_deleted", "bytes_freed"}
    assert client.get(f"{table}/maintenance").json()["last_optimize"] == job
    assert client.get("/tables/nope/maintenance").status_code == 404
    assert client.get(f"{table}/versions").json()["versions"] >= 1
    assert client.get("/tables/nope/versions").status_code == 404
