"""Follow the API documentation from top to bottom, as someone trying it would."""

import pytest

STEPS = [
    ("post", "/tables"),
    ("post", "/tables/{table}/rows"),
    ("post", "/tables/{table}/search"),
    ("post", "/tables/{table}/search/batch"),
    ("post", "/tables/{table}/count"),
    ("post", "/tables/{table}/scroll"),
    ("post", "/tables/{table}/rows/get"),
    ("put", "/tables/{table}/columns/{name}"),
    ("put", "/tables/{table}/vectors/{name}"),
    ("put", "/tables/{table}/indexes/{column}"),
    ("post", "/tables/{table}/optimize"),
    ("post", "/tables/{table}/rows/delete"),
]


@pytest.fixture
def operations(client):
    yield client.get("/openapi.json").json()["paths"]
    for table in ("artworks", "artists"):
        client.delete(f"/tables/{table}")


def check_what_was_saved(client, operations):
    rows = client.post("/tables/artworks/search", json={"select": ["id", "image"]}).json()["rows"]
    assert all(len(row["image"]) == 4 for row in rows)
    # What the documentation shows as answers is what comes back.
    search = operations["/tables/{table}/search"]["post"]["responses"]["200"]
    shown = search["content"]["application/json"]["example"]["rows"][0]
    found = client.post("/tables/artworks/search", json={"key": 2, "vector": "image"}).json()
    assert shown.keys() == found["rows"][0].keys()


def test_examples_work(client, operations):
    for method, path in STEPS:
        if path.endswith("/columns/{name}"):  # before the table changes
            check_what_was_saved(client, operations)
        operation = operations[path][method]
        values = {p["name"]: p["examples"] for p in operation.get("parameters", [])}
        url = path.format(**{n: next(iter(e.values()))["value"] for n, e in values.items()})
        content = operation["requestBody"]["content"]["application/json"]
        for title, example in content["examples"].items():
            response = client.request(method, url, json=example["value"])
            assert response.is_success, (url, title, response.text)
