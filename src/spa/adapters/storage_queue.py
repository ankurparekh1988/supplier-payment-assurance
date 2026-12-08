"""Azure Storage Queue adapter (async SDK); Azurite locally.

Messages are sent as given: the envelope module does the only encoding, so the SDK
runs with no encode or decode policy. The service API version is pinned, so a client
upgrade can't silently change the wire behaviour (Azurite also accepts only versions
it knows). SDK retries are capped and every call has an application deadline, so a
queue outage costs a bounded time and never multiplies attempts unseen.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from types import TracebackType
from typing import Any, Final, Self

from azure.core.credentials_async import AsyncTokenCredential
from azure.core.exceptions import AzureError, HttpResponseError
from azure.identity.aio import ManagedIdentityCredential
from azure.storage.queue.aio import QueueClient

from spa.app.queue import QueueMessage, QueueUnavailableError, ReceiptLostError

API_VERSION: Final = "2025-11-05"
CALL_BUDGET: Final = timedelta(seconds=5)
# Only these mean the receipt is stale or the message gone; QueueNotFound and every
# other error leave the outcome unknown.
_RECEIPT_ERRORS: Final = frozenset({"PopReceiptMismatch", "MessageNotFound"})


class StorageQueue:
    """One Azure Storage queue behind the :class:`spa.app.queue.MessageQueue` port."""

    def __init__(self, client: QueueClient) -> None:
        """Wrap a client built by :func:`open_queue`.

        Args:
            client (QueueClient): The SDK client.
        """
        self._client = client

    async def __aenter__(self) -> Self:
        """Use as an async context manager; the client closes on exit.

        Returns:
            Self: This queue.
        """
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the client and its transport."""
        await self._client.close()

    @property
    def url(self) -> str:
        """The queue's URL (no credential in it).

        Returns:
            str: The URL.
        """
        return str(self._client.url)

    async def close(self) -> None:
        """Close the client and its transport."""
        await self._client.close()

    async def create(self) -> None:
        """Create the queue if it doesn't exist (local and test setup only).

        Raises:
            QueueUnavailableError: If the call fails.
        """
        async with _guard():
            try:
                await self._client.create_queue()
            except HttpResponseError as exc:
                if getattr(exc, "error_code", None) != "QueueAlreadyExists":
                    raise

    async def drop(self) -> None:
        """Delete this queue (test cleanup only).

        Raises:
            QueueUnavailableError: If the call fails.
        """
        async with _guard():
            await self._client.delete_queue()

    async def send(self, body: str, ttl: timedelta) -> None:
        """Send a message.

        Args:
            body (str): Message text.
            ttl (timedelta): Time to live, set on every send.

        Raises:
            QueueUnavailableError: The outcome is unknown.
        """
        async with _guard():
            await self._client.send_message(body, time_to_live=int(ttl.total_seconds()))

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        """Receive up to ``limit`` messages.

        Args:
            limit (int): 1 to 32.
            visibility (timedelta): How long they stay hidden.

        Returns:
            list[QueueMessage]: The messages.

        Raises:
            QueueUnavailableError: Nothing could be received.
        """
        async with _guard():
            pager = self._client.receive_messages(
                max_messages=limit, visibility_timeout=int(visibility.total_seconds())
            )
            return [
                QueueMessage(m.id, m.pop_receipt or "", m.content or "", m.dequeue_count or 0)
                async for m in pager
            ]

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        """Hide a message for ``visibility`` from now; returns its new receipt.

        Args:
            message (QueueMessage): As last received or updated.
            visibility (timedelta): New visibility timeout.

        Returns:
            QueueMessage: The message with its new receipt.

        Raises:
            ReceiptLostError: The receipt is stale or the message is gone.
            QueueUnavailableError: The outcome is unknown.
        """
        async with _guard(receipt=True):
            updated = await self._client.update_message(
                message.id,
                pop_receipt=message.receipt,
                visibility_timeout=int(visibility.total_seconds()),
            )
        return QueueMessage(
            message.id, updated.pop_receipt or "", message.body, message.dequeue_count
        )

    async def delete(self, message: QueueMessage) -> None:
        """Delete a message.

        Args:
            message (QueueMessage): With its latest receipt.

        Raises:
            ReceiptLostError: The receipt is stale or the message is gone.
            QueueUnavailableError: The outcome is unknown.
        """
        async with _guard(receipt=True):
            await self._client.delete_message(message.id, message.receipt)


class _guard:  # noqa: N801 - used as a lower-case context manager
    """Bound a call and map SDK errors onto the port's two exceptions."""

    def __init__(self, receipt: bool = False) -> None:
        # Only calls that carry a pop receipt can lose one; elsewhere "not found"
        # means the queue itself is missing.
        self._receipt = receipt
        self._timeout = asyncio.timeout(CALL_BUDGET.total_seconds())

    async def __aenter__(self) -> None:
        await self._timeout.__aenter__()

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        # Never suppresses: an exception either passes through or is translated.
        try:
            await self._timeout.__aexit__(exc_type, exc, tb)
        except TimeoutError:
            raise QueueUnavailableError("queue call timed out") from None
        if exc is None:
            if self._timeout.expired():
                # The call swallowed the cancellation and returned after its deadline:
                # a late result is treated as unknown, never as success.
                raise QueueUnavailableError("queue call finished after its deadline")
            return
        if (
            self._receipt
            and isinstance(exc, HttpResponseError)
            and getattr(exc, "error_code", None) in _RECEIPT_ERRORS
        ):
            raise ReceiptLostError("pop receipt no longer valid") from None
        if isinstance(exc, AzureError):
            # The SDK's message may include the URL; only the class name is kept.
            raise QueueUnavailableError(type(exc).__name__) from None


_CLIENT_OPTIONS: Final[dict[str, Any]] = {
    "api_version": API_VERSION,
    "message_encode_policy": None,
    "message_decode_policy": None,
    "retry_total": 2,
    "connection_timeout": 3,
    "read_timeout": 5,
}


def open_queue_url(account_url: str, name: str, credential: AsyncTokenCredential) -> StorageQueue:
    """Build a queue client on the account URL with an Entra credential (Azure).

    Args:
        account_url (str): ``https://<account>.queue.core.windows.net``.
        name (str): Queue name.
        credential (AsyncTokenCredential): The process's managed identity.

    Returns:
        StorageQueue: Close it with ``async with`` or :meth:`StorageQueue.close`.
    """
    return StorageQueue(QueueClient(account_url, name, credential=credential, **_CLIENT_OPTIONS))


@asynccontextmanager
async def queue_opener(
    connection: str | None, account_url: str | None, client_id: str | None
) -> AsyncIterator[Callable[[str], StorageQueue]]:
    """Provide a way to open named queues, for the process's lifetime.

    Exactly one of ``connection`` (local Azurite) and ``account_url`` (Azure, with the
    managed identity ``client_id`` names) is set; settings validation guarantees it.

    Args:
        connection (str | None): A storage connection string.
        account_url (str | None): The queue account URL.
        client_id (str | None): The managed identity's client id.

    Yields:
        Callable[[str], StorageQueue]: Opens a queue by name.
    """
    if connection is not None:
        yield lambda name: open_queue(connection, name)
        return
    # One credential for every queue client of the process, closed with it.
    credential = ManagedIdentityCredential(client_id=client_id)
    try:
        yield lambda name: open_queue_url(account_url or "", name, credential)
    finally:
        await credential.close()


def open_queue(connection_string: str, name: str) -> StorageQueue:
    """Build a queue client with pinned API version, no encoding and bounded retries.

    Args:
        connection_string (str): A storage connection string. Never logged.
        name (str): Queue name.

    Returns:
        StorageQueue: Close it with ``async with`` or ``__aexit__``.
    """
    client = QueueClient.from_connection_string(connection_string, name, **_CLIENT_OPTIONS)
    return StorageQueue(client)
