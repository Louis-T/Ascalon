import pytest


@pytest.fixture
def filled(client, table):
    rows = [{"id": i, "artist": f"a{i % 2}", "year": i, "image": [i, 0, 0, 0]} for i in range(20)]
    assert client.post(f"{table}/rows", json={"rows": rows}).status_code == 200
    return table


def test_search(client, filled):
    body = {"vector": "image", "query": [5, 0, 0, 0], "filter": "artist = 'a1'", "limit": 3}
    rows = client.post(f"{filled}/search", json=body | {"select": ["id"]}).json()["rows"]
    assert rows[0] == {"id": 5, "_distance": 0.0}
    assert {row["id"] for row in rows} == {3, 5, 7}


def test_search_by_key_and_browse(client, filled):
    body = {"vector": "image", "key": 0, "limit": 2}
    rows = client.post(f"{filled}/search", json=body).json()["rows"]
    assert [row["id"] for row in rows] == [1, 2]
    rows = client.post(f"{filled}/search", json={"filter": "year >= 18"}).json()["rows"]
    assert {row["id"] for row in rows} == {18, 19}


def test_batch(client, filled):
    searches = [{"vector": "image", "query": [i, 0, 0, 0], "limit": 1} for i in range(10)]
    body = client.post(f"{filled}/search/batch", json={"searches": searches}).json()
    assert [result["rows"][0]["id"] for result in body["results"]] == list(range(10))


def test_batch_names_the_bad_search(client, filled):
    searches = [{"limit": 1}, {"filter": "nope = 1"}]
    response = client.post(f"{filled}/search/batch", json={"searches": searches})
    assert response.status_code == 422
    assert "search 1" in response.json()["error"]["message"]


def test_count(client, filled):
    assert client.post(f"{filled}/count", json={}).json() == {"count": 20}
    assert client.post(f"{filled}/count", json={"filter": "year < 5"}).json() == {"count": 5}


def test_dates_come_back_as_text(client, table):
    client.put(f"{table}/columns/seen", json={"type": "timestamp"})
    client.post(f"{table}/rows", json={"rows": [{"id": 1, "seen": "2020-01-01T10:00:00+02:00"}]})
    row = client.post(f"{table}/search", json={"select": ["seen"]}).json()["rows"][0]
    assert row == {"seen": "2020-01-01T08:00:00Z"}


def test_get_rows(client, filled):
    body = {"keys": [5, 99, 3], "select": ["id", "year"]}
    assert client.post(f"{filled}/rows/get", json=body).json() == {
        "rows": [{"id": 5, "year": 5}, None, {"id": 3, "year": 3}]
    }
