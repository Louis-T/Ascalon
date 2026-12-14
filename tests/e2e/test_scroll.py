import pytest


@pytest.fixture
def filled(client, table):
    rows = [{"id": i, "year": i} for i in range(25)]
    assert client.post(f"{table}/rows", json={"rows": rows}).status_code == 200
    return table


def ask(client, table, body):
    response = client.post(f"{table}/scroll", json=body)
    assert response.status_code == 200, response.text
    return response.json()


def test_scroll(client, filled):
    pages = [ask(client, filled, {"limit": 10, "select": ["id"]})]
    while cursor := pages[-1]["cursor"]:
        pages.append(ask(client, filled, {"cursor": cursor}))
    assert len(pages) == 3
    assert sorted(row["id"] for page in pages for row in page["rows"]) == list(range(25))


def test_scroll_survives_a_restart(stack, client, filled):
    page = ask(client, filled, {"limit": 20})
    stack.stop("ascalon")
    stack.start("ascalon")
    stack.wait_ready()
    rest = ask(client, filled, {"cursor": page["cursor"]})
    assert rest["cursor"] is None
    assert sorted(row["id"] for row in page["rows"] + rest["rows"]) == list(range(25))
