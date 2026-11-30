import asyncio
import logging

import pytest

from spa.app.readiness import is_ready


class _Probe:
    def __init__(self, exc: BaseException | None = None, hang: bool = False) -> None:
        self.exc = exc
        self.hang = hang

    async def check(self) -> None:
        if self.hang:
            await asyncio.Event().wait()
        if self.exc is not None:
            raise self.exc


async def test_budget_expiry_is_logged_as_a_timeout(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert await is_ready(_Probe(hang=True), timeout_seconds=0.05) is False
    assert "timed out after" in caplog.text


async def test_driver_timeout_inside_budget_is_not_reported_as_budget_expiry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A TimeoutError raised by the driver or OS, well inside the budget.
    with caplog.at_level(logging.WARNING):
        assert await is_ready(_Probe(exc=TimeoutError()), timeout_seconds=5) is False
    assert "timed out after" not in caplog.text
    assert "failed: TimeoutError" in caplog.text


async def test_failure_logs_type_not_message(caplog: pytest.LogCaptureFixture) -> None:
    error = ConnectionError("postgresql://user:secret@db/spa")
    with caplog.at_level(logging.WARNING):
        assert await is_ready(_Probe(exc=error), timeout_seconds=1) is False
    assert "ConnectionError" in caplog.text
    assert "secret" not in caplog.text


async def test_success_within_budget() -> None:
    assert await is_ready(_Probe(), timeout_seconds=1) is True


class _SwallowsCancellation:
    """A badly behaved probe: it ignores cancellation and finishes after the budget."""

    async def check(self) -> None:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            await asyncio.sleep(0.05)  # keeps going past the deadline, then returns


async def test_late_return_after_swallowed_cancellation_is_not_ready(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING):
        assert await is_ready(_SwallowsCancellation(), timeout_seconds=0.05) is False
    assert "after the 0.1s budget" in caplog.text
