"""The Storage Queue adapter against the Azurite emulator: the behaviours the worker uses.

Emulated, not Azure: identity-based access, real throttling and service limits are
checked when queues are deployed (acceptance A2).
"""

import asyncio
from datetime import timedelta

import pytest

from spa.adapters.storage_queue import open_queue
from spa.app.queue import QueueUnavailableError, ReceiptLostError
from tests.integration.queue_support import queue_problem, require_queue, scratch_queue

require_queue()
pytestmark = pytest.mark.integration

TTL = timedelta(minutes=5)


async def test_send_receive_delete_round_trip_without_extra_encoding() -> None:
    async with scratch_queue("rt") as queue:
        await queue.send("eyJ2IjoxfQ==", TTL)
        [message] = await queue.receive(32, timedelta(seconds=30))
        assert message.body == "eyJ2IjoxfQ=="  # exactly as sent: one encoding layer
        assert message.dequeue_count == 1
        await queue.delete(message)
        assert await queue.receive(32, timedelta(seconds=1)) == []


async def test_a_received_message_stays_hidden_until_its_visibility_ends() -> None:
    async with scratch_queue("vis") as queue:
        await queue.send("a", TTL)
        [message] = await queue.receive(1, timedelta(seconds=1))
        assert await queue.receive(1, timedelta(seconds=1)) == []
        await asyncio.sleep(1.5)
        [again] = await queue.receive(1, timedelta(seconds=30))
        assert again.id == message.id and again.dequeue_count == 2


async def test_hide_replaces_the_receipt_and_the_old_one_is_lost() -> None:
    async with scratch_queue("receipt") as queue:
        await queue.send("a", TTL)
        [message] = await queue.receive(1, timedelta(seconds=30))
        updated = await queue.hide(message, timedelta(seconds=60))
        assert updated.receipt != message.receipt and updated.body == "a"
        with pytest.raises(ReceiptLostError):
            await queue.delete(message)
        with pytest.raises(ReceiptLostError):
            await queue.hide(message, timedelta(seconds=10))
        await queue.delete(updated)
        with pytest.raises(ReceiptLostError):
            await queue.delete(updated)  # already gone


async def test_a_deferred_message_returns_after_the_new_visibility() -> None:
    async with scratch_queue("defer") as queue:
        await queue.send("a", TTL)
        [message] = await queue.receive(1, timedelta(seconds=30))
        await queue.hide(message, timedelta(seconds=1))
        await asyncio.sleep(1.5)
        assert [m.id for m in await queue.receive(1, timedelta(seconds=30))] == [message.id]


async def test_an_unreachable_queue_fails_fast_as_unavailable() -> None:
    connection = (
        "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;AccountKey=AAAA;"
        "QueueEndpoint=http://127.0.0.1:9/devstoreaccount1;"
    )
    async with open_queue(connection, "nowhere") as queue:
        started = asyncio.get_running_loop().time()
        with pytest.raises(QueueUnavailableError):
            await queue.send("a", TTL)
        assert asyncio.get_running_loop().time() - started < 10


async def test_a_missing_queue_is_unavailable_not_a_lost_receipt() -> None:
    async with scratch_queue("gone") as queue:
        await queue.send("a", TTL)
        [message] = await queue.receive(1, timedelta(seconds=30))
        await queue.drop()
        # QueueNotFound on every path, including the two that carry a receipt.
        with pytest.raises(QueueUnavailableError):
            await queue.send("a", TTL)
        with pytest.raises(QueueUnavailableError):
            await queue.hide(message, timedelta(seconds=10))
        with pytest.raises(QueueUnavailableError):
            await queue.delete(message)
        await queue.create()  # so the fixture's cleanup has something to delete


def test_only_the_local_emulator_is_accepted() -> None:
    assert queue_problem("UseDevelopmentStorage=true") is None
    assert queue_problem("DefaultEndpointsProtocol=https;AccountName=real;AccountKey=x") is not None
    assert (
        queue_problem("UseDevelopmentStorage=true;DevelopmentStorageProxyUri=http://x") is not None
    )
