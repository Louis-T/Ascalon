"""Reading a whole table, page by page.

Every page is read from the version of the table the first one saw, so changes made
in the meantime neither repeat nor hide a row. The cursor says where to go on and
carries all there is to know: nothing is lost when the server restarts.
"""

import base64
from typing import Any

from pydantic import Field, model_validator

from ascalon import metrics
from ascalon.errors import AscalonError, is_missing, translate
from ascalon.schema import Body
from ascalon.search import plain, selection
from ascalon.store import Snapshot, Store, cursor_expired

MAX_LIMIT = 10_000
MAX_VERSION = 2**53  # far above any real value
MAX_OFFSET = 2**32 - 1  # LanceDB takes 32 bits


class ScrollRequest(Body):
    """The first page of a scroll or, with only a cursor, the page after another."""

    select: list[str] | None = None
    limit: int = Field(1000, ge=1, le=MAX_LIMIT)
    cursor: str | None = None

    @model_validator(mode="after")
    def _consistent(self) -> "ScrollRequest":
        if self.cursor is not None and self.model_fields_set - {"cursor"}:
            raise ValueError(
                "send the cursor alone: it keeps the select and limit you started with"
            )
        return self


class Cursor(Body):
    table: str
    version: int = Field(ge=1, le=MAX_VERSION)
    created: int
    offset: int = Field(ge=0, le=MAX_OFFSET)
    select: list[str]
    limit: int = Field(ge=1, le=MAX_LIMIT)

    def encode(self) -> str:
        return base64.urlsafe_b64encode(self.model_dump_json().encode()).decode().rstrip("=")

    @classmethod
    def decode(cls, text: str, table: str) -> "Cursor":
        try:
            padded = text + "=" * (-len(text) % 4)
            cursor = cls.model_validate_json(base64.b64decode(padded, b"-_", validate=True))
        except ValueError:  # bad base64, bad JSON and bad values alike
            message = "this is not a cursor returned by a scroll"
            raise AscalonError(422, "invalid_cursor", message) from None
        if cursor.table != table:
            message = f"this cursor belongs to table '{cursor.table}'"
            raise AscalonError(422, "invalid_cursor", message)
        return cursor


async def scroll(store: Store, name: str, request: ScrollRequest) -> dict[str, Any]:
    """One page of rows, and the cursor of the next one: None after the last."""
    metrics.SEARCHES.inc()
    if request.cursor is None:
        snapshot = await store.snapshot(name)
        columns = selection(request.select, await snapshot.table.schema())
        cursor = Cursor(
            table=name,
            version=snapshot.version,
            created=snapshot.created,
            offset=0,
            select=columns,
            limit=request.limit,
        )
    else:
        cursor = Cursor.decode(request.cursor, name)
        snapshot = await store.snapshot(name, cursor.version)
        if snapshot.created != cursor.created:
            raise cursor_expired(name)
        selection(cursor.select, await snapshot.table.schema())  # refuses unknown columns
    rows = await _read(store, snapshot, cursor)
    following = None
    if len(rows) > cursor.limit:
        following = cursor.model_copy(update={"offset": cursor.offset + cursor.limit}).encode()
    return {"rows": rows[: cursor.limit], "cursor": following}


async def _read(store: Store, snapshot: Snapshot, cursor: Cursor) -> list[dict[str, Any]]:
    """The rows of a page, and one more if there is a next page."""
    query = snapshot.table.query().select(cursor.select)
    try:
        found = await query.limit(cursor.limit + 1).offset(cursor.offset).to_arrow()
    except Exception as exc:
        # Files missing because the version was cleaned look like a storage failure.
        # Opening the version again tells: it raises if the version is gone.
        store.forget_snapshot(cursor.table, cursor.version)
        await store.snapshot(cursor.table, cursor.version)
        if is_missing(exc):  # being cleaned or dropped: its files go before the version
            raise cursor_expired(cursor.table) from exc
        raise translate(exc) from exc
    return [{name: plain(value) for name, value in row.items()} for row in found.to_pylist()]
