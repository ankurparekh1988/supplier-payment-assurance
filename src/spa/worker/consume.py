"""The queue worker's receive loop: one message at a time, until asked to stop.

The gate is asked before every receive, so while the window refuses nothing is
received, validated, deleted or leased. Messages are received one at a time: a long
handler then never keeps other received messages hidden behind it.
"""

import asyncio
import contextlib
import logging
from datetime import timedelta

from spa.app.queue import MessageQueue, QueueUnavailableError
from spa.app.tasks import Consumer

logger = logging.getLogger(__name__)

IDLE = timedelta(seconds=5)
"""Pause when the queue is empty or unavailable, or the window refuses."""


async def consume(
    consumer: Consumer,
    queue: MessageQueue,
    stop: asyncio.Event,
    visibility: timedelta,
    *,
    once: bool = False,
    drain: bool = False,
) -> int:
    """Receive and handle messages until ``stop`` is set (or after one pass).

    Args:
        consumer (Consumer): Handles one message, and says whether the gate admits work.
        queue (MessageQueue): The work queue.
        stop (asyncio.Event): Set to finish after the current message.
        visibility (timedelta): How long a received message stays hidden.
        once (bool): Make one pass and return; for tests and manual runs.
        drain (bool): Return once a pass receives nothing: the queue is empty, unavailable
            or refused. A hosted execution then frees its slot for the next trigger.

    Returns:
        int: Messages handled.
    """
    handled = 0
    while not stop.is_set():
        messages = []
        if await consumer.admitted():
            try:
                messages = await queue.receive(1, visibility)
            except QueueUnavailableError:
                logger.warning("outbox.queue_unavailable: receive")
        for message in messages:
            await consumer.handle(message)
            handled += 1
        if once or (drain and not messages):
            break
        if not messages:
            # Wakes at once when asked to stop.
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), IDLE.total_seconds())
    return handled
