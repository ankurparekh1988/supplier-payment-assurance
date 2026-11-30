"""Readiness use case and the port that infrastructure implements for it."""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from typing import Protocol

logger = logging.getLogger(__name__)


class ReadinessProbe(Protocol):
    """A dependency check that confirms the service can reach what it needs."""

    async def check(self) -> None:
        """Complete when the dependency responds.

        Raises:
            Exception: Any failure means the dependency is not ready.
        """


ReadinessProbeProvider = Callable[[], AbstractAsyncContextManager[ReadinessProbe]]
"""Factory for a probe whose resources live for the application's lifetime."""


async def is_ready(probe: ReadinessProbe, timeout_seconds: float) -> bool:
    """Return whether the probe succeeds within the overall time budget.

    The budget covers the whole check, including connection setup. Cancellation is
    cooperative, so the call can take slightly longer than ``timeout_seconds`` while
    the probe unwinds, but a check that finishes after the deadline is never reported
    as ready.

    Args:
        probe (ReadinessProbe): The dependency check to run.
        timeout_seconds (float): Overall budget in seconds. Must be positive.

    Returns:
        bool: True if the probe completed in time, otherwise False.
    """
    budget = asyncio.timeout(timeout_seconds)
    try:
        async with budget:
            await probe.check()
    except TimeoutError as exc:
        # A TimeoutError can also come from the driver or the OS (e.g. ETIMEDOUT) well
        # inside the budget; only report a budget timeout when the budget expired.
        if budget.expired():
            logger.warning("readiness check timed out after %.1fs", timeout_seconds)
        else:
            logger.warning("readiness check failed: %s", type(exc).__name__)
        return False
    except Exception as exc:
        # Log the exception type only; messages can carry hosts or credentials.
        logger.warning("readiness check failed: %s", type(exc).__name__)
        return False
    if budget.expired():
        # The probe swallowed the cancellation and returned late: still not ready.
        logger.warning("readiness check finished after the %.1fs budget", timeout_seconds)
        return False
    return True
