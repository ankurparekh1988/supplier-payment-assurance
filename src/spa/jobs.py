"""Composition root for the background jobs.

Run one of::

    python -m spa.jobs consume [--once]     # queue worker, as spa_worker
    python -m spa.jobs dispatch [--startup] # sweep and poison publication, as spa_dispatcher
    python -m spa.jobs prune                # outbox and raw staging retention, as spa_worker
    python -m spa.jobs ingest leeds --tenant <uuid> --period YYYY-MM [--force-fetch]
                                            # one council month into staging, as spa_worker

Each process holds only its own database identity and checks it at startup, so the
dispatcher can never run with worker credentials (or the other way round). ``prune``
and ``ingest`` need no queue settings or envelope key.

Exit status, for the scheduler: 0 when the job ran, including when there was nothing
to do or the window refused it (logged as ``outbox.closed`` or ``ingest.closed``); 1
when it failed: an error, a dispatcher sweep or poison step that failed, a queue
outage, an import run that didn't stage, match or confirm its file, or a prune that
failed a step, skipped a manifest or left staging past its deadline. ``prune`` runs
its outbox and staging steps independently: one failing never stops the other.
Individual queue rows that fail and are retried later don't fail the run.
"""

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from datetime import date
from types import MappingProxyType
from uuid import UUID

from spa.adapters.councils.leeds import LeedsSource
from spa.adapters.storage_queue import open_queue
from spa.app.dispatch import Dispatcher
from spa.app.ingest import Ingestor, Source, TenantInactiveError
from spa.app.lifecycle import Gate, Job, RunMode, WindowClosedError, window_provider
from spa.app.retention import Pruner
from spa.app.staging import StagingPruner
from spa.app.tasks import Consumer, Handler, Timings
from spa.db.engine import require_identity, runtime_engine
from spa.db.ingest import PostgresIngestStore, PostgresStagingStore
from spa.db.outbox import PostgresDispatchStore, PostgresPruneStore, PostgresWorkerStore
from spa.main import log_to_stderr
from spa.settings import DatabaseJobSettings, JobSettings
from spa.worker.consume import consume

# Named, not __name__: run as ``python -m spa.jobs`` the module is ``__main__``, outside
# the ``spa`` handler, and its lines (including job failures) would be dropped.
logger = logging.getLogger("spa.jobs")

HANDLERS: Mapping[str, Handler] = MappingProxyType({})
"""Handlers by event type. Each feature PR registers its own; until then any event
fails until DEAD rather than being run or reported done."""

_IDENTITY = {
    "consume": "spa_worker",
    "prune": "spa_worker",
    "ingest": "spa_worker",
    "dispatch": "spa_dispatcher",
}
SOURCES: Mapping[str, type[Source]] = MappingProxyType({"leeds": LeedsSource})
"""Council adapters by name. Kent waits for K1; Camden for its own work item."""


def _peak_memory_kib() -> int | None:
    # Measured where the job runs in the container; Windows has no resource module.
    if sys.platform == "win32":
        return None
    import resource

    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)  # KiB on Linux


async def prune(steps: Sequence[tuple[str, Callable[[], Awaitable[bool]]]]) -> int:
    """Run every retention step, whatever happens to the others.

    Args:
        steps (Sequence[tuple[str, Callable[[], Awaitable[bool]]]]): Named steps; each
            returns whether it fully succeeded.

    Returns:
        int: 0 if every step succeeded or the window refused it, else 1.
    """
    status = 0
    for name, step in steps:
        try:
            if not await step():
                status = 1
        except WindowClosedError as exc:
            logger.info("outbox.closed: step=%s %s", name, exc)
        except Exception as exc:
            # Only the class name: messages can carry connection details.
            logger.error("prune.step_failed step=%s error=%s", name, type(exc).__name__)
            status = 1
    return status


async def _database_job(args: argparse.Namespace) -> int:
    settings = DatabaseJobSettings()
    gate = Gate(window_provider(settings.window_state), RunMode.NORMAL)
    engine = runtime_engine(settings.database_url.get_secret_value(), settings.password())
    try:
        await require_identity(engine, _IDENTITY[args.command])
        if args.command == "prune":

            async def outbox() -> bool:
                await Pruner(PostgresPruneStore(engine), gate).run()
                return True

            async def staging() -> bool:
                return (await StagingPruner(PostgresStagingStore(engine), gate).run()).ok

            return await prune([("outbox", outbox), ("staging", staging)])
        ingestor = Ingestor(SOURCES[args.source](), PostgresIngestStore(engine), gate)
        try:
            result = await ingestor.run(args.tenant, args.period, args.force_fetch)
        except WindowClosedError as exc:
            logger.info("ingest.closed: %s", exc)
            return 0
        except TenantInactiveError:
            logger.error("ingest.refused reason=tenant_inactive")
            return 1
        logger.info("ingest.resources peak_rss_kib=%s", _peak_memory_kib() or "-")
        return 0 if result.ok else 1
    finally:
        await engine.dispose()


async def _queue_job(args: argparse.Namespace) -> int:
    command, startup = args.command, args.startup
    settings = JobSettings()
    mode = RunMode.STARTUP if startup else RunMode.NORMAL
    gate = Gate(window_provider(settings.window_state), mode)
    engine = runtime_engine(settings.database_url.get_secret_value(), settings.password())
    connection = settings.queue_connection.get_secret_value()
    key = settings.envelope_key_bytes()
    try:
        await require_identity(engine, _IDENTITY[command])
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
            await consume(consumer, work, stop, timings.visibility, once=args.once)
        return 0
    finally:
        await engine.dispose()


async def _run(args: argparse.Namespace) -> int:
    if args.command in ("prune", "ingest"):
        return await _database_job(args)
    return await _queue_job(args)


def _month(value: str) -> date:
    if len(value) != 7:
        raise argparse.ArgumentTypeError("expected YYYY-MM")
    try:
        return date.fromisoformat(f"{value}-01")
    except ValueError:
        raise argparse.ArgumentTypeError("expected YYYY-MM") from None


def _tenant(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("expected a lower-case hyphenated UUID")
    return parsed


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse a job command line.

    Args:
        argv (list[str]): The arguments, without the program name.

    Returns:
        argparse.Namespace: The command and its options.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.jobs")
    parser.add_argument("command", choices=sorted(_IDENTITY))
    parser.add_argument("source", nargs="?", choices=sorted(SOURCES), help="ingest: the council")
    parser.add_argument("--once", action="store_true", help="consume: one batch, then exit")
    parser.add_argument("--startup", action="store_true", help="dispatch: startup mode")
    parser.add_argument("--tenant", type=_tenant, help="ingest: the tenant id")
    parser.add_argument("--period", type=_month, help="ingest: the month, YYYY-MM")
    parser.add_argument("--force-fetch", action="store_true", help="ingest: fetch unconditionally")
    args = parser.parse_args(argv)
    ingest = args.command == "ingest"
    if ingest and (args.source is None or args.tenant is None or args.period is None):
        parser.error("ingest needs a source, --tenant and --period")
    if not ingest and (args.source or args.tenant or args.period or args.force_fetch):
        parser.error("a source, --tenant, --period and --force-fetch are for ingest only")
    return args


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run one job.

    Args:
        argv (list[str] | None): Arguments; defaults to the process arguments.

    Returns:
        int: The exit status.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    log_to_stderr()
    try:
        return asyncio.run(_run(args))
    except Exception as exc:
        # Only the class name: messages can carry connection details.
        logger.error("outbox.job_failed command=%s error=%s", args.command, type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
