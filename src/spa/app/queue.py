"""The queue port: what the dispatcher and worker need from a message queue.

Implemented by ``spa.adapters.storage_queue`` (Azure Storage Queue; Azurite locally).
A message is only a wake-up; losing or duplicating one is recoverable because the
outbox row is the truth.
"""

from dataclasses import dataclass
from datetime import timedelta
from typing import Protocol

WORK_TTL = timedelta(days=7)
"""How long an unconsumed work message lives."""
POISON_TTL = timedelta(days=30)
"""How long a poison message lives."""


class QueueUnavailableError(Exception):
    """The queue call failed or timed out; whether it took effect is unknown."""


class ReceiptLostError(Exception):
    """The message's pop receipt is no longer valid: it was redelivered or deleted."""


@dataclass(frozen=True, slots=True)
class QueueMessage:
    """One received message.

    Attributes:
        id (str): Queue message id.
        receipt (str): The latest pop receipt; needed to update or delete it.
        body (str): The message text.
        dequeue_count (int): How many times it has been delivered.
    """

    id: str
    receipt: str
    body: str
    dequeue_count: int


class MessageQueue(Protocol):
    """One queue."""

    async def send(self, body: str, ttl: timedelta) -> None:
        """Send a message, visible at once.

        Raises:
            QueueUnavailableError: The outcome is unknown.
        """

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        """Receive up to ``limit`` messages, hidden for ``visibility``.

        Raises:
            QueueUnavailableError: Nothing could be received.
        """

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        """Hide a received message for ``visibility`` from now.

        Returns:
            QueueMessage: The same message with its new receipt.

        Raises:
            ReceiptLostError: The receipt is no longer valid.
            QueueUnavailableError: The outcome is unknown.
        """

    async def delete(self, message: QueueMessage) -> None:
        """Delete a received message.

        Raises:
            ReceiptLostError: The receipt is no longer valid.
            QueueUnavailableError: The outcome is unknown.
        """
