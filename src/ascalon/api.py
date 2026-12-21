"""The HTTP API."""

import asyncio
import logging
import os
import platform
import time
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.metadata import version
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import Field
from starlette.exceptions import HTTPException
from starlette.staticfiles import StaticFiles

from ascalon import examples, metrics
from ascalon.batcher import Batcher
from ascalon.config import Settings
from ascalon.errors import AscalonError, translate
from ascalon.indexer import Indexer, Job
from ascalon.schema import Body, ColumnType, IndexBody, Name, Row, TableSpec, VectorSpec
from ascalon.scroll import ScrollRequest, scroll
from ascalon.search import GetRequest, SearchRequest, count, get_rows, search, search_batch
from ascalon.stats import INTERVAL, Sampler
from ascalon.storage import SpaceUsed
from ascalon.store import Store

log = logging.getLogger(__name__)
router = APIRouter()

UI = Path(__file__).parent / "ui"
UI_HEADERS = {
    # The page shows whatever the tables contain: nothing in it may load or run.
    "Content-Security-Policy": (
        "default-src 'self'; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'"
    ),
    "Cache-Control": "no-cache",  # ask again each time, so an update is seen at once
}
PACKAGES = ("ascalon", "lancedb", "pyarrow", "fastapi")  # shown with their versions
# Settings of the libraries underneath, shown with Ascalon's own.
UNDERNEATH = (
    "MALLOC_ARENA_MAX",
    "MALLOC_MMAP_THRESHOLD_",
    "MALLOC_TRIM_THRESHOLD_",
    "LANCE_IO_THREADS",
)
STORAGE_TIMEOUT = 5  # seconds; LanceDB itself retries for longer


@dataclass
class Services:
    store: Store
    batcher: Batcher
    indexer: Indexer


async def _services(request: Request) -> Services:
    return request.app.state.services


type Use = Annotated[Services, Depends(_services)]
type TableName = Annotated[str, examples.path("artworks")]


class ColumnBody(Body):
    type: ColumnType


class KeyBody(Body):
    key: str


class RowsBody(Body):
    rows: list[Row]
    wait: bool = True


class DeleteBody(Body):
    keys: list[str | int] | None = None
    filter: str | None = None


class BatchBody(Body):
    searches: list[SearchRequest] = Field(min_length=1, max_length=100)


class CountBody(Body):
    filter: str | None = None


class OptimizeBody(Body):
    # Searches in progress read old versions, so the last minute is always kept.
    keep_seconds: float | None = Field(None, ge=60, le=10 * 365 * 86_400)


@router.get("/tables")
async def list_tables(use: Use) -> dict[str, Any]:
    async def summary(name: str) -> dict[str, Any] | None:
        try:
            rows = await (await use.store.table(name)).count_rows()
            return {"name": name, "key": (await use.store.meta(name)).key, "rows": rows}
        except AscalonError as exc:
            if exc.code == "table_not_found":  # dropped since it was listed
                return None
            raise

    found = await asyncio.gather(*(summary(name) for name in await use.store.names()))
    return {"tables": [table for table in found if table]}


@router.get("/overview")
async def get_overview(use: Use) -> dict[str, Any]:
    """The state of every table, in one answer that a broken table or S3 cannot prevent."""

    async def summary(name: str) -> dict[str, Any] | None:
        found: dict[str, Any] = {"name": name, "pending_rows": use.batcher.pending(name)}
        try:
            table, meta = await use.store.table(name), await use.store.meta(name)
            condition = await use.indexer.condition(name)
            states = Counter(i["state"] for i in (await use.indexer.status(name)).values())
            return found | {
                "key": meta.key,
                "rows": await table.count_rows(),
                "bytes": condition["bytes"],
                "indexes": {s: states[s] for s in ("ready", "pending", "building", "failed")},
                "needs_cleaning": condition["needs_cleaning"],
                "error": None,
            }
        except Exception as exc:
            error = translate(exc)
            if error.code == "table_not_found":  # dropped since it was listed
                return None
            unknown = dict.fromkeys(("key", "rows", "bytes", "indexes", "needs_cleaning"))
            return found | unknown | {"error": error.message}

    try:
        names = await asyncio.wait_for(use.store.names(), STORAGE_TIMEOUT)
    except Exception as exc:
        log.warning("cannot list the tables: %s", translate(exc))
        return {"storage": "unavailable", "tables": []}
    found = await asyncio.gather(*(summary(name) for name in names))
    return {"storage": "ok", "tables": [table for table in found if table]}


@router.post("/tables", status_code=201)
async def create_table(
    body: Annotated[TableSpec, examples.CREATE_TABLE], use: Use
) -> dict[str, Any]:
    """Create a table. The key identifies its rows."""
    await use.store.create(body)
    await use.indexer.reconcile_table(body.name)
    return await _describe(use, body.name)


@router.get("/tables/{table}")
async def get_table(table: TableName, use: Use) -> dict[str, Any]:
    return await _describe(use, table)


@router.patch("/tables/{table}")
async def set_key(
    table: TableName, body: Annotated[KeyBody, examples.SET_KEY], use: Use
) -> dict[str, Any]:
    """Choose the key of a table made outside Ascalon. It cannot be changed later."""
    await use.store.set_key(table, body.key)
    return await _describe(use, table)


@router.delete("/tables/{table}")
async def drop_table(table: TableName, use: Use) -> dict[str, str]:
    await use.store.drop(table)
    return {"status": "dropped"}


@router.put("/tables/{table}/columns/{name}")
async def add_column(
    table: TableName,
    name: Annotated[Name, examples.path("country")],
    body: Annotated[ColumnBody, examples.ADD_COLUMN],
    use: Use,
) -> dict[str, Any]:
    """Add an empty column. It can be filled by sending the key and the new field."""
    await use.store.add_column(table, name, body.type)
    return await _describe(use, table)


@router.delete("/tables/{table}/columns/{name}")
async def drop_column(table: TableName, name: str, use: Use) -> dict[str, Any]:
    await use.store.drop_column(table, name, vector=False)
    return await _describe(use, table)


@router.put("/tables/{table}/vectors/{name}")
async def add_vector(
    table: TableName,
    name: Annotated[Name, examples.path("sound")],
    body: Annotated[VectorSpec, examples.ADD_VECTOR],
    use: Use,
) -> dict[str, Any]:
    """Add an empty vector. It can be filled by sending the key and the new vector."""
    await use.store.add_vector(table, name, body)
    return await _describe(use, table)


@router.delete("/tables/{table}/vectors/{name}")
async def drop_vector(table: TableName, name: str, use: Use) -> dict[str, Any]:
    await use.store.drop_column(table, name, vector=True)
    return await _describe(use, table)


@router.post("/tables/{table}/rows", responses=examples.SAVED)
async def upsert_rows(
    table: TableName, body: Annotated[RowsBody, examples.UPSERT], use: Use, response: Response
) -> dict[str, str]:
    """Add rows, or update those whose key exists.

    Fields you leave out **keep their value**, vectors included: send the key and a vector to
    add it to an existing row. Send `null` to empty a field.
    """
    status = await use.batcher.submit(table, body.rows, body.wait)
    response.status_code = 200 if status == "saved" else 202
    return {"status": status}


@router.post("/tables/{table}/rows/get", responses=examples.GOT)
async def get_rows_by_key(
    table: TableName, body: Annotated[GetRequest, examples.GET_ROWS], use: Use
) -> dict[str, Any]:
    """Get up to 10,000 rows by their keys.

    There is one result per key, in the same order: `null` for a key that no row has.
    """
    return {"rows": await get_rows(use.store, table, body)}


@router.post("/tables/{table}/rows/delete", responses=examples.DELETED)
async def delete_rows(
    table: TableName, body: Annotated[DeleteBody, examples.DELETE_ROWS], use: Use
) -> dict[str, int]:
    """Delete rows, by `keys` or by `filter`."""
    return {"deleted": await use.batcher.delete(table, body.keys, body.filter)}


@router.post("/tables/{table}/search", responses=examples.FOUND)
async def search_rows(
    table: TableName, body: Annotated[SearchRequest, examples.SEARCH], use: Use
) -> dict[str, Any]:
    """Find the rows nearest to a vector or to another row, or just list rows."""
    return {"rows": await search(use.store, table, body)}


@router.post("/tables/{table}/search/batch", responses=examples.FOUND_BATCH)
async def search_rows_batch(
    table: TableName, body: Annotated[BatchBody, examples.SEARCH_BATCH], use: Use
) -> dict[str, Any]:
    """Run up to 100 searches. If one fails, the whole request fails."""
    results = await search_batch(use.store, table, body.searches)
    return {"results": [{"rows": rows} for rows in results]}


@router.post("/tables/{table}/count", responses=examples.COUNTED)
async def count_rows(
    table: TableName, body: Annotated[CountBody, examples.COUNT], use: Use
) -> dict[str, int]:
    """Count the rows, or those matching a filter."""
    return {"count": await count(use.store, table, body.filter)}


@router.post("/tables/{table}/scroll", responses=examples.SCROLLED)
async def scroll_rows(
    table: TableName, body: Annotated[ScrollRequest, examples.SCROLL], use: Use
) -> dict[str, Any]:
    """Read a whole table, page by page.

    Send the `cursor` of each answer, **alone**, to get the next page: `{"cursor": "..."}`.
    It is null on the last page. Every page shows the table as it was at the first one,
    whatever is saved or deleted meanwhile. The error `cursor_expired` means that this
    version of the table was cleaned: start again.
    """
    return await scroll(use.store, table, body)


@router.put("/tables/{table}/indexes/{column}", status_code=202)
async def put_index(
    table: TableName,
    column: Annotated[str, examples.path("year")],
    body: Annotated[IndexBody, examples.PUT_INDEX],
    use: Use,
) -> Job:
    """Build an index in the background, replacing the one the column has."""
    return await use.indexer.request(table, column, body)


@router.delete("/tables/{table}/indexes/{column}")
async def drop_index(table: TableName, column: str, use: Use) -> dict[str, str]:
    await use.indexer.remove(table, column)
    return {"status": "dropped"}


@router.post("/tables/{table}/optimize", status_code=202)
async def optimize_table(
    table: TableName, use: Use, body: Annotated[OptimizeBody | None, examples.OPTIMIZE] = None
) -> Job:
    """Merge small files, update the indexes and delete old versions, in the background."""
    return await use.indexer.optimize(table, body.keep_seconds if body else None)


@router.get("/tables/{table}/maintenance")
async def get_maintenance(table: TableName, use: Use) -> dict[str, Any]:
    """What there is to clean."""
    return await use.indexer.maintenance(table)


@router.get("/tables/{table}/versions")
async def count_versions(table: TableName, use: Use) -> dict[str, int]:
    """Count the versions kept. Reads one small file per version, so do not call it often."""
    return {"versions": await use.indexer.versions(table)}


@router.get("/jobs")
async def list_jobs(use: Use) -> dict[str, list[Job]]:
    return {"jobs": use.indexer.jobs()}


@router.get("/jobs/{id}")
async def get_job(id: str, use: Use) -> Job:
    return use.indexer.job(id)


async def _describe(use: Services, table: str) -> dict[str, Any]:
    return await use.store.describe(table) | {
        "pending_rows": use.batcher.pending(table),
        "indexes": await use.indexer.status(table),
    }


def create_app(settings: Settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        store = await Store.open(settings)
        batcher = Batcher(store, settings)
        indexer = Indexer(store, settings)
        batcher.on_commit = indexer.on_commit
        indexer.start_maintenance()
        app.state.services = Services(store, batcher, indexer)
        app.state.space = SpaceUsed(store, settings)
        sampler = app.state.sampler = Sampler(store)
        sampler.start()
        yield
        await sampler.close()
        await indexer.close()
        await batcher.close()
        await store.close()

    app = FastAPI(title="Ascalon", lifespan=lifespan)
    _add_error_handlers(app)
    _add_request_metrics(app)
    app.include_router(router)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/stats")
    async def stats(request: Request) -> dict[str, Any]:
        return {"interval": INTERVAL, "points": request.app.state.sampler.points()}

    @app.get("/metrics")
    async def prometheus() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/info")
    async def info() -> dict[str, Any]:
        """Where the tables are, the versions in use and the settings, without the S3 keys."""
        return {
            "storage": {
                "uri": settings.s3_uri,
                "endpoint": settings.s3_endpoint,
                "region": settings.s3_region,
            },
            "versions": {name: version(name) for name in PACKAGES}
            | {
                "commit": os.environ.get("ASCALON_COMMIT", "unknown"),
                "python": platform.python_version(),
            },
            # Set by the image, to keep memory from growing with the rows written.
            "settings": settings.public() | {name: os.environ.get(name) for name in UNDERNEATH},
        }

    @app.get("/storage")
    async def storage(request: Request, refresh: bool = False) -> dict[str, Any]:
        """The space used on S3 by each table, old versions included.

        Lists every file, so the answer is kept for a minute, unless `refresh` is true.
        `used_bytes` is what the current rows and indexes take. `other_bytes` is the rest,
        mostly old versions, which cleaning frees once they are old enough.
        """
        return await request.app.state.space.get(refresh)

    @app.get("/ui/config")
    async def ui_config() -> dict[str, bool]:
        return {"read_only": settings.ui_read_only}

    @app.get("/", include_in_schema=False)
    async def page() -> Response:
        return FileResponse(UI / "index.html", headers=UI_HEADERS)

    app.mount("/ui", _UIFiles(directory=UI))
    return app


class _UIFiles(StaticFiles):
    def file_response(self, *args: Any, **kwargs: Any) -> Response:
        response = super().file_response(*args, **kwargs)
        response.headers.update(UI_HEADERS)
        return response


def _add_request_metrics(app: FastAPI) -> None:
    @app.middleware("http")
    async def measure(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        start = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception as exc:
            response = _error_response(translate(exc))
        # The route pattern, not the path: table names would create endless series.
        route = getattr(request.scope.get("route"), "path", "unknown")
        metrics.REQUESTS.labels(request.method, route, response.status_code).observe(
            time.perf_counter() - start
        )
        return response


def _add_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AscalonError)
    async def known(_: Request, exc: AscalonError) -> JSONResponse:
        return _error_response(exc)

    @app.exception_handler(RequestValidationError)
    async def invalid(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{where}: {first['msg']}" if where else first["msg"]
        return _error_response(AscalonError(422, "invalid_request", message))

    @app.exception_handler(HTTPException)
    async def http(_: Request, exc: HTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        code = codes.get(exc.status_code, "invalid_request")
        return _error_response(AscalonError(exc.status_code, code, str(exc.detail)))


def _error_response(error: AscalonError) -> JSONResponse:
    metrics.ERRORS.labels(error.code).inc()
    return JSONResponse(
        {"error": {"code": error.code, "message": error.message}}, status_code=error.status
    )
