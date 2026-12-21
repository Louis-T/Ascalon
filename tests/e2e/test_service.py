from stack import S3_ACCESS_KEY, S3_SECRET_KEY


def test_health(client):
    assert client.get("/health").status_code == 200


def test_unknown_route_uses_error_shape(client):
    response = client.get("/nope")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_metrics(client):
    assert "python_info" in client.get("/metrics").text


def test_info(client):
    response = client.get("/info")
    info = response.json()
    assert info["storage"] == {
        "uri": "s3://ascalon/tables",
        "endpoint": "http://garage.ascalon.test:3900",
        "region": "garage",
    }
    assert info["versions"]["lancedb"] == "0.42.1"
    assert info["versions"].keys() == {
        "ascalon",
        "commit",
        "lancedb",
        "pyarrow",
        "fastapi",
        "python",
    }
    assert info["versions"]["commit"] == "unknown"  # the test image is built without one
    assert info["settings"]["MALLOC_ARENA_MAX"] == "2"
    assert info["settings"]["MALLOC_MMAP_THRESHOLD_"] == "1048576"
    assert info["settings"]["LANCE_IO_THREADS"] is None
    assert info["settings"]["ASCALON_WRITE_TIMEOUT"] == 10
    assert info["settings"]["ASCALON_UI_READ_ONLY"] is False


def test_info_never_contains_the_keys(client):
    text = client.get("/info").text
    for secret in (S3_ACCESS_KEY, S3_SECRET_KEY, "SECRET", "ACCESS"):
        assert secret not in text


def test_storage(client, table):
    client.post(f"{table}/rows", json={"rows": [{"id": 1}]}).raise_for_status()
    found = client.get("/storage?refresh=true").json()
    mine = next(t for t in found["tables"] if f"/tables/{t['name']}" == table)
    assert 0 < mine["used_bytes"] < mine["bytes"] < found["bytes"]
    assert client.get("/storage").json()["bytes"] == found["bytes"]
