"""Composition root for the background jobs.

Run one of::

    python -m spa.jobs consume [--once]     # queue worker, as spa_worker
    python -m spa.jobs dispatch [--startup] # sweep and poison publication, as spa_dispatcher
    python -m spa.jobs prune                # outbox and raw staging retention, as spa_worker
    python -m spa.jobs ingest leeds --tenant <uuid> --period YYYY-MM [--force-fetch]
                                            # one council month into staging, then a new
                                            # version is normalized, as spa_worker
    python -m spa.jobs normalize --tenant <uuid> --manifest <uuid>
                                            # retry normalizing one staged version

Each process holds only its own database identity and checks it at startup, so the
dispatcher can never run with worker credentials (or the other way round). ``prune``
and ``ingest`` need no queue settings or envelope key.

Exit status, for the scheduler: 0 when the job ran, including when there was nothing
to do or the window refused it (logged as ``outbox.closed`` or ``ingest.closed``); 1
when it failed: an error, a dispatcher sweep or poison step that failed, a queue
outage, an import run that didn't stage, match or confirm its file, or a prune that
failed a step, skipped a manifest or left staging past its deadline. ``ingest`` reports
staging and normalization separately and fails if the new version wasn't normalized, or
if the month's observed version is still waiting for normalization (the log line gives
the retry command); ``normalize`` fails unless the version is normalized. ``prune`` runs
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
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.adapters.storage_queue import open_queue
from spa.app.dispatch import Dispatcher
from spa.app.ingest import Ingestor, Outcome, RunResult, Source, TenantInactiveError
from spa.app.lifecycle import Gate, Job, RunMode, WindowClosedError, window_provider
from spa.app.normalize import Normalizer, NormalizeResult, SourceMapping, VersionState
from spa.app.normalize import Outcome as Normalized
from spa.app.retention import Pruner
from spa.app.staging import StagingPruner
from spa.app.tasks import Consumer, Handler, Timings
from spa.db.engine import require_identity, runtime_engine
from spa.db.ingest import PostgresIngestStore, PostgresStagingStore
from spa.db.normalize import PostgresNormalizeStore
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
    "normalize": "spa_worker",
    "dispatch": "spa_dispatcher",
}
SOURCES: Mapping[str, type[Source]] = MappingProxyType({"leeds": LeedsSource})
"""Council adapters by name. Kent waits for K1; Camden for its own work item."""
MAPPINGS: Mapping[str, SourceMapping] = MappingProxyType({"leeds-spending": LeedsMapping()})
"""Normalization mappings by source key."""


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


def _status(result: NormalizeResult) -> int:
    # The window refusing is not a failure (the same rule as every other job).
    return 0 if result.ok or result.outcome is Normalized.WINDOW_CLOSED else 1


async def after_ingest(normalizer: Normalizer, tenant_id: UUID, result: RunResult) -> int:
    """Normalize a newly staged version; report one the month still waits on.

    Staging and normalization are separate transactions and separate outcomes: a
    normalization failure never changes the successful import run.

    Args:
        normalizer (Normalizer): The normalization use case.
        tenant_id (UUID): The tenant.
        result (RunResult): How the import run ended.

    Returns:
        int: The exit status: 0 only if the observed version is normalized.
    """
    if not result.ok or result.manifest_id is None:
        return 1
    if result.outcome is Outcome.STAGED_NEW_VERSION:
        return _status(await normalizer.run(tenant_id, result.manifest_id))
    # Unchanged or matched: never restaged or renormalized here, only reported.
    recorded = await normalizer.recorded(tenant_id, result.manifest_id)
    if recorded.state is VersionState.STAGED:
        logger.warning(
            "normalize.pending manifest=%s retry: python -m spa.jobs normalize "
            "--tenant %s --manifest %s",
            result.manifest_id,
            tenant_id,
            result.manifest_id,
        )
        return 1
    if recorded.state is VersionState.EXPIRED_UNVERIFIED:
        logger.warning("normalize.unavailable manifest=%s", result.manifest_id)
        return 1
    return 0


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
        normalizer = Normalizer(PostgresNormalizeStore(engine), gate, MAPPINGS)
        if args.command == "normalize":
            status = _status(await normalizer.run(args.tenant, args.manifest))
            logger.info("normalize.resources peak_rss_kib=%s", _peak_memory_kib() or "-")
            return status
        ingestor = Ingestor(SOURCES[args.source](), PostgresIngestStore(engine), gate)
        try:
            result = await ingestor.run(args.tenant, args.period, args.force_fetch)
        except WindowClosedError as exc:
            logger.info("ingest.closed: %s", exc)
            return 0
        except TenantInactiveError:
            logger.error("ingest.refused reason=tenant_inactive")
            return 1
        status = await after_ingest(normalizer, args.tenant, result)
        logger.info("ingest.resources peak_rss_kib=%s", _peak_memory_kib() or "-")
        return status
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
    if args.command in ("prune", "ingest", "normalize"):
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
    parser.add_argument("--tenant", type=_tenant, help="ingest, normalize: the tenant id")
    parser.add_argument("--manifest", type=_tenant, help="normalize: the version's id")
    parser.add_argument("--period", type=_month, help="ingest: the month, YYYY-MM")
    parser.add_argument("--force-fetch", action="store_true", help="ingest: fetch unconditionally")
    args = parser.parse_args(argv)
    ingest = args.command == "ingest"
    if ingest and (args.source is None or args.tenant is None or args.period is None):
        parser.error("ingest needs a source, --tenant and --period")
    normalize = args.command == "normalize"
    if normalize and (args.tenant is None or args.manifest is None or args.source):
        parser.error("normalize needs --tenant and --manifest, and no source")
    if not normalize and args.manifest:
        parser.error("--manifest is for normalize only")
    if not ingest and (args.source or args.period or args.force_fetch):
        parser.error("a source, --period and --force-fetch are for ingest only")
    if not (ingest or normalize) and args.tenant:
        parser.error("--tenant is for ingest and normalize only")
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
