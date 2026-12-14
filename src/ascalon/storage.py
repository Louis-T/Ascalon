"""The space used on S3, old versions included.

Lance only knows the size of the current version of a table, so every file is listed.
Garage lists some 40,000 files per second: fine when someone asks, not for polling.
"""

import asyncio
import time
from collections import Counter
from typing import Any, cast

from pyarrow.fs import AwsStandardS3RetryStrategy, FileSelector, S3FileSystem

from ascalon.config import Settings
from ascalon.errors import AscalonError, translate
from ascalon.store import Store

KEPT = 60  # seconds an answer is used again
SUFFIX = ".lance"


def list_files(settings: Settings) -> tuple[Counter[str], Counter[str]]:
    """The bytes and the number of files in each folder of the prefix. Blocks."""
    s3 = S3FileSystem(
        access_key=settings.s3_access_key.get_secret_value(),
        secret_key=settings.s3_secret_key.get_secret_value(),
        region=settings.s3_region,
        endpoint_override=settings.s3_endpoint,
        connect_timeout=5,
        request_timeout=30,
        retry_strategy=AwsStandardS3RetryStrategy(max_attempts=2),
    )
    root = settings.s3_uri.removeprefix("s3://")
    sizes, files = Counter[str](), Counter[str]()
    for file in s3.get_file_info(FileSelector(root, recursive=True, allow_not_found=True)):
        if file.is_file:
            folder = file.path.removeprefix(f"{root}/").split("/")[0]
            sizes[folder] += file.size or 0
            files[folder] += 1
    return sizes, files


class SpaceUsed:
    def __init__(self, store: Store, settings: Settings) -> None:
        self.store = store
        self.settings = settings
        self._measured: tuple[float, dict[str, Any]] | None = None
        self._measuring: asyncio.Task[dict[str, Any]] | None = None

    async def get(self, refresh: bool = False) -> dict[str, Any]:
        """The last answer if it is recent, otherwise a new one. One listing runs at a time."""
        if refresh or not self._measured or time.monotonic() - self._measured[0] >= KEPT:
            if self._measuring is None or self._measuring.done():
                self._measuring = asyncio.create_task(self._measure())
            # A caller that goes away does not stop it for the others.
            found = await asyncio.shield(self._measuring)
        else:
            found = self._measured[1]
        at = self._measured[0] if self._measured else time.monotonic()
        return found | {"age_seconds": round(time.monotonic() - at, 1)}

    async def _measure(self) -> dict[str, Any]:
        try:
            sizes, files = await asyncio.to_thread(list_files, self.settings)
        except OSError as exc:
            message = "S3 storage did not answer correctly"
            raise AscalonError(503, "storage_unavailable", message) from exc
        names = [
            folder.removesuffix(SUFFIX)
            for folder in sorted(sizes)
            if folder.endswith(SUFFIX) and not folder.startswith("_")
        ]
        used = await asyncio.gather(*(self._used(name) for name in names))
        tables = []
        for name, current in zip(names, used, strict=True):
            total = sizes[name + SUFFIX]
            tables.append(
                {
                    "name": name,
                    "bytes": total,
                    "files": files[name + SUFFIX],
                    "used_bytes": current,
                    # Never negative, even if rows were saved since the listing.
                    "other_bytes": None if current is None else max(total - current, 0),
                }
            )
        found = {"bytes": sizes.total(), "files": files.total(), "tables": tables}
        self._measured = (time.monotonic(), found)
        return found

    async def _used(self, name: str) -> int | None:
        """The size of the rows and indexes in use, None if the table cannot be read."""
        try:
            # LanceDB declares a class here but returns a dictionary.
            stats = cast(dict[str, Any], await (await self.store.table(name)).stats())
        except Exception as exc:
            translate(exc)  # logs what is not expected
            return None
        return stats["total_bytes"]
