import uuid
from collections.abc import AsyncIterator, Callable

import pyarrow as pa
import pytest
from stack import S3_ACCESS_KEY, S3_ENDPOINT, S3_SECRET_KEY, Stack

from ascalon.config import Settings
from ascalon.store import Store

type MakeSettings = Callable[..., Settings]


@pytest.fixture
def make_settings(garage: Stack) -> MakeSettings:
    """Settings for a prefix of the bucket that only this test uses."""
    prefix = uuid.uuid4().hex

    def make(**values: object) -> Settings:
        base = {
            "s3_uri": f"s3://ascalon/{prefix}",
            "s3_endpoint": S3_ENDPOINT,
            "s3_region": "garage",
            "s3_access_key": S3_ACCESS_KEY,
            "s3_secret_key": S3_SECRET_KEY,
            "s3_allow_http": True,
        }
        return Settings.model_validate(base | values)

    return make


@pytest.fixture
def settings(make_settings: MakeSettings) -> Settings:
    return make_settings()


@pytest.fixture
async def store(settings: Settings) -> AsyncIterator[Store]:
    store = await Store.open(settings)
    yield store
    await store.close()


@pytest.fixture
async def ids_table(store: Store) -> str:
    """A bare table "t" with one integer column, created without Ascalon."""
    await store.db.create_table("t", schema=pa.schema([("id", pa.int64())]))
    return "t"
