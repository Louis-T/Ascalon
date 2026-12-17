import logging
from types import SimpleNamespace

import pytest

from ascalon import search


class FakeTable:
    def __init__(self, indexed):
        self.indexed = indexed

    async def list_indices(self):
        return [SimpleNamespace(columns=["v"])] if self.indexed else []


@pytest.fixture(autouse=True)
def fresh():
    search._hinted.clear()


async def hints(caplog, indexed, seconds, now=1000.0):
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="ascalon.search"):
        await search._hint_if_slow(FakeTable(indexed), "t", "v", seconds, now)  # pyright: ignore[reportArgumentType]
    return [r.getMessage() for r in caplog.records]


async def test_slow_search_on_a_vector_without_index_says_how_to_speed_it_up(caplog):
    [message] = await hints(caplog, indexed=False, seconds=2.5)
    assert "'t.v'" in message and "2.5 s" in message and "PUT /tables/t/indexes/v" in message


async def test_no_hint_when_fast_or_indexed(caplog):
    assert await hints(caplog, indexed=False, seconds=0.5) == []
    assert await hints(caplog, indexed=True, seconds=10) == []


async def test_hint_is_not_repeated_for_a_while(caplog):
    assert await hints(caplog, indexed=False, seconds=2, now=1000)
    assert not await hints(caplog, indexed=False, seconds=2, now=1000 + 599)
    assert await hints(caplog, indexed=False, seconds=2, now=1000 + 600)


async def test_a_hint_that_cannot_be_checked_is_skipped(caplog):
    class Broken:
        async def list_indices(self):
            raise OSError("S3 is down")

    with caplog.at_level(logging.WARNING, logger="ascalon.search"):
        await search._hint_if_slow(Broken(), "t", "v", 5, 1000)  # pyright: ignore[reportArgumentType]
    assert caplog.records == []


async def test_an_indexed_vector_is_not_checked_after_every_slow_search():
    calls = []

    class Indexed:
        async def list_indices(self):
            calls.append(1)
            return [SimpleNamespace(columns=["v"])]

    for now in (1000, 1001, 1002):
        await search._hint_if_slow(Indexed(), "t", "v", 5, now)  # pyright: ignore[reportArgumentType]
    assert len(calls) == 1
