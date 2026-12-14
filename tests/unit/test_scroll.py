import base64
import re

import pytest
from pydantic import ValidationError

from ascalon.errors import AscalonError
from ascalon.scroll import Cursor, ScrollRequest

CURSOR = Cursor(table="t", version=3, created=1, offset=10, select=["id", "título"], limit=5)


def changed(**values):
    return CURSOR.model_copy(update=values).encode()


def encoded(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def test_cursor_round_trip():
    text = CURSOR.encode()
    assert re.fullmatch("[A-Za-z0-9_-]+", text)
    assert Cursor.decode(text, "t") == CURSOR


@pytest.mark.parametrize(
    "text",
    [
        "",
        "é",
        "abc",
        encoded("[]"),
        encoded("{}"),
        CURSOR.encode()[: len(CURSOR.encode()) // 2],
        changed(table="other"),
        changed(offset=-1),
        changed(offset=2**32),  # LanceDB takes 32 bits
        changed(offset=2**63),
        changed(version=0),
        changed(limit=10_001),
    ],
)
def test_bad_cursors(text):
    with pytest.raises(AscalonError) as e:
        Cursor.decode(text, "t")
    assert (e.value.status, e.value.code) == (422, "invalid_cursor")


def test_requests():
    assert ScrollRequest.model_validate({}).limit == 1000
    for bad in (
        {"limit": 0},
        {"limit": 10_001},
        {"filter": "id = 1"},
        {"cursor": "x", "limit": 10},
        {"cursor": "x", "select": ["id"]},
    ):
        with pytest.raises(ValidationError):
            ScrollRequest.model_validate(bad)
