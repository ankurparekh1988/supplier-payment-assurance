"""Composition root for the background jobs.

Run one of::

    python -m spa.jobs consume [--once]     # queue worker, as spa_worker
    python -m spa.jobs dispatch [--startup] # sweep and poison publication, as spa_dispatcher
    python -m spa.jobs prune                # retention, as spa_worker

Each process holds only its own database identity and checks it at startup, so the
dispatcher can never run with worker credentials (or the other way round).

Exit status, for the scheduler: 0 when the job ran, including when there was nothing
to do or the window refused it (logged as ``outbox.closed``); 1 when it failed: an
error, a dispatcher sweep or poison step that failed, or a queue outage. Individual
rows that fail and are retried later don't fail the run.
"""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Mapping
from types import MappingProxyType

from spa.adapters.storage_queue import open_queue
from spa.app.dispatch import Dispatcher
from spa.app.lifecycle import Gate, Job, RunMode, WindowClosedError, window_provider
from spa.app.retention import Pruner
from spa.app.tasks import Consumer, Handler, Timings
from spa.db.engine import require_identity, runtime_engine
from spa.db.outbox import PostgresDispatchStore, PostgresPruneStore, PostgresWorkerStore
from spa.main import log_to_stderr
from spa.settings import JobSettings
from spa.worker.consume import consume

logger = logging.getLogger(__name__)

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
            try:
                await Pruner(PostgresPruneStore(engine), gate).run()
            except WindowClosedError as exc:
                logger.info("outbox.closed: %s", exc)
            return 0
        if command == "dispatch":
            async with (
                open_queue(connection, settings.queue_work) as work,
                open_queue(connection, settings.queue_poison) as poison,
            ):
                dispatcher = Dispatcher(PostgresDispatchStore(engine), work, poison, key, gate)
                job = Job.MAINTENANCE_REPUBLISH if startup else Job.PUBLISH_SWEEP
                report = await dispatcher.run(job)
            return 0 if report.ok else 1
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
    try:
        return asyncio.run(_run(args.command, args.once, args.startup))
    except Exception as exc:
        # Only the class name: messages can carry connection details.
        logger.error("outbox.job_failed command=%s error=%s", args.command, type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
