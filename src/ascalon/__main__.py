"""Starts the server: one process, because only one may write to the tables."""

import asyncio
import logging
import resource
import signal
import sys
import time

import uvicorn

from ascalon.api import create_app
from ascalon.config import Settings
from ascalon.errors import refusal, translate
from ascalon.store import Store

log = logging.getLogger(__name__)


class CannotStart(Exception):
    """S3 cannot be used; the message says why, for whoever runs the server."""


def raise_file_limit() -> None:
    """Allow as many open files as the system permits: an index build needs thousands."""
    _, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    resource.setrlimit(resource.RLIMIT_NOFILE, (hard, hard))


async def wait_for_storage(settings: Settings, patience: float = 60) -> None:
    """Check that the tables can be opened, waiting for an S3 that is still starting.

    Done before the server starts, which could only report a failure as a traceback.
    """
    server = settings.s3_endpoint or "AWS"
    bucket = settings.s3_uri.removeprefix("s3://").split("/")[0]
    deadline = time.monotonic() + patience
    while True:
        try:
            store = await Store.open(settings)
            return await store.close()
        except Exception as exc:
            reason = refusal(exc)
            if reason and reason.startswith("NoSuchBucket"):
                message = f"bucket '{bucket}' does not exist on {server}: create it first"
                raise CannotStart(message) from exc
            if reason:
                raise CannotStart(f"cannot use bucket '{bucket}' on {server}: {reason}") from exc
            if translate(exc).code != "storage_unavailable":
                raise
            if time.monotonic() > deadline:
                raise CannotStart(f"S3 at {server} did not answer correctly in time") from exc
            log.info("waiting for S3 at %s", server)
            await asyncio.sleep(1)


def check_storage(settings: Settings) -> None:
    # The first process of a container ignores this signal unless it handles it.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        asyncio.run(wait_for_storage(settings))
    except CannotStart as exc:
        log.error("cannot start: %s", exc)
        sys.exit(1)
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    raise_file_limit()
    settings = Settings()  # pyright: ignore[reportCallIssue]  (values come from the environment)
    check_storage(settings)
    uvicorn.run(
        create_app(settings),
        host="0.0.0.0",
        port=8000,
        proxy_headers=True,
        # Requests, then queued rows, must fit in the container's stop grace period.
        timeout_graceful_shutdown=20,
    )


if __name__ == "__main__":
    main()
