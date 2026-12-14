import uuid
from collections.abc import Iterator

import httpx
import pytest
from stack import Stack


@pytest.fixture(scope="session")
def garage() -> Iterator[Stack]:
    """Garage alone. The whole project is removed after the last test."""
    stack = Stack()
    stack.down()
    stack.up("garage")
    stack.wait_garage()
    yield stack
    stack.down()


@pytest.fixture(scope="session")
def running(garage: Stack) -> Stack:
    garage.up("ascalon", build=True)
    garage.wait_ready()
    return garage


@pytest.fixture
def stack(running: Stack) -> Iterator[Stack]:
    """For tests that stop services: everything runs again afterwards."""
    yield running
    running.up()
    running.wait_garage()
    running.wait_ready()


@pytest.fixture
def client(running: Stack) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=running.url, timeout=90) as client:
        yield client


@pytest.fixture
def table(client: httpx.Client) -> Iterator[str]:
    """The path of an empty table with two metadata columns and two vectors."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    columns = {"id": "int64", "artist": "string", "year": "int32"}
    vectors = {"image": {"dim": 4, "metric": "l2"}, "text": {"dim": 4, "metric": "l2"}}
    body = {"name": name, "key": "id", "columns": columns, "vectors": vectors}
    client.post("/tables", json=body).raise_for_status()
    yield f"/tables/{name}"
    client.delete(f"/tables/{name}")


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        for kind in ("integration", "e2e", "ui"):
            if f"/tests/{kind}/" in str(item.path):
                item.add_marker(kind)
