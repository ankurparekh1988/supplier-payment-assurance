"""Ledger snapshots and the health result in a blob container (contract 11, R161-02).

Snapshots are append-only (``snapshots/<id>.json``, created only if absent), the
health result is one blob (``health.json``) and a failure that couldn't be published
leaves a hold (``hold.json``) beside it. Only the snapshot identity can write here;
ledger writers have read access only.
"""

import json
from dataclasses import asdict
from types import TracebackType
from typing import Any, Final, Self
from uuid import uuid4

from azure.core import MatchConditions
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import (
    AzureError,
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.storage.blob.aio import ContainerClient

from spa.app.ledger_store import (
    Health,
    HealthConflictError,
    LedgerUnavailableError,
    Snapshot,
    SnapshotExistsError,
)

_PREFIX: Final = "snapshots/"
_HEALTH: Final = "health.json"
_HOLD: Final = "hold.json"


class BlobSnapshotStore:
    """:class:`spa.app.ledger_store.SnapshotStore` over one container."""

    def __init__(self, container: ContainerClient) -> None:
        """Keep the client.

        Args:
            container (ContainerClient): The snapshot container.
        """
        self._container = container

    @classmethod
    def from_connection(cls, connection: str, container: str) -> Self:
        """Local Azurite only (callers guard the connection string)."""
        return cls(ContainerClient.from_connection_string(connection, container))

    @classmethod
    def from_url(cls, container_url: str, credential: AsyncTokenCredential) -> Self:
        """Azure, keyless (Entra)."""
        return cls(ContainerClient.from_container_url(container_url, credential=credential))

    async def __aenter__(self) -> Self:
        """Use as an async context manager."""
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the client."""
        await self._container.close()

    async def ids(self) -> list[str]:
        """Every snapshot id, in order (ids are zero-padded chain positions)."""
        try:
            names = [b.name async for b in self._container.list_blobs(name_starts_with=_PREFIX)]
        except AzureError:
            raise LedgerUnavailableError from None
        return sorted(n.removeprefix(_PREFIX).removesuffix(".json") for n in names)

    async def latest_id(self) -> str | None:
        """The greatest snapshot id."""
        ids = await self.ids()
        return ids[-1] if ids else None

    async def get(self, snapshot_id: str) -> Snapshot | None:
        """One snapshot by id, or None if it isn't there."""
        data = await self._read(f"{_PREFIX}{snapshot_id}.json")
        return Snapshot(**data) if data is not None else None

    async def latest(self) -> Snapshot | None:
        """The most recent snapshot."""
        snapshot_id = await self.latest_id()
        if snapshot_id is None:
            return None
        snapshot = await self.get(snapshot_id)
        if snapshot is None:
            raise LedgerUnavailableError
        return snapshot

    async def health(self) -> Health | None:
        """The published health result."""
        return (await self.health_version())[0]

    async def health_version(self) -> tuple[Health | None, str | None]:
        """The health result and its ETag."""
        try:
            downloader = await self._container.download_blob(_HEALTH)
            data = json.loads(await downloader.readall())
        except ResourceNotFoundError:
            return None, None
        except (AzureError, ValueError):
            raise LedgerUnavailableError from None
        if not isinstance(data, dict):
            raise LedgerUnavailableError
        return Health(**data), downloader.properties.etag

    async def publish_if(self, health: Health, version: str | None) -> None:
        """Replace health only if its ETag is still ``version``; None creates only."""
        body = json.dumps(asdict(health))
        try:
            if version is None:
                await self._container.upload_blob(_HEALTH, body, overwrite=False)
            else:
                await self._container.upload_blob(
                    _HEALTH,
                    body,
                    overwrite=True,
                    etag=version,
                    match_condition=MatchConditions.IfNotModified,
                )
        except (ResourceExistsError, ResourceModifiedError):
            raise HealthConflictError("health changed since it was read") from None
        except HttpResponseError as error:
            if error.status_code in (409, 412):
                raise HealthConflictError("health changed since it was read") from None
            raise LedgerUnavailableError from None
        except AzureError:
            raise LedgerUnavailableError from None

    async def held(self) -> str | None:
        """The latest failure hold's token."""
        data = await self._read(_HOLD)
        if data is None:
            return None
        token = data.get("token")
        if not isinstance(token, str):
            raise LedgerUnavailableError
        return token

    async def hold(self) -> None:
        """Record a failure that couldn't be published (health is left untouched)."""
        try:
            await self._container.upload_blob(
                _HOLD, json.dumps({"token": uuid4().hex}), overwrite=True
            )
        except AzureError:
            raise LedgerUnavailableError from None

    async def append(self, snapshot: Snapshot) -> None:
        """Create the snapshot blob; never overwrite one."""
        body = json.dumps(asdict(snapshot))
        try:
            await self._container.upload_blob(f"{_PREFIX}{snapshot.id}.json", body)
        except ResourceExistsError:
            raise SnapshotExistsError("snapshot already exists") from None
        except AzureError:
            raise LedgerUnavailableError from None

    async def publish(self, health: Health) -> None:
        """Tests only: replace the health result unconditionally."""
        try:
            await self._container.upload_blob(_HEALTH, json.dumps(asdict(health)), overwrite=True)
        except AzureError:
            raise LedgerUnavailableError from None

    async def create_container(self) -> None:
        """Tests only: create the container on the emulator."""
        await self._container.create_container()

    async def delete_container(self) -> None:
        """Tests only: drop the container on the emulator."""
        await self._container.delete_container()

    async def _read(self, name: str) -> dict[str, Any] | None:
        try:
            downloader = await self._container.download_blob(name)
            data = json.loads(await downloader.readall())
        except ResourceNotFoundError:
            return None
        except (AzureError, ValueError):
            raise LedgerUnavailableError from None
        if not isinstance(data, dict):
            raise LedgerUnavailableError
        return data
