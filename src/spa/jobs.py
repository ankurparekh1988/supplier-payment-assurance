"""Composition root for the background jobs.

Run one of::

    python -m spa.jobs consume [--once | --drain]  # queue worker, as spa_worker
    python -m spa.jobs dispatch [--startup] # sweep and poison publication, as spa_dispatcher
    python -m spa.jobs prune                # outbox and raw staging retention, as spa_worker
    python -m spa.jobs ingest leeds|synthetic --tenant <uuid> --period YYYY-MM [--force-fetch]
                              [--records N --pairs N --boundary N]  # synthetic only
                                            # one council month into staging, then a new
                                            # version is normalized, as spa_worker
    python -m spa.jobs normalize --tenant <uuid> --manifest <uuid>
                                            # retry normalizing one staged version
    python -m spa.jobs resolve --tenant <uuid> [--manifest <uuid> | --limit N]
                                            # resolve suppliers for one verified version,
                                            # or the tenant's oldest unresolved (<= 100)
    python -m spa.jobs detect --tenant <uuid> [--manifest <uuid> | --from-period YYYY-MM]
                              [--limit N]   # duplicate candidates for one current version,
                                            # or the oldest without a current run (<= 100)
    python -m spa.jobs cases --tenant <uuid>
                                            # build the tenant's duplicate review cases
    python -m spa.jobs anomalies --tenant <uuid> [--manifest <uuid> | --limit N]
                                            # payment anomalies for one current version,
                                            # or the oldest without a current run (<= 100)
    python -m spa.jobs campaign             # the hosted run: synthetic months for two test
                                            # tenants, re-detection, cases (spa_worker)

``ingest`` and ``normalize`` resolve suppliers once the version is verified, unless
``--no-resolve`` is given (used before the name rule is frozen). Resolution is its own
transactions and its own outcome: it never changes a successful normalization. Once a
version is resolved, the duplicate runs whose read scope holds it are re-detected (bounded
fan-out), unless ``--no-detect`` is given; detection never changes a resolution.
``detect`` runs each target at most once, moves past deterministic refusals, stops at any
other failure and logs the ``--from-period`` that resumes after the last one attempted.
Once detection has run, the tenant's review cases are rebuilt once (``cases``), unless
``--no-cases`` is given; the build never changes detection. Another build in progress is
not a failure; any other build that doesn't seal is. After a successful build the
tenant's payment anomalies are evaluated (``anomalies``), unless ``--no-anomalies`` is
given; ``anomalies`` exits 2 when a run was refused (the log line gives the retry).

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
the retry command); ``normalize`` fails unless the version is normalized; both also fail
when supplier resolution doesn't publish (the log line gives ``resolve``'s retry), and
``resolve`` fails unless every version it was given is published. ``prune`` runs
its outbox and staging steps independently: one failing never stops the other.
Individual queue rows that fail and are retried later don't fail the run.

Exit status 3 (``MAINTENANCE_REQUIRED``): a write refused before starting because a
relation it probes has statistics recording no live rows on nonzero pages (see
``spa.db.statistics``). Nothing in the refused
transaction was written, and no later version or chained step starts. The table owner
runs ``python -m spa.db.maintain --stage STAGE --target HOST:PORT/DATABASE`` for the stage
the log names, then the job is rerun;
nothing retries automatically.
"""

import argparse
import asyncio
import contextlib
import functools
import itertools
import logging
import os
import re
import signal
import sys
import traceback
from collections import Counter
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import date, datetime, timedelta
from time import monotonic
from types import MappingProxyType
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncEngine

from spa.adapters.councils.leeds import LeedsSource
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.adapters.councils.synthetic import INSTRUCTION_LABEL, LEEDS_SIZE, SyntheticSource
from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.adapters.storage_queue import queue_opener
from spa.agent.prompts import PROMPTS
from spa.agent_check import agent_check
from spa.app.anomalies import SUCCEEDED as ANOMALIES_SUCCEEDED
from spa.app.anomalies import AnomalyResult, AnomalyRunner
from spa.app.anomalies import Outcome as Anomaly
from spa.app.case_file import CaseFileSteps
from spa.app.cases import BuildOutcome, BuildResult, CaseBuilder
from spa.app.dispatch import Dispatcher, FastPath
from spa.app.duplicates import (
    BACKLOG_DEFAULT,
    DETERMINISTIC,
    Detector,
    DetectResult,
    affected,
    backlog,
)
from spa.app.duplicates import Outcome as Detection
from spa.app.ingest import Ingestor, Outcome, RunResult, Source, TenantInactiveError
from spa.app.investigations import AgentRunner, OpenRuns
from spa.app.ledger_store import LedgerStore, LedgerUnavailableError, SnapshotStore
from spa.app.lifecycle import Gate, Job, RunMode, WindowClosedError, window_provider
from spa.app.normalize import Normalizer, NormalizeResult, SourceMapping, VersionState
from spa.app.normalize import Outcome as Normalized
from spa.app.retention import Pruner
from spa.app.spend import Ledger
from spa.app.spend_owner import maintain
from spa.app.spend_runs import Runs
from spa.app.staging import StagingPruner
from spa.app.suppliers import Outcome as Resolution
from spa.app.suppliers import Resolver, ResolveResult
from spa.app.tasks import Consumer, Timings
from spa.db.agent_qualify import qualify
from spa.db.agent_session import PostgresAgentReads, agent_engine
from spa.db.agent_sql import TEMPLATES, rule_templates
from spa.db.anomalies import PostgresAnomalyStore
from spa.db.auth import database_target
from spa.db.campaign import PostgresCampaignStore
from spa.db.case_file import PostgresCaseFiles
from spa.db.cases import PostgresCaseStore
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.engine import identity_engine, require_identity
from spa.db.ingest import PostgresIngestStore, PostgresStagingStore
from spa.db.investigations import PostgresInvestigations, investigation_handlers
from spa.db.normalize import PostgresNormalizeStore
from spa.db.outbox import PostgresDispatchStore, PostgresPruneStore, PostgresWorkerStore
from spa.db.rules import query_coverage
from spa.db.suppliers import PostgresSupplierStore
from spa.db.window_state import Admission, DatabaseWindow
from spa.domain.rules import TOPICS
from spa.live import ExecutionBound, LiveRunner, consume_exit
from spa.main import ai_identity, ledger_stores, log_to_stderr
from spa.settings import AgentSettings, AiSettings, DatabaseJobSettings, JobSettings, LedgerSettings
from spa.worker.consume import consume

# Named, not __name__: run as ``python -m spa.jobs`` the module is ``__main__``, outside
# the ``spa`` handler, and its lines (including job failures) would be dropped.
logger = logging.getLogger("spa.jobs")

EVENT_TYPES: frozenset[str] = frozenset(investigation_handlers())
"""The event types the worker runs. Any other event fails until DEAD rather than being
run or reported done."""

DRAIN_BUDGET: Final = timedelta(seconds=240)
"""How long a draining worker keeps taking messages. The queue trigger peeks at most 32
messages and can't count past that, so each execution empties the queue it can."""

_IDENTITY = {
    "consume": "spa_worker",
    "prune": "spa_worker",
    "ingest": "spa_worker",
    "normalize": "spa_worker",
    "resolve": "spa_worker",
    "detect": "spa_worker",
    "cases": "spa_worker",
    "anomalies": "spa_worker",
    "campaign": "spa_worker",
    "agent-check": "spa_worker",
    "dispatch": "spa_dispatcher",
}
SOURCES: Mapping[str, type[Source]] = MappingProxyType(
    {"leeds": LeedsSource, "synthetic": SyntheticSource}
)
"""Council adapters by name. Kent waits for K1; Camden for its own work item. ``synthetic``
is the Leeds layout generated for hosted runs (Azure holds synthetic data only)."""
_SIZES = ("records", "pairs", "boundary")


def ingest_source(args: argparse.Namespace) -> Source:
    """The source an ingest reads, sized for ``synthetic``.

    Args:
        args (argparse.Namespace): The parsed arguments.

    Returns:
        Source: The adapter.
    """
    if args.source == "synthetic":
        sizes = {name: getattr(args, name) for name in _SIZES if getattr(args, name) is not None}
        # Only the campaign's labelled month asks for it; the CLI never does.
        return SyntheticSource(**sizes, instruction=getattr(args, "instruction", False))
    return SOURCES[args.source]()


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


MAINTENANCE_EXIT = 3


def _maintenance(stage: str, tenant_id: UUID) -> int:
    logger.warning(
        "%s.maintenance_required tenant=%s retry: as the table owner, python -m "
        "spa.db.maintain --stage %s --target HOST:PORT/DATABASE (README, getting started), "
        "then rerun",
        stage, tenant_id, stage,
    )  # fmt: skip
    return MAINTENANCE_EXIT


def _status(result: NormalizeResult) -> int:
    # The window refusing is not a failure (the same rule as every other job).
    if result.outcome is Normalized.MAINTENANCE_REQUIRED:
        return MAINTENANCE_EXIT  # the use case logged the relations
    return 0 if result.ok or result.outcome is Normalized.WINDOW_CLOSED else 1


def _resolved(result: ResolveResult, tenant_id: UUID) -> int:
    if result.ok or result.outcome is Resolution.WINDOW_CLOSED:
        return 0
    if result.outcome is Resolution.MAINTENANCE_REQUIRED:
        return _maintenance("resolve", tenant_id)
    logger.warning(
        "suppliers.pending manifest=%s retry: python -m spa.jobs resolve --tenant %s --manifest %s",
        result.manifest_id,
        tenant_id,
        result.manifest_id,
    )
    return 1


def _detected(result: DetectResult, tenant_id: UUID) -> int:
    if result.ok or result.outcome in (Detection.NOT_READY, Detection.WINDOW_CLOSED):
        return 0
    if result.outcome is Detection.MAINTENANCE_REQUIRED:
        return _maintenance("detect", tenant_id)
    logger.warning(
        "duplicates.not_published manifest=%s outcome=%s retry: python -m spa.jobs detect "
        "--tenant %s --manifest %s",
        result.manifest_id,
        result.outcome.value,
        tenant_id,
        result.manifest_id,
    )
    return 1


_BUILT_OK = frozenset(
    {
        BuildOutcome.SEALED,
        BuildOutcome.ALREADY_BUILT,
        BuildOutcome.BUILD_IN_PROGRESS,
        BuildOutcome.WINDOW_CLOSED,
    }
)


def built(result: BuildResult, tenant_id: UUID) -> int:
    """Return a case build's exit status, logging the retry when it didn't seal.

    Args:
        result (BuildResult): The build's outcome.
        tenant_id (UUID): The tenant.

    Returns:
        int: 0 when sealed, already built, in progress elsewhere or refused by the window;
            3 when a write needs maintenance; otherwise 1.
    """
    if result.outcome in _BUILT_OK:
        return 0
    if result.outcome is BuildOutcome.MAINTENANCE_REQUIRED:
        # A build stopped between batches stays open: the rerun after maintenance reports
        # BUILD_IN_PROGRESS until its deadline passes, then the next generation completes it.
        return _maintenance("cases", tenant_id)
    logger.warning(
        "cases.not_sealed outcome=%s reason=%s retry: python -m spa.jobs cases --tenant %s",
        result.outcome.value,
        result.reason or "-",
        tenant_id,
    )
    return 1


REFUSED_EXIT = 2
_ANOMALIES_OK = ANOMALIES_SUCCEEDED | {Anomaly.WINDOW_CLOSED}


def anomalies_status(results: Sequence[AnomalyResult], tenant_id: UUID) -> int:
    """Log each anomaly run's counts and return the batch's exit status.

    Args:
        results (Sequence[AnomalyResult]): One per target attempted.
        tenant_id (UUID): The tenant.

    Returns:
        int: 0 when every run evaluated, was already current or the window refused it;
            3 when one needs maintenance; 1 when one failed; otherwise 2 (refused).
    """
    statuses = {0}
    for result in results:
        counts = result.counts or {}
        logger.info(
            "anomalies.counts manifest=%s outcome=%s %s",
            result.manifest_id,
            result.outcome.value,
            " ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "-",
        )
        if result.outcome in _ANOMALIES_OK:
            continue
        if result.outcome is Anomaly.MAINTENANCE_REQUIRED:
            statuses.add(_maintenance("anomalies", tenant_id))
            continue
        logger.warning(
            "anomalies.not_evaluated manifest=%s outcome=%s retry: python -m spa.jobs "
            "anomalies --tenant %s --manifest %s",
            result.manifest_id,
            result.outcome.value,
            tenant_id,
            result.manifest_id,
        )
        statuses.add(1 if result.outcome is Anomaly.FAILED else REFUSED_EXIT)
    # A failure outranks maintenance, which outranks a refusal.
    return next(s for s in (1, MAINTENANCE_EXIT, REFUSED_EXIT, 0) if s in statuses)


async def _anomalies(args: argparse.Namespace, engine: AsyncEngine, gate: Gate) -> int:
    runner = AnomalyRunner(PostgresAnomalyStore(engine), gate)
    own = args.command == "anomalies"
    if own and args.manifest:
        results = [await runner.run(args.tenant, args.manifest)]
    else:
        # Chained after a build: the tenant's backlog, whatever the earlier step's limit.
        results = await runner.backlog(args.tenant, args.limit if own else BACKLOG_DEFAULT)
    return anomalies_status(results, args.tenant)


async def detect_affected(
    detector: Detector | None, store: PostgresDuplicateStore, tenant_id: UUID, manifest_id: UUID
) -> int:
    """Re-detect the targets whose read scope holds a newly resolved version.

    Args:
        detector (Detector | None): The use case, or None for ``--no-detect``.
        store (PostgresDuplicateStore): Its store.
        tenant_id (UUID): The tenant.
        manifest_id (UUID): The version just resolved.

    Returns:
        int: 0 if every affected target published (or wasn't ready), else 1.
    """
    if detector is None:
        return 0
    status = 0
    for result in await affected(detector, store, tenant_id, manifest_id):
        status |= _detected(result, tenant_id)
    return status


async def resolve_each(manifests: Sequence[UUID], step: Callable[[UUID], Awaitable[int]]) -> int:
    """Resolve (and re-detect) each version in turn, stopping at a maintenance refusal.

    Other failures don't stop the backlog. A maintenance refusal does: every later version
    would probe the same relations.

    Args:
        manifests (Sequence[UUID]): The versions, oldest first.
        step (Callable[[UUID], Awaitable[int]]): Resolves one version and detects what
            it affects; returns its exit status.

    Returns:
        int: The combined exit status: 3 if it stopped for maintenance.
    """
    status = 0
    for manifest_id in manifests:
        done = await step(manifest_id)
        status |= done
        if done == MAINTENANCE_EXIT:
            break
    return status


async def resolve(resolver: Resolver | None, tenant_id: UUID, manifest_id: UUID) -> int:
    """Resolve a verified version's suppliers, unless resolution is switched off.

    Args:
        resolver (Resolver | None): The use case, or None for ``--no-resolve``.
        tenant_id (UUID): The tenant.
        manifest_id (UUID): The verified version.

    Returns:
        int: 0 if it's published (or skipped, or the window refused it), else 1.
    """
    if resolver is None:
        logger.info("suppliers.skipped manifest=%s reason=no_resolve", manifest_id)
        return 0
    return _resolved(await resolver.run(tenant_id, manifest_id), tenant_id)


async def after_ingest(
    normalizer: Normalizer,
    tenant_id: UUID,
    result: RunResult,
    resolver: Resolver | None = None,
) -> int:
    """Normalize a newly staged version, then resolve its suppliers; report what waits.

    Staging, normalization and resolution are separate transactions and separate
    outcomes: a later step failing never changes an earlier step's success.

    Args:
        normalizer (Normalizer): The normalization use case.
        tenant_id (UUID): The tenant.
        result (RunResult): How the import run ended.
        resolver (Resolver | None): Supplier resolution; None to skip it.

    Returns:
        int: The exit status: 0 only if the observed version is normalized and, when
        resolving, published.
    """
    if not result.ok or result.manifest_id is None:
        return 1
    if result.outcome is Outcome.STAGED_NEW_VERSION:
        normalized = await normalizer.run(tenant_id, result.manifest_id)
        if not normalized.ok:
            return _status(normalized)
        return await resolve(resolver, tenant_id, result.manifest_id)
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
    # Verified earlier: catch up on a resolution that is still missing (a no-op if not).
    return await resolve(resolver, tenant_id, result.manifest_id)


def _window(source: str, engine: AsyncEngine, mode: RunMode) -> Gate:
    provider = DatabaseWindow(engine) if source == "database" else window_provider(source)
    return Gate(provider, mode)


def _admission(source: str, mode: RunMode) -> Admission | None:
    if source != "database":
        return None
    return Admission.STARTUP if mode is RunMode.STARTUP else Admission.NORMAL


async def _database_job(args: argparse.Namespace) -> int:
    settings = DatabaseJobSettings()
    async with identity_engine(
        settings.database_url.get_secret_value(),
        settings.auth(),
        admission=_admission(settings.window_state, RunMode.NORMAL),
    ) as engine:
        gate = _window(settings.window_state, engine, RunMode.NORMAL)
        await require_identity(engine, _IDENTITY[args.command])
        if args.command == "prune":
            await ledger_first()

            async def outbox() -> bool:
                await Pruner(PostgresPruneStore(engine), gate).run()
                return True

            async def staging() -> bool:
                return (await StagingPruner(PostgresStagingStore(engine), gate).run()).ok

            return await prune([("outbox", outbox), ("staging", staging)])
        if args.command == "campaign":
            return await campaign(engine, gate)
        if args.command == "anomalies":
            return await _anomalies(args, engine, gate)
        builder = CaseBuilder(PostgresCaseStore(engine), gate)
        if args.command == "cases":
            status = built(await builder.run(args.tenant), args.tenant)
        else:
            status = await _detecting_job(args, engine, gate)
            if status != 0 or args.no_cases or args.no_resolve or args.no_detect:
                return status
            status = built(await builder.run(args.tenant), args.tenant)
        if status == 0 and not args.no_anomalies:
            status = await _anomalies(args, engine, gate)
        return status


CAMPAIGN_TENANTS: Final = (
    UUID("00000000-0000-4000-8000-00000000a9a9"),
    UUID("00000000-0000-4000-8000-00000000b9b9"),
)
"""The hosted run's tenants, reserved for synthetic data: the sign-in check's test tenant,
and one for isolation."""
CAMPAIGN_MONTHS: Final = tuple(date(2026, month, 1) for month in range(2, 9))
"""February to August 2026: March and April are the overlapping pair, and every other
month covers them (Leeds reads one month before through four after)."""
M2_LOCK_LIMIT: Final = 2.0
"""Seconds a publication may hold its period locks (the strict hosted objective)."""
_SMALL: Final = {"records": 200, "pairs": 5, "boundary": 3}
_LEEDS: Final = {"records": LEEDS_SIZE, "pairs": 50, "boundary": 20}
E3_PERIOD: Final = date(2025, 1, 1)
"""The Dev Evaluation's labelled month, first tenant only. No campaign month's read scope
reaches it and its own reaches none of theirs, so it changes no existing case."""
_E3: Final = {"records": 200, "pairs": 0, "boundary": 0, "instruction": True}
LABELLED: Final = (True, False)
"""Which campaign tenant gets the labelled month: the sign-in tenant, where the requester is."""


def _synthetic(
    tenant: UUID, period: date, sizes: Mapping[str, int | bool], detect: bool = True
) -> argparse.Namespace:
    return argparse.Namespace(
        command="ingest", source="synthetic", tenant=tenant, period=period, force_fetch=False,
        manifest=None, limit=None, from_period=None, no_resolve=False, no_detect=not detect,
        no_cases=True, **sizes,
    )  # fmt: skip


def _normalize(tenant: UUID, manifest: UUID, detect: bool) -> argparse.Namespace:
    return argparse.Namespace(
        command="normalize", source=None, tenant=tenant, manifest=manifest, limit=None,
        from_period=None, no_resolve=False, no_detect=not detect, no_cases=True,
    )  # fmt: skip


async def _build(tenant: UUID, engine: AsyncEngine, gate: Gate) -> int:
    return built(await CaseBuilder(PostgresCaseStore(engine), gate).run(tenant), tenant)


def _plan(sized: Mapping[str, int]) -> list[Mapping[str, int]]:
    return [_SMALL, sized, sized, *[_SMALL] * (len(CAMPAIGN_MONTHS) - 3)]


def expected(sized: Mapping[str, int], labelled: bool = False) -> tuple[int, int]:
    """Payments and distinct flagged pairs a tenant's campaign must store.

    Args:
        sized (Mapping[str, int]): The sizes of its March and April.
        labelled (bool): The tenant also gets the labelled month.

    Returns:
        tuple[int, int]: Payments, and the planted pairs plus each month's 3rd paired with
        the month before's 28th (as many as both months plant), plus the labelled pair.
    """
    plan = _plan(sized)
    boundary = sum(min(a["boundary"], b["boundary"]) for a, b in itertools.pairwise(plan))
    payments, pairs = sum(s["records"] for s in plan), sum(s["pairs"] for s in plan) + boundary
    return (payments + _E3["records"], pairs + 1) if labelled else (payments, pairs)


def planted(sized: Mapping[str, int], labelled: bool = False) -> Counter[str]:
    """The supplier names a tenant's campaign must flag, each exactly once.

    Args:
        sized (Mapping[str, int]): The sizes of its March and April.
        labelled (bool): The tenant also gets the labelled month.

    Returns:
        Counter[str]: Each planted pair's supplier name, each boundary pair's and, when
        labelled, the instruction label's.
    """
    names: Counter[str] = Counter([INSTRUCTION_LABEL] if labelled else [])
    plan = _plan(sized)
    for i, (period, sizes) in enumerate(zip(CAMPAIGN_MONTHS, plan, strict=True)):
        names.update(f"Synthetic Planted {period:%Y%m} {j:03d} Ltd" for j in range(sizes["pairs"]))
        if i:
            before = CAMPAIGN_MONTHS[i - 1]
            shared = min(plan[i - 1]["boundary"], sizes["boundary"])
            names.update(f"Synthetic Boundary {before:%Y%m} {j:03d} Ltd" for j in range(shared))
    return names


async def _run_month(
    tenant: UUID, period: date, sizes: Mapping[str, int | bool], engine: AsyncEngine, gate: Gate,
    store: PostgresCampaignStore, detect: bool = True,
) -> int:  # fmt: skip
    # An interrupted run can leave the month staged: normalize it once, then ingest (the
    # same bytes match that version, so nothing is staged twice).
    adapter = SyntheticSource.spec.adapter_version
    state = await store.current(tenant, period)
    if await store.foreign(tenant, period, adapter) or (state and state.adapter_version != adapter):
        logger.error("campaign.refused tenant=%s period=%s reason=not_synthetic", tenant, period)
        return 1
    if state is not None and state.state == "PENDING":
        logger.info(
            "campaign.resume tenant=%s period=%s manifest=%s", tenant, period, state.manifest_id
        )
        status = await _detecting_job(_normalize(tenant, state.manifest_id, detect), engine, gate)
        if status:
            return status
    return await _detecting_job(_synthetic(tenant, period, sizes, detect), engine, gate)


async def _m2(tenant: UUID, engine: AsyncEngine, gate: Gate, store: PostgresCampaignStore) -> int:
    # Both overlapping months' detections at once: each publication takes its period locks.
    pair = CAMPAIGN_MONTHS[1:3]
    states = [await store.current(tenant, period) for period in pair]
    if any(s is None or not s.verified for s in states):
        logger.error(
            "campaign.m2 tenant=%s refused: the overlapping months aren't normalized", tenant
        )
        return 1
    manifests = [s.manifest_id for s in states if s is not None]
    detector = Detector(PostgresDuplicateStore(engine), gate)
    results = await asyncio.gather(*(detector.run(tenant, m) for m in manifests))
    runs = [r.run_id for r in results if r.run_id is not None]
    scopes = await store.scopes(tenant, runs)
    for period, result in zip(pair, results, strict=True):
        scope = scopes.get(result.run_id, []) if result.run_id else []
        began, ended = result.published or (None, None)
        logger.info(
            "campaign.m2 tenant=%s period=%s outcome=%s lock_hold_s=%r run=%s scope=%s "
            "published_from=%s published_to=%s",
            tenant, f"{period:%Y-%m}", result.outcome, result.lock_hold, result.run_id,
            ",".join(f"{p:%Y-%m}" for p in scope),
            began.isoformat() if began else "-", ended.isoformat() if ended else "-",
        )  # fmt: skip
    status = 0
    for result in results:
        status |= _detected(result, tenant)
    if status == MAINTENANCE_EXIT:
        return status
    published = [r for r in results if r.outcome is Detection.DETECTED]
    holds = [r.lock_hold for r in published if r.lock_hold is not None]
    shared = (
        set.intersection(*(set(scopes.get(r.run_id, [])) for r in published if r.run_id))
        if published
        else set()
    )
    # Both publications ran at the same time: each began before the other ended.
    intervals = [r.published for r in published if r.published is not None]
    overlapped = len(intervals) == 2 and max(s for s, _ in intervals) < min(e for _, e in intervals)
    established = len(published) == 2 and len(holds) == 2 and bool(shared) and overlapped
    held = max(holds) if holds else None
    if holds and held is not None and held >= M2_LOCK_LIMIT:
        status = 1
    logger.info(
        "campaign.m2.result tenant=%s established=%s overlapped=%s max_lock_hold_s=%r "
        "shared_periods=%s",
        tenant, str(established).lower(), str(overlapped).lower(), held,
        ",".join(f"{p:%Y-%m}" for p in sorted(shared)),
    )  # fmt: skip
    return status


async def _verify(
    tenant: UUID, sized: Mapping[str, int], store: PostgresCampaignStore, labelled: bool = False
) -> int:
    payments, pairs = expected(sized, labelled)
    months, plan = list(CAMPAIGN_MONTHS), list[Mapping[str, int | bool]](_plan(sized))
    if labelled:
        months, plan = [*months, E3_PERIOD], [*plan, _E3]
    found = await store.readback(tenant, months)
    problems = []
    for (period, month), sizes in zip(found.months.items(), plan, strict=True):
        label = f"{period:%Y-%m}"
        if month is None:
            problems.append(f"{label}: no current version")
        elif month.adapter_version != SyntheticSource.spec.adapter_version:
            problems.append(f"{label}: not synthetic ({month.adapter_version})")
        elif not (month.state == "CURRENT" and month.resolved and month.detected):
            problems.append(
                f"{label}: state={month.state} resolved={month.resolved} detected={month.detected}"
            )
        elif (month.rows_normalized, month.rows_rejected) != (sizes["records"], 0):
            problems.append(
                f"{label}: normalized={month.rows_normalized} rejected={month.rows_rejected}"
            )
    if found.payments != payments:
        problems.append(f"payments={found.payments} (expected {payments})")
    # Exactly the planted pairs: one each, same supplier and amount at both ends.
    names = Counter(
        str(earlier)
        for earlier, later, same in found.pairs
        if earlier and earlier == later and same
    )
    if len(found.pairs) != pairs or names != planted(sized, labelled):
        missing = (planted(sized, labelled) - names).total()
        problems.append(f"pairs={len(found.pairs)} (expected {pairs}), {missing} planted missing")
    if found.foreign_endpoints:
        problems.append(f"{found.foreign_endpoints} current flag(s) outside the tenant")
    if not found.sealed_build:
        problems.append("the latest case build isn't sealed")
    if not found.decidable:
        problems.append("no case is ready for review")
    for problem in problems:
        logger.error("campaign.readback tenant=%s %s", tenant, problem)
    logger.info(
        "campaign.readback tenant=%s ok=%s payments=%d pairs=%d foreign_endpoints=%d "
        "sealed_build=%s decidable=%d",
        tenant, str(not problems).lower(), found.payments, len(found.pairs),
        found.foreign_endpoints, str(found.sealed_build).lower(), found.decidable,
    )  # fmt: skip
    return 1 if problems else 0


async def campaign(engine: AsyncEngine, gate: Gate) -> int:
    """The hosted run: synthetic months for both tenants, re-detection, cases, then proof.

    For each tenant: February; March and April, normalized and resolved, then both
    detected at once (M2: their publications contend for the same period locks); May to
    August; re-detection from February; the case build; and a readback that must find
    every month verified, resolved and detected, the exact payments and planted pairs,
    and a sealed build. A month an earlier run left staged is normalized once and resumed.
    A step needing maintenance stops everything (exit 3); any other failure fails the run
    but the rest still runs. Safe to rerun: each step reuses what is already stored.

    Args:
        engine (AsyncEngine): The worker's engine.
        gate (Gate): The window gate.

    Returns:
        int: 0 when everything held and was read back, 3 for maintenance, 1 otherwise.
    """
    store = PostgresCampaignStore(engine)
    status = 0
    first, overlapping, after = CAMPAIGN_MONTHS[0], CAMPAIGN_MONTHS[1:3], CAMPAIGN_MONTHS[3:]
    plans = zip((_LEEDS, _SMALL), LABELLED, strict=True)
    for tenant, (sized, labelled) in zip(CAMPAIGN_TENANTS, plans, strict=True):
        logger.info("campaign.tenant tenant=%s", tenant)
        if await store.provenance(tenant, SyntheticSource.spec.adapter_version):
            # Refused before any write: this tenant's history isn't all synthetic.
            logger.error("campaign.refused tenant=%s reason=not_synthetic_history", tenant)
            status = 1
            continue
        month = functools.partial(_run_month, tenant, engine=engine, gate=gate, store=store)
        steps: list[Callable[[], Awaitable[int]]] = [
            functools.partial(month, first, _SMALL),
            *[functools.partial(month, period, sized, detect=False) for period in overlapping],
            functools.partial(_m2, tenant, engine, gate, store),
            *[functools.partial(month, period, _SMALL) for period in after],
            # Re-detection sweeps from February 2026, so the labelled month detects itself.
            *([functools.partial(month, E3_PERIOD, _E3)] if labelled else []),
            functools.partial(_redetect, tenant, engine, gate),
            functools.partial(_build, tenant, engine, gate),
            functools.partial(_verify, tenant, sized, store, labelled),
        ]
        for step in steps:
            result = await step()
            if result == MAINTENANCE_EXIT:
                logger.error("campaign.stopped tenant=%s reason=maintenance_required", tenant)
                return MAINTENANCE_EXIT
            status |= result
    logger.info("campaign.finished status=%d", 1 if status else 0)
    return 1 if status else 0


async def _redetect(tenant: UUID, engine: AsyncEngine, gate: Gate) -> int:
    duplicates = PostgresDuplicateStore(engine)
    args = argparse.Namespace(
        tenant=tenant, manifest=None, from_period=CAMPAIGN_MONTHS[0], limit=24
    )
    return await _detect(args, Detector(duplicates, gate), duplicates)


async def _synthetic_boundary(args: argparse.Namespace, engine: AsyncEngine) -> str | None:
    # The campaign tenants hold synthetic data only, and synthetic data stays in them.
    synthetic, reserved = args.source == "synthetic", args.tenant in CAMPAIGN_TENANTS
    if synthetic and not reserved:
        return "synthetic_outside_campaign_tenants"
    if reserved and not synthetic:
        return "campaign_tenant_is_synthetic_only"
    if synthetic:
        adapter = SyntheticSource.spec.adapter_version
        if await PostgresCampaignStore(engine).foreign(args.tenant, args.period, adapter):
            return "other_adapter_version_present"
    return None


async def _detecting_job(args: argparse.Namespace, engine: AsyncEngine, gate: Gate) -> int:
    # ingest, normalize, resolve and detect: each may run detection.
    resolver = Resolver(PostgresSupplierStore(engine), gate)
    duplicates = PostgresDuplicateStore(engine)
    detector = None if args.no_detect else Detector(duplicates, gate)

    async def resolve_then_detect(chained: Resolver | None, manifest_id: UUID) -> int:
        status = await resolve(chained, args.tenant, manifest_id)
        if status or chained is None:
            return status
        return await detect_affected(detector, duplicates, args.tenant, manifest_id)

    if args.command == "detect":
        return await _detect(args, Detector(duplicates, gate), duplicates)
    if args.command == "resolve":
        manifests = (
            [args.manifest] if args.manifest else await resolver.backlog(args.tenant, args.limit)
        )
        status = await resolve_each(
            manifests, lambda manifest_id: resolve_then_detect(resolver, manifest_id)
        )
        logger.info(
            "suppliers.resources versions=%d peak_rss_kib=%s",
            len(manifests),
            _peak_memory_kib() or "-",
        )
        return status
    chained = None if args.no_resolve else resolver
    normalizer = Normalizer(PostgresNormalizeStore(engine), gate, MAPPINGS)
    if args.command == "normalize":
        normalized = await normalizer.run(args.tenant, args.manifest)
        status = _status(normalized)
        if normalized.ok:
            status = await resolve_then_detect(chained, args.manifest)
        logger.info("normalize.resources peak_rss_kib=%s", _peak_memory_kib() or "-")
        return status
    if refusal := await _synthetic_boundary(args, engine):
        logger.error("ingest.refused reason=%s", refusal)
        return 1
    ingestor = Ingestor(ingest_source(args), PostgresIngestStore(engine), gate)
    try:
        result = await ingestor.run(args.tenant, args.period, args.force_fetch)
    except WindowClosedError as exc:
        logger.info("ingest.closed: %s", exc)
        return 0
    except TenantInactiveError:
        logger.error("ingest.refused reason=tenant_inactive")
        return 1
    status = await after_ingest(normalizer, args.tenant, result, chained)
    if status == 0 and chained is not None and result.manifest_id is not None:
        status = await detect_affected(detector, duplicates, args.tenant, result.manifest_id)
    logger.info("ingest.resources peak_rss_kib=%s", _peak_memory_kib() or "-")
    return status


async def _detect(
    args: argparse.Namespace, detector: Detector, store: PostgresDuplicateStore
) -> int:
    if args.manifest:
        return _detected(await detector.run(args.tenant, args.manifest), args.tenant)
    results, after = await backlog(detector, store, args.tenant, args.from_period, args.limit)
    status = 0
    for result in results:
        status |= _detected(result, args.tenant)
    stopped = bool(results) and not (results[-1].ok or results[-1].outcome in DETERMINISTIC)
    logger.info(
        "duplicates.batch targets=%d stopped=%s next_from_period=%s peak_rss_kib=%s",
        len(results),
        str(stopped).lower(),
        "-" if after is None else after.strftime("%Y-%m"),
        _peak_memory_kib() or "-",
    )
    return status


LedgerOpener = Callable[[], AbstractAsyncContextManager[tuple[LedgerStore, SnapshotStore, str]]]


def ledger_runs(
    opener: LedgerOpener | None = None, *, clock: Callable[[], datetime] | None = None
) -> OpenRuns | None:
    """The ledger's run operations for one delivery, or None without ledger settings.

    Without them an investigation's claim is transient, and after its retries it ends
    ``FAILED(ledger_unavailable)``: nothing is ever run unbudgeted.

    Args:
        opener (LedgerOpener | None): Tests only; otherwise the configured stores.
        clock (Callable[[], datetime] | None): Tests only; otherwise UTC now.

    Returns:
        OpenRuns | None: Opens the stores and yields their runs.
    """
    if opener is None:
        settings = LedgerSettings()
        if not settings.configured:
            return None
        opener = functools.partial(ledger_stores, settings)
    opened = opener

    @asynccontextmanager
    async def open_runs() -> AsyncIterator[Runs]:
        async with contextlib.AsyncExitStack() as stack:
            try:
                store, snapshots, caller = await stack.enter_async_context(opened())
            except Exception as exc:
                # The credential, its object id or the storage clients couldn't be had:
                # the ledger is unavailable, which the handlers bound. Errors inside the
                # block below keep their own meaning.
                raise LedgerUnavailableError("ledger could not be opened") from exc
            ledger = Ledger(store, snapshots, caller=caller)
            if clock is not None:
                ledger.clock = clock
            yield Runs(ledger)

    return open_runs


async def ledger_first(
    opener: LedgerOpener | None = None, *, clock: Callable[[], datetime] | None = None
) -> str | None:
    """The ledger check and reconciler, first in every worker and daily execution.

    A no-op without ledger settings. A failure is logged and never stops the job:
    without a reachable, healthy ledger nothing can be spent anyway.

    Args:
        opener (LedgerOpener | None): Tests only; otherwise the configured stores.
        clock (Callable[[], datetime] | None): Tests only; otherwise UTC now.

    Returns:
        str | None: The check's status, or None when nothing ran.
    """
    if opener is None:
        settings = LedgerSettings()
        if not settings.configured:
            return None
        opener = functools.partial(ledger_stores, settings)
    try:
        async with opener() as (store, snapshots, caller):
            ledger = Ledger(store, snapshots, caller=caller)
            if clock is not None:
                ledger.clock = clock
            verdict = await maintain(ledger)
    except Exception:
        logger.warning("ledger.maintenance_failed")
        return None
    logger.info("ledger.maintained status=%s", verdict.status)
    return verdict.status


def live_runner_enabled(ai: AiSettings, ledger: Callable[[], LedgerSettings]) -> bool:
    """Whether the consume job composes the live runner.

    Args:
        ai (AiSettings): The AI settings; ``azure`` mode is the switch.
        ledger (Callable[[], LedgerSettings]): Reads the ledger settings, only when live.

    Returns:
        bool: True in azure mode.

    Raises:
        ValueError: For azure mode without the ledger: nothing may be spent unmetered.
    """
    if ai.mode != "azure":
        return False
    if not ledger().configured:
        raise ValueError("azure mode needs the ledger")
    return True


@asynccontextmanager
async def _live_runner(
    settings: JobSettings, live: tuple[AiSettings, AgentSettings] | None, stop: asyncio.Event,
    mode: RunMode, started: float,
) -> AsyncIterator[tuple[AgentRunner | None, ExecutionBound | None]]:  # fmt: skip
    """The live runner and its execution bound, or neither (fake close)."""
    if live is None:
        yield None, None
        return
    ai, agent = live
    config = AzureAiConfig(
        openai_endpoint=ai.openai_endpoint or "",
        safety_endpoint=ai.safety_endpoint or "",
        language_endpoint=ai.language_endpoint or "",
        chat_deployment=ai.chat_deployment or "",
        embedding_deployment=ai.embedding_deployment or "",
        openai_scope=ai.openai_scope,
        cognitive_scope=ai.cognitive_scope,
    )
    bound = ExecutionBound(stop, started=started)
    async with (
        database_target(settings.database_url.get_secret_value(), settings.auth()) as target,
        azure_clients(config, ai_identity(ai)) as ports_for,
    ):
        engine = agent_engine(target, admission=_admission(settings.window_state, mode))
        templates = {**TEMPLATES, **rule_templates(agent.retrieval, agent.rrf_k)}
        try:
            runner = LiveRunner(
                lambda runs: PostgresAgentReads(engine, runs, templates=templates), ports_for,
                PROMPTS[agent.prompt], bound,
                CaseFileSteps(PostgresInvestigations.of, PostgresCaseFiles.of),
                deployment=config.chat_deployment,
            )  # fmt: skip
            yield runner, bound
        finally:
            await engine.dispose()


async def _queue_job(args: argparse.Namespace) -> int:
    command, startup = args.command, args.startup
    started = monotonic()  # the cut-off counts from here (design §9.3)
    live: tuple[AiSettings, AgentSettings] | None = None
    if command == "consume":
        # Checked before any receive: a bad AI setting stops the job, never runs fake.
        try:
            ai, agent = AiSettings(), AgentSettings()
            if live_runner_enabled(ai, LedgerSettings):
                live = ai, agent
        except ValueError:  # pydantic's ValidationError included
            logger.error("agent.settings_refused")
            return 2
    settings = JobSettings()
    mode = RunMode.STARTUP if startup else RunMode.NORMAL
    connection = settings.queue_connection.get_secret_value() if settings.queue_connection else None
    key = settings.envelope_key_bytes()
    async with (
        identity_engine(
            settings.database_url.get_secret_value(),
            settings.auth(),
            admission=_admission(settings.window_state, mode),
        ) as engine,
        queue_opener(connection, settings.queue_account_url, settings.azure_client_id) as queue,
    ):
        gate = _window(settings.window_state, engine, mode)
        await require_identity(engine, _IDENTITY[command])
        if live is not None and live[1].retrieval == "hybrid":
            # A topic with no stored vector would silently rank by keyword alone.
            async with engine.connect() as reader:
                topics, stored = await query_coverage(reader, list(TOPICS.values()))
            if stored != topics:
                logger.error("agent.settings_refused reason=hybrid_topic_vectors stored=%d "
                             "topics=%d", stored, topics)  # fmt: skip
                return 2
        if command == "dispatch":
            async with (
                queue(settings.queue_work) as work,
                queue(settings.queue_poison) as poison,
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
        await ledger_first()
        if args.drain:
            # Stop taking messages well inside the execution's 300 s, so the last one ends.
            loop.call_later(DRAIN_BUDGET.total_seconds(), stop.set)
        async with (
            queue(settings.queue_work) as work,
            _live_runner(settings, live, stop, mode, started) as (
                runner,
                bound,
            ),
        ):
            store = PostgresWorkerStore(engine)
            handlers = investigation_handlers(
                store, ledger_runs(), FastPath(work, key).publish, runner=runner
            )
            admit = bound.admits if bound is not None else None
            consumer = Consumer(store, work, key, handlers, gate, timings, admit=admit)
            await consume(
                consumer, work, stop, timings.visibility, once=args.once, drain=args.drain
            )
        return consume_exit(bound)


_SUBJECT = re.compile(r"[0-9a-f]{64}")


async def _agent_check() -> int:
    # Read only, and nothing is opened until the owner's subject is set (design §14.1).
    subject = os.environ.get("SPA_AGENT_CHECK_SUBJECT", "")
    if not _SUBJECT.fullmatch(subject):
        logger.error("agent_check.no_subject")
        return 2
    settings = DatabaseJobSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = agent_engine(target, admission=_admission(settings.window_state, RunMode.NORMAL))
        try:
            await require_identity(engine, _IDENTITY["agent-check"])  # before any lookup
            tenant, other = CAMPAIGN_TENANTS
            report = await agent_check(engine, subject, qualify, tenant=tenant, other_tenant=other)
        finally:
            await engine.dispose()
    logger.info(report.line())
    return 0 if report.ok else 1


async def _run(args: argparse.Namespace) -> int:
    if args.command == "agent-check":
        return await _agent_check()
    if args.command in (
        "prune", "ingest", "normalize", "resolve", "detect", "cases", "anomalies", "campaign",
    ):  # fmt: skip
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
    passes = parser.add_mutually_exclusive_group()
    passes.add_argument("--once", action="store_true", help="consume: one batch, then exit")
    passes.add_argument(
        "--drain", action="store_true", help="consume: until the queue is empty, then exit"
    )
    parser.add_argument("--startup", action="store_true", help="dispatch: startup mode")
    parser.add_argument("--tenant", type=_tenant, help="ingest, normalize, resolve, detect: tenant")
    parser.add_argument("--manifest", type=_tenant, help="normalize, resolve, detect: the version")
    parser.add_argument("--limit", type=int, help="resolve, detect: at most this many (1-100)")
    parser.add_argument(
        "--no-resolve", action="store_true", help="ingest, normalize: don't resolve suppliers"
    )
    parser.add_argument(
        "--no-detect", action="store_true", help="ingest, normalize, resolve: don't detect"
    )
    parser.add_argument(
        "--no-cases", action="store_true", help="ingest, normalize, resolve, detect: no case build"
    )
    parser.add_argument(
        "--no-anomalies",
        action="store_true",
        help="ingest, normalize, resolve, detect, cases: don't evaluate anomalies",
    )
    parser.add_argument("--from-period", type=_month, help="detect: resume from this month")
    parser.add_argument("--period", type=_month, help="ingest: the month, YYYY-MM")
    parser.add_argument("--force-fetch", action="store_true", help="ingest: fetch unconditionally")
    for size in _SIZES:
        parser.add_argument(f"--{size}", type=int, help=f"ingest synthetic: {size} per month")
    args = parser.parse_args(argv)
    ingest = args.command == "ingest"
    if ingest and (args.source is None or args.tenant is None or args.period is None):
        parser.error("ingest needs a source, --tenant and --period")
    if any(getattr(args, size) is not None for size in _SIZES):
        if args.source != "synthetic":
            parser.error("--records, --pairs and --boundary are for ingest synthetic only")
        try:
            ingest_source(args)
        except ValueError as exc:
            parser.error(str(exc))
    normalize = args.command == "normalize"
    resolving = args.command == "resolve"
    detecting = args.command == "detect"
    anomalies = args.command == "anomalies"
    batch = resolving or detecting or anomalies
    if normalize and (args.tenant is None or args.manifest is None or args.source):
        parser.error("normalize needs --tenant and --manifest, and no source")
    if batch and (args.tenant is None or args.source):
        parser.error(f"{args.command} needs --tenant, and no source")
    if batch and args.manifest and (args.limit is not None or args.from_period):
        parser.error(f"{args.command} takes --manifest or a batch, not both")
    if args.limit is not None and not (batch and 1 <= args.limit <= 100):
        parser.error("--limit is for resolve, detect and anomalies only, between 1 and 100")
    if batch and args.limit is None:
        args.limit = 24
    if args.from_period and not detecting:
        parser.error("--from-period is for detect only")
    if not (normalize or batch) and args.manifest:
        parser.error("--manifest is for normalize, resolve, detect and anomalies only")
    if not ingest and (args.source or args.period or args.force_fetch):
        parser.error("a source, --period and --force-fetch are for ingest only")
    if not (ingest or normalize or batch or args.command == "cases") and args.tenant:
        parser.error("--tenant is for ingest, normalize, resolve, detect, cases and anomalies only")
    if args.no_resolve and not (ingest or normalize):
        parser.error("--no-resolve is for ingest and normalize only")
    if args.no_detect and not (ingest or normalize or resolving):
        parser.error("--no-detect is for ingest, normalize and resolve only")
    if args.no_cases and not (ingest or normalize or resolving or detecting):
        parser.error("--no-cases is for ingest, normalize, resolve and detect only")
    if args.no_anomalies and not (
        ingest or normalize or resolving or detecting or args.command == "cases"
    ):
        parser.error("--no-anomalies is for ingest, normalize, resolve, detect and cases only")
    if args.command == "cases" and (
        args.tenant is None or args.manifest or args.limit is not None or args.source
    ):
        parser.error("cases needs --tenant only")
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
        logger.error(
            "outbox.job_failed command=%s error=%s%s where=%s",
            args.command,
            type(exc).__name__,
            _sqlstate(exc),
            _where(exc),
        )
        return 1


def _sqlstate(exc: Exception) -> str:
    # The database's error code says what failed without its message.
    state = getattr(getattr(exc, "orig", None), "sqlstate", None)
    return f" sqlstate={state}" if isinstance(state, str) else ""


def _where(exc: Exception) -> str:
    # The innermost frame in the app's own code: the step that failed, not the driver.
    found = "-"
    for frame, _ in traceback.walk_tb(exc.__traceback__):
        module = str(frame.f_globals.get("__name__", ""))
        if module == "spa" or module.startswith("spa."):
            found = f"{module}:{frame.f_code.co_name}"
    return found


if __name__ == "__main__":
    raise SystemExit(main())
