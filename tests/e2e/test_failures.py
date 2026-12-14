import time
import uuid

import numpy as np
import pytest


def wait_until(condition, timeout=120):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.05)
    pytest.fail("condition not reached in time")


@pytest.fixture
def building(client, table):
    """A table of 200,000 rows whose vector index has just started building."""
    client.put(f"{table}/vectors/big", json={"dim": 64})
    client.delete(f"{table}/indexes/big").raise_for_status()  # not before all rows are there
    random = np.random.default_rng(0)
    for start in range(0, 200_000, 10_000):
        vectors = random.normal(size=(10_000, 64)).round(3).tolist()
        rows = [{"id": start + i, "big": v} for i, v in enumerate(vectors)]
        assert client.post(f"{table}/rows", json={"rows": rows}).status_code in (200, 202)
    wait_until(lambda: client.get(table).json()["rows"] == 200_000)
    client.put(f"{table}/indexes/big", json={"type": "ivf_hnsw_sq"}).raise_for_status()
    wait_until(lambda: state(client, table) == "building")
    return table


def error(response):
    return response.json()["error"]["code"]


def state(client, table):
    return client.get(table).json()["indexes"]["big"]["state"]


def test_writes_and_searches_during_a_build(client, building):
    assert client.post(f"{building}/search", json={"limit": 5}).status_code == 200
    body = {"rows": [{"id": 1_000_000, "year": 1}]}
    response = client.post(f"{building}/rows", json=body)
    assert response.json()["status"] in ("saved", "queued")
    wait_until(lambda: state(client, building) == "ready")
    wait_until(lambda: client.get(building).json()["rows"] == 200_001)


def test_kill_during_a_build(stack, client, building):
    stack.kill("ascalon")
    stack.start("ascalon")
    stack.wait_ready()
    assert client.get(building).json()["rows"] == 200_000
    wait_until(lambda: state(client, building) == "ready")
    body = {"vector": "big", "key": 7, "limit": 5}
    assert len(client.post(f"{building}/search", json=body).json()["rows"]) == 5


def test_stopped_garage_is_not_replaced_by_another(stack, client):
    """Its name must not resolve to a server outside the test network."""
    stack.stop("garage")
    script = "import socket; socket.gethostbyname('garage.ascalon.test')"
    with pytest.raises(RuntimeError, match="gaierror"):
        stack.compose("exec", "-T", "ascalon", "python", "-c", script)


def test_starts_before_garage(stack, client, table):
    stack.stop("ascalon")
    stack.stop("garage")
    stack.up("--no-deps", "ascalon")  # "start" would start Garage too
    time.sleep(10)  # longer than LanceDB waits by itself
    stack.start("garage")
    stack.wait_ready()
    assert client.get(table).json()["rows"] == 0


def test_stops_while_waiting_for_garage(stack):
    stack.stop("ascalon")
    stack.stop("garage")
    stack.up("--no-deps", "ascalon")  # "start" would start Garage too
    time.sleep(4)
    start = time.monotonic()
    stack.stop("ascalon")
    assert time.monotonic() - start < 15


def test_missing_bucket_is_one_clear_line(stack):
    run = ["run", "--rm", "--no-deps", "-e", "ASCALON_S3_URI=s3://absent/x", "ascalon"]
    with pytest.raises(RuntimeError, match="bucket 'absent' does not exist") as failed:
        stack.compose(*run)
    assert "Traceback" not in str(failed.value)


def test_storage_outage(stack, client, table):
    row = {"rows": [{"id": 1, "image": [1, 2, 3, 4]}]}
    search = {"vector": "image", "query": [1, 2, 3, 4]}
    assert client.post(f"{table}/rows", json=row).status_code == 200
    stack.stop("garage")
    response = client.post(f"{table}/search", json=search)
    assert (response.status_code, error(response)) == (503, "storage_unavailable")

    def refused():
        response = client.post(f"{table}/rows", json=row)
        if response.status_code == 202:  # no failure seen yet, so "queued" is still true
            return False
        assert (response.status_code, error(response)) == (503, "storage_unavailable")
        return True

    wait_until(refused, timeout=60)
    assert client.get("/health").status_code == 200
    start = time.monotonic()
    response = client.get("/overview")
    assert (response.status_code, response.json()) == (
        200,
        {"storage": "unavailable", "tables": []},
    )
    assert time.monotonic() - start < 8
    stack.start("garage")
    stack.wait_garage()
    wait_until(lambda: client.post(f"{table}/search", json=search).status_code == 200)
    response = client.post(f"{table}/rows", json={"rows": [{"id": 2}]})
    assert response.status_code in (200, 202)
    wait_until(lambda: client.get(table).json()["rows"] == 2)


def test_storage_outage_during_a_scroll(stack, client, table):
    # Large enough that Lance does not have the second page in memory already.
    rows = [{"id": i, "artist": uuid.uuid4().hex * 20} for i in range(5000)]
    assert client.post(f"{table}/rows", json={"rows": rows}).status_code == 200
    page = client.post(f"{table}/scroll", json={"limit": 2500}).json()
    following = {"cursor": page["cursor"]}
    stack.stop("garage")
    response = client.post(f"{table}/scroll", json=following)
    assert (response.status_code, error(response)) == (503, "storage_unavailable")
    stack.start("garage")
    stack.wait_garage()
    wait_until(lambda: client.post(f"{table}/scroll", json=following).status_code == 200)
    rest = client.post(f"{table}/scroll", json=following).json()["rows"]
    assert sorted(row["id"] for row in page["rows"] + rest) == list(range(5000))


VECTOR = [1, 2, 3, 4]


@pytest.mark.parametrize(
    ("method", "path", "body", "status", "code"),
    [
        ("GET", "/nope", None, 404, "not_found"),
        ("PUT", "/tables", None, 405, "method_not_allowed"),
        ("POST", "/tables", {"name": "x"}, 422, "invalid_request"),
        ("GET", "/tables/absent", None, 404, "table_not_found"),
        ("GET", "/tables/_ascalon", None, 404, "table_not_found"),
        ("DELETE", "{t}/columns/nope", None, 404, "column_not_found"),
        ("DELETE", "{t}/columns/id", None, 422, "key_required"),
        ("PUT", "{t}/columns/year", {"type": "int32"}, 409, "column_exists"),
        ("PATCH", "{t}", {"key": "year"}, 409, "key_already_set"),
        ("POST", "{t}/rows", {"rows": [{"year": 1}]}, 422, "invalid_row"),
        ("POST", "{t}/rows", {"rows": [{"id": i} for i in range(100_001)]}, 422, "too_many_rows"),
        ("POST", "{t}/rows/get", {"keys": ["text"]}, 422, "invalid_row"),
        ("POST", "{t}/rows/delete", {}, 422, "invalid_request"),
        ("POST", "{t}/rows/delete", {"filter": "nope = 1"}, 422, "invalid_filter"),
        ("POST", "{t}/search", {"filter": "year ="}, 422, "invalid_filter"),
        ("POST", "{t}/search", {"vector": "image", "key": 9}, 404, "row_not_found"),
        ("POST", "{t}/search", {"vector": "text", "key": 1}, 409, "vector_missing"),
        ("POST", "{t}/search", {"query": VECTOR}, 422, "invalid_request"),
        ("POST", "{t}/scroll", {"cursor": "nope"}, 422, "invalid_cursor"),
        ("POST", "{t}/scroll", {"filter": "year = 1"}, 422, "invalid_request"),
        ("DELETE", "{t}/indexes/year", None, 404, "index_not_found"),
        ("PUT", "{t}/indexes/year", {"type": "ivf_pq"}, 422, "invalid_request"),
        ("GET", "/jobs/absent", None, 404, "job_not_found"),
    ],
)
def test_error_codes(client, table, method, path, body, status, code):
    client.post(f"{table}/rows", json={"rows": [{"id": 1, "image": VECTOR}]}).raise_for_status()
    response = client.request(method, path.format(t=table), json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert response.json()["error"]["message"]


def test_duplicate_table(client, table):
    body = {"name": table.rsplit("/", 1)[1], "key": "id", "columns": {"id": "int64"}}
    response = client.post("/tables", json=body)
    assert (response.status_code, response.json()["error"]["code"]) == (409, "table_exists")


def test_malformed_json(client, table):
    response = client.post(f"{table}/rows", content=b"{", headers={"content-type": "text/json"})
    assert (response.status_code, response.json()["error"]["code"]) == (422, "invalid_request")


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("GET", "", None),
        ("PATCH", "", {"key": "name"}),
        ("DELETE", "", None),
        ("PUT", "/columns/x", {"type": "int32"}),
        ("DELETE", "/columns/key", None),
        ("PUT", "/vectors/x", {"dim": 4}),
        ("DELETE", "/vectors/x", None),
        ("PUT", "/indexes/name", {"type": "btree"}),
        ("DELETE", "/indexes/name", None),
        ("POST", "/rows", {"rows": [{"name": "x"}]}),
        ("POST", "/rows/get", {"keys": ["x"]}),
        ("POST", "/rows/delete", {"filter": "true"}),
        ("POST", "/rows/delete", {"keys": ["x"]}),
        ("POST", "/search", {}),
        ("POST", "/search/batch", {"searches": [{}]}),
        ("POST", "/count", {}),
        ("POST", "/scroll", {}),
        ("POST", "/optimize", None),
    ],
)
def test_registry_is_out_of_reach(client, method, path, body):
    response = client.request(method, f"/tables/_ascalon{path}", json=body, timeout=15)
    assert (response.status_code, error(response)) == (404, "table_not_found")
