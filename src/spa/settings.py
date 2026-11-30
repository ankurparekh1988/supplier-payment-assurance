"""Service configuration loaded from ``SPA_``-prefixed environment variables.

Each process gets only the database identity it needs: the API and workers use
:class:`Settings`, migrations use :class:`MigratorSettings`, and the one-off role setup
uses :class:`ProvisionSettings`. No process is given another identity's password.
"""

from pathlib import Path
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_ASYNC_POSTGRES_SCHEME = "postgresql+asyncpg://"


def require_async_postgres_url(value: SecretStr) -> SecretStr:
    """Reject URLs that the asyncpg driver couldn't use.

    Checks the scheme, and that the host, an optional numeric port and the database name
    parse, so a malformed URL fails at startup rather than at first use.

    Args:
        value (SecretStr): The configured database URL.

    Returns:
        SecretStr: The unchanged URL.

    Raises:
        ValueError: If the scheme, host, port or database name is missing or malformed.
            The message never includes the URL.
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


class _DatabaseIdentity(BaseSettings):
    """A database URL plus a separately supplied password.

    Attributes:
        database_url (SecretStr): Async PostgreSQL URL (``postgresql+asyncpg://...``).
            Kept secret so it never appears in reprs or logs.
        database_password (SecretStr | None): Password supplied separately from the URL,
            so it never has to be written into a URL (and needs no URL encoding). When
            set, it replaces any password in ``database_url``.
    """

    # hide_input_in_errors: validation errors otherwise echo the raw value, which would
    # print a malformed URL's password in the startup traceback.
    model_config = SettingsConfigDict(env_prefix="SPA_", extra="ignore", hide_input_in_errors=True)

    database_url: SecretStr
    database_password: SecretStr | None = None

    @field_validator("database_url")
    @classmethod
    def _require_async_postgres(cls, value: SecretStr) -> SecretStr:
        return require_async_postgres_url(value)

    def password(self) -> str | None:
        """Return the separately supplied password, if any.

        Returns:
            str | None: The password, or None to use the URL's own.
        """
        return self.database_password.get_secret_value() if self.database_password else None


class Settings(_DatabaseIdentity):
    """Validated runtime settings for the API (connects as ``spa_app``).

    Construction fails fast when a required setting is missing or malformed, so the
    process never starts with a half-configured database connection.

    Attributes:
        web_dist_dir (Path | None): Directory holding the built web UI, or None to serve
            the API only.
        readiness_timeout_seconds (float): Overall budget for one readiness check,
            covering connection setup and the query. At most 2 seconds, the approved
            readiness contract; tests may set it lower.
    """

    web_dist_dir: Path | None = None
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=2)


class MigratorSettings(_DatabaseIdentity):
    """The migration identity (``spa_migrator``), from ``SPA_MIGRATOR_DATABASE_*``."""

    model_config = SettingsConfigDict(
        env_prefix="SPA_MIGRATOR_", extra="ignore", hide_input_in_errors=True
    )


class ProvisionSettings(_DatabaseIdentity):
    """The database administrator, used only to create roles and schemas.

    Read from ``SPA_PROVISION_DATABASE_*``. Login-role passwords are optional: a role
    whose password isn't supplied keeps its current one, and a new role without one
    can't log in.

    Attributes:
        migrator_password (SecretStr | None): Password for ``spa_migrator``.
        app_password (SecretStr | None): Password for ``spa_app``.
        worker_password (SecretStr | None): Password for ``spa_worker``.
        scanner_password (SecretStr | None): Password for ``spa_scanner``.
        dispatcher_password (SecretStr | None): Password for ``spa_dispatcher``.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_PROVISION_", extra="ignore", hide_input_in_errors=True
    )

    migrator_password: SecretStr | None = None
    app_password: SecretStr | None = None
    worker_password: SecretStr | None = None
    scanner_password: SecretStr | None = None
    dispatcher_password: SecretStr | None = None

    def role_passwords(self) -> dict[str, str]:
        """Return the supplied login-role passwords, keyed by role name.

        Returns:
            dict[str, str]: Role name to password, for the passwords that were set.
        """
        supplied = {
            "spa_migrator": self.migrator_password,
            "spa_app": self.app_password,
            "spa_worker": self.worker_password,
            "spa_scanner": self.scanner_password,
            "spa_dispatcher": self.dispatcher_password,
        }
        return {role: secret.get_secret_value() for role, secret in supplied.items() if secret}
