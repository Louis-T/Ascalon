"""Waiting for S3 before the server starts."""

import asyncio
import contextlib
import time

import pytest
from stack import HOST, PORTS, S3_ENDPOINT

from ascalon.__main__ import CannotStart, wait_for_storage
from ascalon.store import Store


async def test_a_new_path_is_created(make_settings):
    settings = make_settings()
    settings = make_settings(s3_uri=f"{settings.s3_uri}/not/there/yet")
    await wait_for_storage(settings)
    store = await Store.open(settings)
    assert await store.names() == []
    await store.close()


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"s3_uri": "s3://absent/x"}, f"bucket 'absent' does not exist on {S3_ENDPOINT}"),
        ({"s3_secret_key": "0" * 64}, "AccessDenied: Forbidden: Invalid signature"),
        ({"s3_region": "wrong"}, "AuthorizationHeaderMalformed"),
        ({"s3_allow_http": False}, "ASCALON_S3_ALLOW_HTTP"),
    ],
)
async def test_wrong_settings_stop_at_once(make_settings, values, message):
    start = time.monotonic()
    with pytest.raises(CannotStart) as stopped:
        await wait_for_storage(make_settings(**values))
    assert message in str(stopped.value)
    assert "\n" not in str(stopped.value)
    assert time.monotonic() - start < 15


async def test_waits_for_s3_to_answer(make_settings, unused_tcp_port):
    """S3 is reached through a port that only opens after a first failure."""

    async def copy(reader, writer):
        with contextlib.suppress(ConnectionError):
            while data := await reader.read(65_536):
                writer.write(data)
                await writer.drain()
        writer.close()

    async def forward(reader, writer):
        s3_reader, s3_writer = await asyncio.open_connection(HOST, int(PORTS["GARAGE_PORT"]))
        await asyncio.gather(copy(reader, s3_writer), copy(s3_reader, writer))

    endpoint = f"http://127.0.0.1:{unused_tcp_port}"
    waiting = asyncio.create_task(wait_for_storage(make_settings(s3_endpoint=endpoint)))
    await asyncio.sleep(8)  # LanceDB itself gives up after about 5 seconds
    assert not waiting.done()
    server = await asyncio.start_server(forward, "127.0.0.1", unused_tcp_port)
    await asyncio.wait_for(waiting, 30)
    server.close()


async def test_gives_up_when_s3_never_answers(make_settings, unused_tcp_port):
    endpoint = f"http://127.0.0.1:{unused_tcp_port}"
    with pytest.raises(CannotStart, match=f"{endpoint} did not answer correctly"):
        await wait_for_storage(make_settings(s3_endpoint=endpoint), patience=1)
