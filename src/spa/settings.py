"""Service configuration loaded from ``SPA_``-prefixed environment variables.

Each process gets only the database identity it needs: the API and workers use
:class:`Settings`, migrations use :class:`MigratorSettings`, and the one-off role setup
uses :class:`ProvisionSettings`. No process is given another identity's password.
"""

import base64
import binascii
import re
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from spa.db.auth import DatabaseAuth, DatabaseAuthMode
from spa.domain.rules import DEFAULT_METHOD, RRF_K, Method

_ASYNC_POSTGRES_SCHEME = "postgresql+asyncpg://"
# Azure Storage queue names: 3-63 lower-case letters, digits and single hyphens.
_QUEUE_NAME = re.compile(r"[a-z0-9](?:-?[a-z0-9]){2,62}")
WindowStateSource = Literal["local-open", "database"]
"""Where window state is read from: ``local-open`` (local development, always open) or
``database`` (hosted: the state row, with every transaction admitted against it)."""


def decode_key(value: SecretStr | None, name: str) -> bytes:
    """Decode a base64 key of at least 32 bytes.

    Args:
        value (SecretStr | None): The configured value.
        name (str): The variable name, for the error message.

    Returns:
        bytes: The key.

    Raises:
        ValueError: If it isn't base64 of at least 32 bytes. The message never
            includes the value.
    """
    raw = value.get_secret_value() if value else ""
    try:
        key = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError(f"{name} must be base64") from None
    if len(key) < 32:
        raise ValueError(f"{name} must decode to at least 32 bytes")
    return key


def _queue_target(
    connection: SecretStr | None,
    account_url: str | None,
    mode: DatabaseAuthMode,
    *,
    required: bool,
) -> None:
    # One queue target: the local connection string, or the account URL with the
    # process's managed identity (the same one its database login uses).
    if (connection is not None and account_url is not None) or (
        required and connection is None and account_url is None
    ):
        raise ValueError("set exactly one of SPA_QUEUE_CONNECTION and SPA_QUEUE_ACCOUNT_URL")
    if account_url is None:
        return
    parts = urlsplit(account_url)
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or not host.endswith(".queue.core.windows.net")
        or parts.path.strip("/")
    ):
        raise ValueError("SPA_QUEUE_ACCOUNT_URL must be https://<account>.queue.core.windows.net")
    if mode is not DatabaseAuthMode.ENTRA_MI:
        raise ValueError(
            "SPA_QUEUE_ACCOUNT_URL needs SPA_DATABASE_AUTH=entra-mi (the same identity)"
        )


def _queue_name(value: str) -> str:
    if not _QUEUE_NAME.fullmatch(value):
        raise ValueError("queue names are 3-63 lower-case letters, digits and single hyphens")
    return value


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
    """A database URL plus how this process authenticates to it.

    Attributes:
        database_url (SecretStr): Async PostgreSQL URL (``postgresql+asyncpg://...``).
            Kept secret so it never appears in reprs or logs.
        database_password (SecretStr | None): Password supplied separately from the URL,
            so it never has to be written into a URL (and needs no URL encoding). When
            set, it replaces any password in ``database_url``. Password mode only.
        database_auth (DatabaseAuthMode): ``password`` (the default, local), ``entra-mi``
            or ``entra-oidc``. Chosen explicitly; nothing falls back to another mode.
        azure_client_id (str | None): The Entra identity's client id, required in the
            Entra modes and refused in password mode.
        azure_tenant_id (str | None): The directory id, required in ``entra-oidc`` mode.
    """

    # hide_input_in_errors: validation errors otherwise echo the raw value, which would
    # print a malformed URL's password in the startup traceback.
    model_config = SettingsConfigDict(env_prefix="SPA_", extra="ignore", hide_input_in_errors=True)

    database_url: SecretStr
    database_password: SecretStr | None = None
    database_auth: DatabaseAuthMode = DatabaseAuthMode.PASSWORD
    azure_client_id: str | None = None
    azure_tenant_id: str | None = None

    @field_validator("database_url")
    @classmethod
    def _require_async_postgres(cls, value: SecretStr) -> SecretStr:
        return require_async_postgres_url(value)

    @field_validator("database_password", "azure_client_id", "azure_tenant_id", mode="before")
    @classmethod
    def _unset_if_empty(cls, value: Any) -> Any:
        # Compose passes unset variables through as empty strings.
        return None if value == "" else value

    @model_validator(mode="after")
    def _auth_matches_mode(self) -> "_DatabaseIdentity":
        prefix = str(self.model_config.get("env_prefix", ""))
        if self.database_auth is DatabaseAuthMode.PASSWORD:
            if self.azure_client_id is not None or self.azure_tenant_id is not None:
                raise ValueError(
                    f"{prefix}AZURE_* is set but {prefix}DATABASE_AUTH is password; "
                    "set the mode explicitly"
                )
            return self
        if (
            self.database_password is not None
            or urlsplit(self.database_url.get_secret_value()).password
        ):
            raise ValueError(f"{prefix}DATABASE_AUTH={self.database_auth} takes no password")
        _canonical_uuid(self.azure_client_id, f"{prefix}AZURE_CLIENT_ID")
        if self.database_auth is DatabaseAuthMode.ENTRA_OIDC:
            _canonical_uuid(self.azure_tenant_id, f"{prefix}AZURE_TENANT_ID")
        elif self.azure_tenant_id is not None:
            raise ValueError(f"{prefix}AZURE_TENANT_ID is used only with entra-oidc")
        return self

    def password(self) -> str | None:
        """Return the separately supplied password, if any.

        Returns:
            str | None: The password, or None to use the URL's own.
        """
        return self.database_password.get_secret_value() if self.database_password else None

    def auth(self) -> DatabaseAuth:
        """This identity's authentication, for :func:`spa.db.auth.database_target`.

        Returns:
            DatabaseAuth: The mode and what it needs.
        """
        return DatabaseAuth(
            self.database_auth,
            self.password(),
            client_id=self.azure_client_id,
            tenant_id=self.azure_tenant_id,
        )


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
        session_idle_minutes (int): A session ends after this many minutes without a
            request, 1 to 60. The web page follows the same value through ``/me``.
    """

    web_dist_dir: Path | None = None
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=2)
    entra_api_client_id: str | None = None
    entra_spa_client_id: str | None = None
    entra_allowed_tenants: str | None = None
    entra_access_auth_time: bool = False
    pseudonym_key: SecretStr | None = None
    session_idle_minutes: int = Field(default=15, ge=1, le=60)
    queue_connection: SecretStr | None = None
    queue_account_url: str | None = None
    queue_work: str = "spa-work"
    envelope_key: SecretStr | None = None
    window_state: WindowStateSource | None = None

    @field_validator(
        "entra_api_client_id",
        "entra_spa_client_id",
        "entra_allowed_tenants",
        "pseudonym_key",
        "queue_connection",
        "queue_account_url",
        "envelope_key",
        "window_state",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        # Compose passes unset variables through as empty strings.
        return None if value == "" else value

    @field_validator("queue_work")
    @classmethod
    def _queue_name(cls, value: str) -> str:
        return _queue_name(value)

    @model_validator(mode="after")
    def _fast_path_all_or_nothing(self) -> "Settings":
        # The API holds the envelope key only to publish after commit (R23 Q1).
        _queue_target(
            self.queue_connection, self.queue_account_url, self.database_auth, required=False
        )
        if self.queue_configured != (self.envelope_key is not None):
            raise ValueError(
                "set a queue (SPA_QUEUE_CONNECTION or SPA_QUEUE_ACCOUNT_URL) and "
                "SPA_ENVELOPE_KEY, or neither"
            )
        if self.envelope_key is not None:
            decode_key(self.envelope_key, "SPA_ENVELOPE_KEY")
        return self

    @property
    def queue_configured(self) -> bool:
        """Whether the post-commit fast path has a queue.

        Returns:
            bool: True when a connection string or account URL is set.
        """
        return self.queue_connection is not None or self.queue_account_url is not None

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

    def envelope_key_bytes(self) -> bytes | None:
        """Decode the envelope key, if the fast path is configured.

        Returns:
            bytes | None: The key, or None.
        """
        if self.envelope_key is None:
            return None
        return decode_key(self.envelope_key, "SPA_ENVELOPE_KEY")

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
        return decode_key(self.pseudonym_key, "SPA_PSEUDONYM_KEY")


def _canonical_uuid(value: str | None, name: str) -> UUID:
    try:
        parsed = UUID(value or "")
    except ValueError:
        raise ValueError(f"{name} must be a UUID") from None
    if str(parsed) != value:
        raise ValueError(f"{name} must be a lower-case hyphenated UUID")
    return parsed


class DatabaseJobSettings(_DatabaseIdentity):
    """Settings for jobs that need only the database: retention and ingestion.

    The job connects as its own identity through ``SPA_DATABASE_URL`` and checks it at
    startup. No queue or envelope key: these jobs never touch the queue.

    Attributes:
        window_state (WindowStateSource): Where window state is read from; must be
            chosen explicitly.
    """

    window_state: WindowStateSource


class JobSettings(DatabaseJobSettings):
    """Settings for the queue jobs: the worker and the dispatcher.

    Everything here is required: a job never starts half-configured.

    Attributes:
        queue_connection (SecretStr | None): Storage connection string (local). Never
            logged.
        queue_account_url (str | None): The queue account URL (Azure), used with the
            job's managed identity. Exactly one of the two is set.
        queue_work (str): The work queue's name.
        queue_poison (str): The poison queue's name.
        envelope_key (SecretStr): Base64 key, at least 32 bytes. No default.
    """

    queue_connection: SecretStr | None = None
    queue_account_url: str | None = None
    queue_work: str = "spa-work"
    queue_poison: str = "spa-poison"
    envelope_key: SecretStr

    @field_validator("queue_work", "queue_poison")
    @classmethod
    def _queue_names(cls, value: str) -> str:
        return _queue_name(value)

    @model_validator(mode="after")
    def _check_key(self) -> "JobSettings":
        _queue_target(
            self.queue_connection, self.queue_account_url, self.database_auth, required=True
        )
        decode_key(self.envelope_key, "SPA_ENVELOPE_KEY")
        if self.queue_work == self.queue_poison:
            raise ValueError("the work and poison queues must differ")
        return self

    def envelope_key_bytes(self) -> bytes:
        """Decode the envelope key.

        Returns:
            bytes: At least 32 bytes.
        """
        return decode_key(self.envelope_key, "SPA_ENVELOPE_KEY")


class ProbeSettings(_DatabaseIdentity):
    """An identity whose fence is being proved (``SPA_DATABASE_*``): it should be refused."""


class CheckpointSettings(_DatabaseIdentity):
    """The checkpoint principal (``spa_checkpoint``), from ``SPA_CHECKPOINT_DATABASE_*``."""

    model_config = SettingsConfigDict(
        env_prefix="SPA_CHECKPOINT_", extra="ignore", hide_input_in_errors=True
    )


class StoreSettings(BaseSettings):
    """The checkpoint store (``SPA_STORE_*``): Entra in Azure, the emulator locally.

    Attributes:
        connection (SecretStr | None): Only ``UseDevelopmentStorage=true`` (Azurite): an
            account key never reaches this code.
        account_url (str | None): ``https://<account>.blob.core.windows.net``.
        auth (DatabaseAuthMode): ``entra-oidc`` (workflows) or ``entra-mi``.
        azure_client_id (str | None): The identity's client id.
        azure_tenant_id (str | None): The directory id, for ``entra-oidc``.
        archives (str): The archive container.
        status (str): The proof container.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_STORE_", extra="ignore", hide_input_in_errors=True
    )

    connection: SecretStr | None = None
    account_url: str | None = None
    auth: DatabaseAuthMode = DatabaseAuthMode.ENTRA_OIDC
    azure_client_id: str | None = None
    azure_tenant_id: str | None = None
    archives: str = "window-checkpoints"
    status: str = "checkpoint-status"

    @model_validator(mode="after")
    def _one_target(self) -> "StoreSettings":
        if (self.connection is None) == (self.account_url is None):
            raise ValueError("set exactly one of SPA_STORE_CONNECTION and SPA_STORE_ACCOUNT_URL")
        if self.connection is not None:
            if self.connection.get_secret_value() != "UseDevelopmentStorage=true":
                raise ValueError("SPA_STORE_CONNECTION accepts only the local emulator")
            return self
        parts = urlsplit(self.account_url or "")
        host = parts.hostname or ""
        if (
            parts.scheme != "https"
            or not host.endswith(".blob.core.windows.net")
            or parts.path.strip("/")
        ):
            raise ValueError(
                "SPA_STORE_ACCOUNT_URL must be https://<account>.blob.core.windows.net"
            )
        if self.auth is DatabaseAuthMode.PASSWORD:
            raise ValueError("SPA_STORE_AUTH must be entra-oidc or entra-mi")
        _canonical_uuid(self.azure_client_id, "SPA_STORE_AZURE_CLIENT_ID")
        if self.auth is DatabaseAuthMode.ENTRA_OIDC:
            _canonical_uuid(self.azure_tenant_id, "SPA_STORE_AZURE_TENANT_ID")
        return self


AiMode = Literal["fake", "azure"]
"""``fake`` (the default: deterministic fakes, no provider) or ``azure``."""
COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
_OPENAI_SCOPES = frozenset({COGNITIVE_SCOPE, "https://ai.azure.com/.default"})
_COGNITIVE_SCOPES = frozenset({COGNITIVE_SCOPE})
# One resource label on an Azure AI domain; nothing else is ever called.
_AI_HOST = re.compile(
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"\.(?:openai\.azure\.com|services\.ai\.azure\.com|cognitiveservices\.azure\.com)"
)
_DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def _ai_origin(value: str | None, name: str) -> str:
    try:
        parts = urlsplit(value or "")
        port = parts.port
    except ValueError:
        raise ValueError(f"{name} must be an https Azure AI origin") from None
    host = parts.hostname or ""
    if (
        parts.scheme != "https"
        or parts.username is not None
        or parts.password is not None
        or port is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or not _AI_HOST.fullmatch(host)
    ):
        raise ValueError(f"{name} must be an https Azure AI origin with no path, query or port")
    return f"https://{host}"


AiCredential = Literal["managed-identity", "azure-cli"]
"""The identity AI calls are signed with (``SPA_AI_CREDENTIAL``)."""


class AiSettings(BaseSettings):
    """The AI services (``SPA_AI_*``): fakes by default, keyless Entra in Azure.

    Callers never pass a URL, deployment or credential; every value is validated here.
    Until SPA-39's spend gate exists, azure mode refuses every call before a token is
    requested.

    Attributes:
        mode (AiMode): ``fake`` or ``azure``: whether this process may call live AI at all.
            The spend ledger's month switch then decides whether a call is made.
        openai_endpoint (str | None): Azure OpenAI origin (chat and embeddings).
        safety_endpoint (str | None): Content Safety origin (Prompt Shields).
        language_endpoint (str | None): Language origin (PII detection).
        chat_deployment (str | None): The chat deployment name.
        embedding_deployment (str | None): The embedding deployment name.
        openai_scope (str): Token scope for Azure OpenAI.
        cognitive_scope (str): Token scope for Content Safety and Language.
        auth (DatabaseAuthMode): ``entra-mi`` or ``entra-oidc``.
        azure_client_id (str | None): The identity's client id.
        azure_tenant_id (str | None): The directory id, for ``entra-oidc``.
        credential (AiCredential): Which identity signs AI calls: the managed identity
            (hosted, the default) or the operator's Azure CLI sign-in, for a run from a
            checkout only.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_AI_", extra="ignore", hide_input_in_errors=True
    )

    mode: AiMode = "fake"
    openai_endpoint: str | None = None
    safety_endpoint: str | None = None
    language_endpoint: str | None = None
    chat_deployment: str | None = None
    embedding_deployment: str | None = None
    openai_scope: str = COGNITIVE_SCOPE
    cognitive_scope: str = COGNITIVE_SCOPE
    auth: DatabaseAuthMode = DatabaseAuthMode.ENTRA_MI
    azure_client_id: str | None = None
    azure_tenant_id: str | None = None
    credential: AiCredential = "managed-identity"

    @field_validator(
        "openai_endpoint",
        "safety_endpoint",
        "language_endpoint",
        "chat_deployment",
        "embedding_deployment",
        "azure_client_id",
        "azure_tenant_id",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        # Compose passes unset variables through as empty strings.
        return None if value == "" else value

    @model_validator(mode="after")
    def _azure_complete(self) -> "AiSettings":
        azure_only = (
            self.openai_endpoint,
            self.safety_endpoint,
            self.language_endpoint,
            self.chat_deployment,
            self.embedding_deployment,
            self.azure_client_id,
            self.azure_tenant_id,
        )
        if self.mode == "fake":
            if any(v is not None for v in azure_only):
                raise ValueError("SPA_AI_* service settings need SPA_AI_MODE=azure")
            return self
        self.openai_endpoint = _ai_origin(self.openai_endpoint, "SPA_AI_OPENAI_ENDPOINT")
        self.safety_endpoint = _ai_origin(self.safety_endpoint, "SPA_AI_SAFETY_ENDPOINT")
        self.language_endpoint = _ai_origin(self.language_endpoint, "SPA_AI_LANGUAGE_ENDPOINT")
        for name, value in (
            ("SPA_AI_CHAT_DEPLOYMENT", self.chat_deployment),
            ("SPA_AI_EMBEDDING_DEPLOYMENT", self.embedding_deployment),
        ):
            if not _DEPLOYMENT.fullmatch(value or ""):
                raise ValueError(f"{name} must be a deployment name")
        if self.openai_scope not in _OPENAI_SCOPES:
            raise ValueError("SPA_AI_OPENAI_SCOPE must be an Azure OpenAI token scope")
        if self.cognitive_scope not in _COGNITIVE_SCOPES:
            raise ValueError("SPA_AI_COGNITIVE_SCOPE must be the Cognitive Services token scope")
        if self.auth is DatabaseAuthMode.PASSWORD:
            raise ValueError("SPA_AI_AUTH must be entra-mi or entra-oidc")
        if self.credential == "azure-cli":
            # The operator's own sign-in names no identity, so a stray id is a mistake.
            if self.azure_client_id is not None or self.azure_tenant_id is not None:
                raise ValueError(
                    "SPA_AI_AZURE_CLIENT_ID and SPA_AI_AZURE_TENANT_ID are not used with "
                    "SPA_AI_CREDENTIAL=azure-cli"
                )
            return self
        _canonical_uuid(self.azure_client_id, "SPA_AI_AZURE_CLIENT_ID")
        if self.auth is DatabaseAuthMode.ENTRA_OIDC:
            _canonical_uuid(self.azure_tenant_id, "SPA_AI_AZURE_TENANT_ID")
        elif self.azure_tenant_id is not None:
            raise ValueError("SPA_AI_AZURE_TENANT_ID is used only with entra-oidc")
        return self


class KeySettings(BaseSettings):
    """The two application keys, fingerprinted into checkpoints and checked on restore.

    Attributes:
        pseudonym_key (SecretStr): ``SPA_PSEUDONYM_KEY``.
        envelope_key (SecretStr): ``SPA_ENVELOPE_KEY``.
    """

    model_config = SettingsConfigDict(env_prefix="SPA_", extra="ignore", hide_input_in_errors=True)

    pseudonym_key: SecretStr
    envelope_key: SecretStr

    def keys(self) -> dict[str, bytes]:
        """Decode both keys.

        Returns:
            dict[str, bytes]: ``pseudonym`` and ``envelope``.
        """
        return {
            "pseudonym": decode_key(self.pseudonym_key, "SPA_PSEUDONYM_KEY"),
            "envelope": decode_key(self.envelope_key, "SPA_ENVELOPE_KEY"),
        }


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
        checkpoint_password (SecretStr | None): Password for ``spa_checkpoint`` (local
            only; it stays NOLOGIN until the checkpoint step unfences it).
        entra_principals (str | None): Hosted only: ``role=object-id`` pairs, comma
            separated, mapping login roles to their Entra identities.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_PROVISION_", extra="ignore", hide_input_in_errors=True
    )

    migrator_password: SecretStr | None = None
    app_password: SecretStr | None = None
    worker_password: SecretStr | None = None
    scanner_password: SecretStr | None = None
    dispatcher_password: SecretStr | None = None
    checkpoint_password: SecretStr | None = None
    entra_principals: str | None = None

    @model_validator(mode="after")
    def _password_or_entra(self) -> "ProvisionSettings":
        if both := sorted(set(self.role_passwords()) & set(self.entra_principal_ids())):
            raise ValueError(f"{', '.join(both)}: set a password or an Entra principal, not both")
        return self

    def entra_principal_ids(self) -> dict[str, str]:
        """Parse ``SPA_PROVISION_ENTRA_PRINCIPALS`` (``role=object-id,...``), hosted only.

        Returns:
            dict[str, str]: Login role name to the identity's object id. Validated when
                applied, before any statement runs.

        Raises:
            ValueError: If an entry isn't ``role=object-id`` or a role repeats.
        """
        mapping: dict[str, str] = {}
        for entry in (self.entra_principals or "").split(","):
            if not entry.strip():
                continue
            role, separator, object_id = entry.strip().partition("=")
            if not separator or not role or role in mapping:
                raise ValueError("SPA_PROVISION_ENTRA_PRINCIPALS entries are role=object-id")
            mapping[role] = object_id
        return mapping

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
            "spa_checkpoint": self.checkpoint_password,
        }
        return {role: secret.get_secret_value() for role, secret in supplied.items() if secret}


LedgerAuth = Literal["entra-mi", "entra-oidc", "entra-cli"]
"""The worker's managed identity, a workflow's OIDC identity, or the owner's Azure CLI."""
_TABLE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{2,62}")
_CONTAINER = re.compile(r"[a-z0-9](?:[a-z0-9]|-(?=[a-z0-9])){2,62}")


def _storage_url(value: str | None, name: str, service: str, *, path: bool) -> str:
    """An https Azure Storage URL for ``service`` with exactly the path shape required."""
    parts = urlsplit(value or "")
    host = parts.hostname or ""
    segments = [s for s in parts.path.split("/") if s]
    shape_ok = (len(segments) == 1 and _CONTAINER.fullmatch(segments[0])) if path else not segments
    if (
        parts.scheme != "https"
        or not re.fullmatch(rf"[a-z0-9]{{3,24}}\.{service}\.core\.windows\.net", host)
        or parts.query
        or parts.fragment
        or parts.username is not None
        or not shape_ok
    ):
        shape = "/<container>" if path else ""
        raise ValueError(f"{name} must be https://<account>.{service}.core.windows.net{shape}")
    return f"https://{host}" + (f"/{segments[0]}" if path else "")


class ScreeningSettings(BaseSettings):
    """Screening limits (``SPA_SCREENING_*``) and the Companies House key, for its CLI.

    Every limit is a setting, changeable without a code change. The key is
    ``COMPANIES_HOUSE_API_KEY`` (hosted: a Key Vault secret); never logged or returned.

    Attributes:
        companies_house_api_key (SecretStr | None): The key; without it every call is
            ``NO_KEY``.
        companies_house_url (str): The API origin (HTTPS).
        window_requests (int): Requests in any window, shared with related checks.
        window_seconds (float): The window's length.
        supplier_requests (int): Requests per supplier per process.
        pages (int): Search pages read at most (1 to 5).
        page_size (int): Results per search page.
        timeout_seconds (float): Per request.
        bulk_seconds (float): A list load's or screening run's transaction, overall.
        statement_seconds (float): Each statement in that transaction.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_SCREENING_", env_ignore_empty=True, extra="ignore",
        hide_input_in_errors=True, populate_by_name=True,
    )  # fmt: skip

    companies_house_api_key: SecretStr | None = Field(
        default=None, validation_alias="COMPANIES_HOUSE_API_KEY"
    )
    companies_house_url: str = "https://api.company-information.service.gov.uk"
    window_requests: int = Field(default=550, ge=1)
    window_seconds: float = Field(default=300.0, gt=0)
    supplier_requests: int = Field(default=250, ge=1)
    pages: int = Field(default=5, ge=1, le=5)
    page_size: int = Field(default=100, ge=1, le=100)
    timeout_seconds: float = Field(default=10.0, gt=0, le=60)
    bulk_seconds: float = Field(default=120.0, gt=0)
    statement_seconds: float = Field(default=60.0, gt=0)

    @field_validator("companies_house_url")
    @classmethod
    def _https(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/"):
            raise ValueError("SPA_SCREENING_COMPANIES_HOUSE_URL must be an https origin")
        return value.rstrip("/")


AgentPrompt = Literal["dup-investigate/6", "dup-investigate-a5/6", "dup-investigate-rule/1"]
"""The fixed prompts a live run may use (``spa.agent.prompts.PROMPTS``)."""


class AgentSettings(BaseSettings):
    """The investigation agent's settings (``SPA_AGENT_*``), read by the consume job only.

    Attributes:
        prompt (AgentPrompt): The fixed prompt every live run uses; the direct route by
            default.
        retrieval (Method): How the rule lookup ranks eligible clauses: keyword unless the
            held-out benchmark showed hybrid strictly better.
        rrf_k (int): Hybrid's fusion constant, as tuned on the development questions.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_AGENT_", env_ignore_empty=True, extra="ignore", hide_input_in_errors=True
    )

    prompt: AgentPrompt = "dup-investigate/6"
    retrieval: Method = DEFAULT_METHOD
    rrf_k: int = Field(default=RRF_K, ge=1, le=1000)


class LedgerSettings(BaseSettings):
    """The durable spend ledger (``SPA_LEDGER_*``): keyless, unset unless configured.

    Attributes:
        table_endpoint (str | None): ``https://<account>.table.core.windows.net``.
        table_name (str): The ledger table.
        snapshot_container_url (str | None): The snapshot container's URL.
        owner_object_id (str | None): The only identity owner commands accept.
        auth (LedgerAuth): How this process signs in.
        azure_client_id (str | None): Managed identity or workflow client id.
        azure_tenant_id (str | None): The directory id, for ``entra-oidc``.
    """

    model_config = SettingsConfigDict(
        env_prefix="SPA_LEDGER_", extra="ignore", hide_input_in_errors=True
    )

    table_endpoint: str | None = None
    table_name: str = "spendledger"
    snapshot_container_url: str | None = None
    owner_object_id: str | None = None
    auth: LedgerAuth = "entra-mi"
    azure_client_id: str | None = None
    azure_tenant_id: str | None = None

    @field_validator(
        "table_endpoint",
        "snapshot_container_url",
        "owner_object_id",
        "azure_client_id",
        "azure_tenant_id",
        mode="before",
    )
    @classmethod
    def _empty_is_unset(cls, value: Any) -> Any:
        return None if value == "" else value

    @property
    def configured(self) -> bool:
        """Whether this process uses the ledger at all."""
        return self.table_endpoint is not None

    @model_validator(mode="after")
    def _complete(self) -> "LedgerSettings":
        if not self.configured:
            if self.snapshot_container_url is not None:
                raise ValueError(
                    "SPA_LEDGER_SNAPSHOT_CONTAINER_URL needs SPA_LEDGER_TABLE_ENDPOINT"
                )
            return self
        self.table_endpoint = _storage_url(
            self.table_endpoint, "SPA_LEDGER_TABLE_ENDPOINT", "table", path=False
        )
        self.snapshot_container_url = _storage_url(
            self.snapshot_container_url, "SPA_LEDGER_SNAPSHOT_CONTAINER_URL", "blob", path=True
        )
        if not _TABLE_NAME.fullmatch(self.table_name):
            raise ValueError("SPA_LEDGER_TABLE_NAME must be a table name")
        if self.owner_object_id is not None:
            _canonical_uuid(self.owner_object_id, "SPA_LEDGER_OWNER_OBJECT_ID")
        if self.auth != "entra-cli":
            _canonical_uuid(self.azure_client_id, "SPA_LEDGER_AZURE_CLIENT_ID")
        if self.auth == "entra-oidc":
            _canonical_uuid(self.azure_tenant_id, "SPA_LEDGER_AZURE_TENANT_ID")
        return self
