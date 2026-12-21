import resource
from typing import Any

import pytest
from pydantic import ValidationError

from ascalon.__main__ import raise_file_limit
from ascalon.config import Settings
from ascalon.errors import translate


def make(**values: Any) -> Settings:
    base: dict[str, Any] = {
        "s3_uri": "s3://bucket/x",
        "s3_access_key": "a",
        "s3_secret_key": "topsecret",
    }
    return Settings(**(base | values))


def test_secrets_are_not_shown():
    assert "topsecret" not in repr(make())
    assert "topsecret" not in make().model_dump_json()


def test_uri_must_be_s3():
    with pytest.raises(ValidationError):
        make(s3_uri="/tmp/x")


def test_uri_needs_a_bucket():
    with pytest.raises(ValidationError):
        make(s3_uri="s3://")


def test_trailing_slash_is_removed():
    assert make(s3_uri="s3://bucket/x/").s3_uri == "s3://bucket/x"


def test_settings_come_from_the_environment(monkeypatch):
    monkeypatch.setenv("ASCALON_BATCH_SIZE", "12")
    assert make().batch_size == 12


def test_s3_outage_becomes_503():
    e = translate(RuntimeError("lance error: LanceError(IO): Generic S3 error: ..."))
    assert (e.status, e.code) == (503, "storage_unavailable")


def test_bad_filter_becomes_422():
    assert translate(ValueError("Invalid input, Error parsing statement")).status == 422


def test_anything_else_is_internal_and_hides_the_cause():
    e = translate(KeyError("private detail"))
    assert (e.status, e.code) == (500, "internal")
    assert "private detail" not in e.message


def test_local_file_errors_are_not_blamed_on_s3():
    e = translate(RuntimeError("LanceError(IO): Too many open files (os error 24) at /tmp/x"))
    assert (e.status, e.code) == (500, "internal")


def test_refused_connection_is_blamed_on_s3():
    e = translate(RuntimeError("LanceError(IO): Generic S3 error: refused (os error 111)"))
    assert e.code == "storage_unavailable"


def test_open_file_limit_is_raised():
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    before = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (512, hard))
        raise_file_limit()
        assert resource.getrlimit(resource.RLIMIT_NOFILE)[0] == hard
    finally:
        resource.setrlimit(resource.RLIMIT_NOFILE, before)


def test_failed_connection_is_a_storage_error():
    """LanceDB words it differently when it connects than for a table."""
    text = 'Invalid input, Failed to connect to namespace: IO { source: Generic { store: "S3", '
    e = translate(ValueError(text + "source: ConnectError (Os { code: 111 })"))
    assert (e.status, e.code) == (503, "storage_unavailable")


def test_files_of_128_mib_unless_told_otherwise():
    assert make().file_bytes == 128 * 2**20
    assert make(file_bytes=512 * 2**20).file_bytes == 512 * 2**20
    with pytest.raises(ValidationError):
        make(file_bytes=2**20 - 1)  # below Lance's upload part and Garage's block
