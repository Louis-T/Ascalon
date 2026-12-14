import uuid

import pytest


@pytest.fixture
def name(client):
    name = f"t_{uuid.uuid4().hex[:12]}"
    yield name
    client.delete(f"/tables/{name}")


def body(name, **values):
    return {"name": name, "key": "id", "columns": {"id": "int64", "artist": "string"}} | values


def code(response):
    return response.status_code, response.json()["error"]["code"]


def test_tables_with_zero_one_and_several_vectors(client, name):
    names = [f"{name}_{i}" for i in (0, 1, 3)]
    for count, table in zip((0, 1, 3), names, strict=True):
        vectors = {f"v{i}": {"dim": 4} for i in range(count)}
        assert client.post("/tables", json=body(table, vectors=vectors)).status_code == 201
        assert len(client.get(f"/tables/{table}").json()["vectors"]) == count
    listed = {t["name"]: t for t in client.get("/tables").json()["tables"]}
    assert set(names) <= set(listed)
    assert listed[names[0]] == {"name": names[0], "key": "id", "rows": 0}
    for table in names:
        assert client.delete(f"/tables/{table}").status_code == 200
        assert code(client.get(f"/tables/{table}")) == (404, "table_not_found")


def test_columns_and_vectors(client, name):
    client.post("/tables", json=body(name))
    url = f"/tables/{name}"
    assert client.put(f"{url}/vectors/image", json={"dim": 8}).status_code == 200
    info = client.put(f"{url}/columns/year", json={"type": "int32"}).json()
    assert info["columns"]["year"] == "int32"
    assert info["vectors"] == {"image": {"dim": 8, "metric": "cosine"}}
    assert code(client.put(f"{url}/columns/Bad", json={"type": "int32"}))[0] == 422
    assert code(client.put(f"{url}/columns/x", json={"type": "nope"})) == (422, "invalid_request")
    assert "year" not in client.delete(f"{url}/columns/year").json()["columns"]
    assert client.delete(f"{url}/vectors/image").json()["vectors"] == {}


def test_create_errors(client, name):
    client.post("/tables", json=body(name))
    assert code(client.post("/tables", json=body(name))) == (409, "table_exists")
    assert code(client.post("/tables", json=body("Nope"))) == (422, "invalid_request")
    assert code(client.patch(f"/tables/{name}", json={"key": "artist"})) == (409, "key_already_set")
