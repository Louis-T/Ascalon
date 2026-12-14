from concurrent.futures import ThreadPoolExecutor

import httpx


def rows(client, table):
    return client.get(table).json()["rows"]


def test_upsert_then_delete(client, table):
    body = {"rows": [{"id": 1, "year": 1900}, {"id": 1, "year": 1901}, {"id": 2, "year": 1}]}
    response = client.post(f"{table}/rows", json=body)
    assert (response.status_code, response.json()) == (200, {"status": "saved"})
    assert rows(client, table) == 2
    response = client.post(f"{table}/rows/delete", json={"filter": "year = 1901"})
    assert response.json() == {"deleted": 1}
    assert client.post(f"{table}/rows/delete", json={"keys": [2]}).json() == {"deleted": 1}
    assert rows(client, table) == 0


def test_write_without_waiting(client, table):
    response = client.post(f"{table}/rows", json={"rows": [{"id": 1}], "wait": False})
    assert (response.status_code, response.json()) == (202, {"status": "queued"})
    assert client.get(table).json()["pending_rows"] in (0, 1)


def test_bad_row(client, table):
    response = client.post(f"{table}/rows", json={"rows": [{"id": 1}, {"id": 2, "image": [1]}]})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_row"
    assert "row 1" in response.json()["error"]["message"]
    assert rows(client, table) == 0


def test_many_writers_lose_nothing(running, client, table):
    def writer(number):
        with httpx.Client(base_url=running.url, timeout=90) as own:
            for request in range(20):
                first = number * 200 + request * 10
                body = {"rows": [{"id": first + i, "year": number} for i in range(10)]}
                response = own.post(f"{table}/rows", json=body)
                assert response.json() == {"status": "saved"}

    with ThreadPoolExecutor(50) as pool:
        list(pool.map(writer, range(50)))
    assert rows(client, table) == 10_000


def test_saved_rows_survive_a_kill(stack, client, table):
    for i in range(20):
        response = client.post(f"{table}/rows", json={"rows": [{"id": i}]})
        assert response.json() == {"status": "saved"}
    stack.kill("ascalon")
    stack.start("ascalon")
    stack.wait_ready()
    assert rows(client, table) == 20


def test_stopping_saves_queued_rows(stack, client, table):
    body = {"rows": [{"id": i} for i in range(1000)], "wait": False}
    assert client.post(f"{table}/rows", json=body).status_code == 202
    stack.stop("ascalon")
    stack.start("ascalon")
    stack.wait_ready()
    assert rows(client, table) == 1000
