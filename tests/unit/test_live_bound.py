"""The execution bound: one run per execution, started only before the cut-off."""

import asyncio
from types import SimpleNamespace
from typing import Any, cast

from spa.app.investigations import REQUESTED, RUN
from spa.live import AGENT_START_CUTOFF, ExecutionBound


def _task(event_type: str) -> Any:
    return cast(Any, SimpleNamespace(envelope=SimpleNamespace(event_type=event_type)))


def test_the_cutoff_counts_from_process_start_not_composition() -> None:
    now = [100.0]
    started = now[0] - AGENT_START_CUTOFF.total_seconds()  # the process began 90 s ago
    bound = ExecutionBound(asyncio.Event(), started=started, clock=lambda: now[0])
    assert not bound.admits(_task(RUN))  # composed just now, yet already past the cut-off
    assert bound.admits(_task(REQUESTED))


def test_entering_a_run_stops_the_execution() -> None:
    stop = asyncio.Event()
    bound = ExecutionBound(stop, clock=lambda: 0.0)
    assert bound.admits(_task(RUN))
    bound.enter()
    assert stop.is_set()
    assert not bound.admits(_task(RUN)) and not bound.admits(_task(REQUESTED))
