"""The spend ledger on Azure Table Storage: one partition, entity-group transactions.

Each entity stores its document as one JSON string, which keeps integer amounts exact
and avoids per-property typing. Errors become the port's three exceptions and never
carry SDK text.
"""

import json
from collections.abc import AsyncIterator, Sequence
from types import TracebackType
from typing import Any, Final, Self

from azure.core import MatchConditions
from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError, ResourceNotFoundError
from azure.data.tables import TableTransactionError, UpdateMode
from azure.data.tables.aio import TableClient

from spa.app.ledger_store import (
    MAX_OPS,
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerUnavailableError,
    Op,
    Replace,
    Versioned,
)

PARTITION: Final = "ledger"
"""Every entity shares one partition, so every transaction is atomic."""
_PAGE: Final = 100


def _entity(key: str, doc: Any) -> dict[str, str]:
    return {"PartitionKey": PARTITION, "RowKey": key, "doc": json.dumps(doc)}


def _versioned(entity: Any) -> Versioned:
    return Versioned(entity["RowKey"], json.loads(entity["doc"]), entity.metadata["etag"])


class TableLedgerStore:
    """:class:`spa.app.ledger_store.LedgerStore` over one table."""

    def __init__(self, client: TableClient) -> None:
        """Keep the client.

        Args:
            client (TableClient): Bound to the ledger table.
        """
        self._client = client

    @classmethod
    def from_connection(cls, connection: str, table: str) -> Self:
        """Local Azurite only (callers guard the connection string)."""
        return cls(TableClient.from_connection_string(connection, table))

    @classmethod
    def from_endpoint(cls, endpoint: str, table: str, credential: AsyncTokenCredential) -> Self:
        """Azure, keyless (Entra)."""
        return cls(TableClient(endpoint, table, credential=credential))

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
        await self._client.close()

    async def get(self, keys: Sequence[str]) -> dict[str, Versioned]:
        """Read the keys that exist."""
        found: dict[str, Versioned] = {}
        for key in keys:
            try:
                found[key] = _versioned(await self._client.get_entity(PARTITION, key))
            except ResourceNotFoundError:
                continue
            except AzureError:
                raise LedgerUnavailableError from None
        return found

    async def scan(self, prefix: str) -> AsyncIterator[Versioned]:
        """Every entity under ``prefix``, in key order, paged."""
        # '~' sorts after every character a key uses, so this is a prefix range.
        query = "PartitionKey eq @p and RowKey ge @lo and RowKey lt @hi"
        params = {"p": PARTITION, "lo": prefix, "hi": prefix + "~"}
        try:
            async for entity in self._client.query_entities(
                query, parameters=params, results_per_page=_PAGE
            ):
                yield _versioned(entity)
        except AzureError:
            raise LedgerUnavailableError from None

    async def transact(self, ops: Sequence[Op]) -> None:
        """Submit one entity-group transaction."""
        if not 0 < len(ops) <= MAX_OPS:
            raise LedgerUnavailableError
        batch: list[Any] = []
        for op in ops:
            if isinstance(op, Insert):
                batch.append(("create", _entity(op.key, op.doc)))
                continue
            conditional = {"etag": op.etag, "match_condition": MatchConditions.IfNotModified}
            if isinstance(op, Replace):
                batch.append(
                    ("update", _entity(op.key, op.doc), {"mode": UpdateMode.REPLACE, **conditional})
                )
            else:  # Touch: a keys-only merge changes nothing but the ETag.
                keys = {"PartitionKey": PARTITION, "RowKey": op.key}
                batch.append(("update", keys, {"mode": UpdateMode.MERGE, **conditional}))
        try:
            await self._client.submit_transaction(batch)
        except TableTransactionError as error:
            code = getattr(error, "error_code", None)
            if code == "EntityAlreadyExists":
                raise LedgerExistsError from None
            if code in ("UpdateConditionNotSatisfied", "ResourceNotFound"):
                raise LedgerConflictError from None
            raise LedgerUnavailableError from None
        except AzureError:
            raise LedgerUnavailableError from None

    async def create_table(self) -> None:
        """Tests only: create the table on the emulator."""
        await self._client.create_table()

    async def delete_table(self) -> None:
        """Tests only: drop the table on the emulator."""
        await self._client.delete_table()
