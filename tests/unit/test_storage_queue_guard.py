"""The queue adapter's deadline: a call that ignores cancellation is still unknown."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from spa.adapters import storage_queue
from spa.adapters.storage_queue import StorageQueue
from spa.app.queue import QueueMessage, QueueUnavailableError


class _StubbornClient:
    """Finishes late and swallows the cancellation the deadline sends."""

    def __init__(self) -> None:
        self.sent = 0

    async def _late(self) -> None:
        try:
            await asyncio.sleep(0.2)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # keeps going, then returns normally

    async def send_message(self, body: str, **_: Any) -> None:
        await self._late()
        self.sent += 1

    async def delete_message(self, *_: Any) -> None:
        await self._late()


async def test_a_late_result_after_the_deadline_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(storage_queue, "CALL_BUDGET", timedelta(milliseconds=20))
    client = _StubbornClient()
    queue = StorageQueue(client)  # type: ignore[arg-type]
    with pytest.raises(QueueUnavailableError):
        await queue.send("a", timedelta(minutes=1))
    assert client.sent == 1  # it did return: the adapter still reports the outcome unknown
    with pytest.raises(QueueUnavailableError):
        await queue.delete(QueueMessage("m", "r", "b", 1))
