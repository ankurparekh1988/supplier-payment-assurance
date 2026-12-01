"""Service configuration loaded from ``SPA_``-prefixed environment variables.

Each process gets only the database identity it needs: the API and workers use
:class:`Settings`, migrations use :class:`MigratorSettings`, and the one-off role setup
uses :class:`ProvisionSettings`. No process is given another identity's password.
"""

import base64
import binascii
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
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
        entra_api_client_id (str | None): The API registration's client id.
        entra_spa_client_id (str | None): The web client's id.
        entra_allowed_tenants (str | None): Comma-separated directory ids.
        entra_access_auth_time (bool): Trust access-token ``auth_time``; must stay
            false until the real-provider check.
        pseudonym_key (SecretStr | None): Base64 key, at least 32 bytes, for subject
            pseudonyms. Never committed; no default.
    """

    web_dist_dir: Path | None = None
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=2)
    entra_api_client_id: str | None = None
    entra_spa_client_id: str | None = None
    entra_allowed_tenants: str | None = None
    entra_access_auth_time: bool = False
    pseudonym_key: SecretStr | None = None

    @field_validator(
        "entra_api_client_id",
        "entra_spa_client_id",
        "entra_allowed_tenants",
        "pseudonym_key",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        # Compose passes unset variables through as empty strings.
        return None if value == "" else value

    @model_validator(mode="after")
    def _auth_all_or_nothing(self) -> "Settings":
        values = (
            self.entra_api_client_id,
            self.entra_spa_client_id,
            self.entra_allowed_tenants,
            self.pseudonym_key,
        )
        if all(v is None for v in values):
            return self
        if any(v is None for v in values):
            raise ValueError(
                "set all of SPA_ENTRA_API_CLIENT_ID, SPA_ENTRA_SPA_CLIENT_ID, "
                "SPA_ENTRA_ALLOWED_TENANTS and SPA_PSEUDONYM_KEY, or none of them"
            )
        if self.entra_access_auth_time:
            # Stays off until the real-provider check (A9) shows it can be trusted.
            raise ValueError("SPA_ENTRA_ACCESS_AUTH_TIME must be false")
        _canonical_uuid(self.entra_api_client_id, "SPA_ENTRA_API_CLIENT_ID")
        _canonical_uuid(self.entra_spa_client_id, "SPA_ENTRA_SPA_CLIENT_ID")
        if self.entra_api_client_id == self.entra_spa_client_id:
            raise ValueError(
                "SPA_ENTRA_API_CLIENT_ID and SPA_ENTRA_SPA_CLIENT_ID must be different "
                "registrations"
            )
        self.allowed_tenants()
        self.pseudonym_key_bytes()
        return self

    @property
    def auth_configured(self) -> bool:
        """Whether sign-in is configured; without it, protected routes return 503.

        Returns:
            bool: True when every authentication setting is present.
        """
        return self.pseudonym_key is not None

    def allowed_tenants(self) -> frozenset[UUID]:
        """Parse the directory allow-list.

        Returns:
            frozenset[UUID]: Accepted directories.

        Raises:
            ValueError: If the list is empty or an entry isn't a canonical UUID.
        """
        names = [n.strip() for n in (self.entra_allowed_tenants or "").split(",") if n.strip()]
        if not names:
            raise ValueError("SPA_ENTRA_ALLOWED_TENANTS needs at least one directory id")
        return frozenset(_canonical_uuid(n, "SPA_ENTRA_ALLOWED_TENANTS") for n in names)

    def pseudonym_key_bytes(self) -> bytes:
        """Decode the pseudonym key.

        Returns:
            bytes: At least 32 bytes.

        Raises:
            ValueError: If it isn't base64 of at least 32 bytes. The message never
                includes the value.
        """
        raw = self.pseudonym_key.get_secret_value() if self.pseudonym_key else ""
        try:
            key = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            raise ValueError("SPA_PSEUDONYM_KEY must be base64") from None
        if len(key) < 32:
            raise ValueError("SPA_PSEUDONYM_KEY must decode to at least 32 bytes")
        return key


def _canonical_uuid(value: str | None, name: str) -> UUID:
    try:
        parsed = UUID(value or "")
    except ValueError:
        raise ValueError(f"{name} must be a UUID") from None
    if str(parsed) != value:
        raise ValueError(f"{name} must be a lower-case hyphenated UUID")
    return parsed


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
