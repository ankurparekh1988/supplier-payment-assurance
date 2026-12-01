"""Composition root for the background jobs.

Run one of::

    python -m spa.jobs consume [--once]     # queue worker, as spa_worker
    python -m spa.jobs dispatch [--startup] # sweep and poison publication, as spa_dispatcher
    python -m spa.jobs prune                # retention, as spa_worker

Each process holds only its own database identity and checks it at startup, so the
dispatcher can never run with worker credentials (or the other way round).
"""

import argparse
import asyncio
import contextlib
import signal
import sys
from collections.abc import Mapping
from types import MappingProxyType

from spa.adapters.storage_queue import open_queue
from spa.app.dispatch import Dispatcher
from spa.app.lifecycle import Gate, Job, RunMode, window_provider
from spa.app.retention import Pruner
from spa.app.tasks import Consumer, Handler, Timings
from spa.db.engine import require_identity, runtime_engine
from spa.db.outbox import PostgresDispatchStore, PostgresPruneStore, PostgresWorkerStore
from spa.main import log_to_stderr
from spa.settings import JobSettings
from spa.worker.consume import consume

HANDLERS: Mapping[str, Handler] = MappingProxyType({})
"""Handlers by event type. Each feature PR registers its own; until then any event
fails until DEAD rather than being run or reported done."""

_IDENTITY = {"consume": "spa_worker", "prune": "spa_worker", "dispatch": "spa_dispatcher"}


async def _run(command: str, once: bool, startup: bool) -> int:
    settings = JobSettings()
    mode = RunMode.STARTUP if startup else RunMode.NORMAL
    gate = Gate(window_provider(settings.window_state), mode)
    engine = runtime_engine(settings.database_url.get_secret_value(), settings.password())
    connection = settings.queue_connection.get_secret_value()
    key = settings.envelope_key_bytes()
    try:
        await require_identity(engine, _IDENTITY[command])
        if command == "prune":
            await Pruner(PostgresPruneStore(engine), gate).run()
            return 0
        if command == "dispatch":
            async with (
                open_queue(connection, settings.queue_work) as work,
                open_queue(connection, settings.queue_poison) as poison,
            ):
                dispatcher = Dispatcher(PostgresDispatchStore(engine), work, poison, key, gate)
                job = Job.MAINTENANCE_REPUBLISH if startup else Job.PUBLISH_SWEEP
                await dispatcher.run(job)
            return 0
        timings = Timings()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            # Not available on Windows event loops; Ctrl+C still ends the process there.
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(sig, stop.set)
        async with open_queue(connection, settings.queue_work) as work:
            consumer = Consumer(PostgresWorkerStore(engine), work, key, HANDLERS, gate, timings)
            await consume(consumer, work, stop, timings.visibility, once=once)
        return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run one job.

    Args:
        argv (list[str] | None): Arguments; defaults to the process arguments.

    Returns:
        int: The exit status.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.jobs")
    parser.add_argument("command", choices=sorted(_IDENTITY))
    parser.add_argument("--once", action="store_true", help="consume: one batch, then exit")
    parser.add_argument("--startup", action="store_true", help="dispatch: startup mode")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    log_to_stderr()
    return asyncio.run(_run(args.command, args.once, args.startup))


if __name__ == "__main__":
    raise SystemExit(main())
