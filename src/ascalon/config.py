"""Server settings. Nothing here describes a table."""

from typing import Any

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Read from environment variables prefixed with ASCALON_. Times are in seconds."""

    model_config = SettingsConfigDict(env_prefix="ASCALON_")

    s3_uri: str
    s3_endpoint: str | None = None
    s3_region: str = "us-east-1"
    s3_access_key: SecretStr
    s3_secret_key: SecretStr
    s3_allow_http: bool = False

    batch_size: int = Field(10_000, ge=1)
    batch_max_wait: float = Field(1.0, ge=0)
    write_timeout: float = Field(30.0, gt=0)
    queue_limit: int = Field(100_000, ge=1)
    shutdown_timeout: float = Field(60.0, gt=0)

    unindexed_rows_limit: int = Field(50_000, ge=1)
    compact_after_commits: int = Field(100, ge=1)
    maintenance_interval: float = Field(300.0, gt=0)
    # Files a cleaning makes, at most. Never raise it on a table that has been cleaned:
    # every file made until then would count as small and be merged again.
    file_bytes: int = Field(128 * 2**20, ge=2**20)

    # Searches in progress read old versions, so some must be kept.
    version_retention: float = Field(86_400.0, ge=60)
    index_cache_bytes: int = Field(4 * 1024**3, ge=0)
    prewarm: bool = True
    # Hides what changes something from the web page. The API itself stays open.
    ui_read_only: bool = False

    @field_validator("s3_uri")
    @classmethod
    def _bucket_uri(cls, value: str) -> str:
        value = value.rstrip("/")
        if not value.startswith("s3://") or len(value) == len("s3://"):
            raise ValueError("must look like s3://bucket or s3://bucket/prefix")
        return value

    def public(self) -> dict[str, Any]:
        """Every setting by the name of its variable, except the secrets."""
        prefix = self.model_config.get("env_prefix", "")
        values = ((name, getattr(self, name)) for name in type(self).model_fields)
        return {
            f"{prefix}{name}".upper(): value
            for name, value in values
            if not isinstance(value, SecretStr)
        }

    def storage_options(self) -> dict[str, str]:
        """The options LanceDB needs to reach the bucket. Contains secrets."""
        options = {
            "aws_access_key_id": self.s3_access_key.get_secret_value(),
            "aws_secret_access_key": self.s3_secret_key.get_secret_value(),
            "aws_region": self.s3_region,
            "allow_http": str(self.s3_allow_http).lower(),
        }
        if self.s3_endpoint:
            options["aws_endpoint"] = self.s3_endpoint
        return options
