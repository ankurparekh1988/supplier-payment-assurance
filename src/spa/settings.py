"""Service configuration loaded from ``SPA_``-prefixed environment variables."""

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ASYNC_POSTGRES_SCHEME = "postgresql+asyncpg://"


class Settings(BaseSettings):
    """Validated runtime settings.

    Construction fails fast when a required setting is missing or malformed, so the
    process never starts with a half-configured database connection.

    Attributes:
        database_url (SecretStr): Async PostgreSQL URL (``postgresql+asyncpg://...``).
            Kept secret so it never appears in reprs or logs.
        database_password (SecretStr | None): Password supplied separately from the URL,
            so it never has to be written into a URL (and needs no URL encoding). When
            set, it replaces any password in ``database_url``.
        web_dist_dir (Path | None): Directory holding the built web UI, or None to serve
            the API only.
        readiness_timeout_seconds (float): Overall budget for one readiness check,
            covering connection setup and the query. At most 2 seconds, the approved
            readiness contract; tests may set it lower.
    """

    # hide_input_in_errors: validation errors otherwise echo the raw value, which would
    # print a malformed URL's password in the startup traceback.
    model_config = SettingsConfigDict(env_prefix="SPA_", extra="ignore", hide_input_in_errors=True)

    database_url: SecretStr
    database_password: SecretStr | None = None
    web_dist_dir: Path | None = None
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=2)

    @field_validator("database_url")
    @classmethod
    def _require_async_postgres(cls, value: SecretStr) -> SecretStr:
        """Reject URLs that the asyncpg driver couldn't use.

        Checks the scheme, and that the host, an optional numeric port and the database
        name parse, so a malformed URL fails here rather than later at startup.

        Args:
            value (SecretStr): The configured database URL.

        Returns:
            SecretStr: The unchanged URL.

        Raises:
            ValueError: If the scheme, host, port or database name is missing or
                malformed. The message never includes the URL.
        """
        url = value.get_secret_value()
        # Messages name the rule only; never echo the URL, which may hold a password.
        if not url.startswith(_ASYNC_POSTGRES_SCHEME):
            raise ValueError(f"database_url must start with {_ASYNC_POSTGRES_SCHEME}")
        try:
            parts = urlsplit(url)
            _ = parts.port  # raises ValueError for a non-numeric or out-of-range port
        except ValueError:
            raise ValueError("database_url is malformed") from None
        if not parts.hostname or not parts.path.strip("/"):
            raise ValueError("database_url needs a host and a database name")
        return value
