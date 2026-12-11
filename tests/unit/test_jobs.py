"""The jobs entry point: its arguments, its settings, and what a scheduler sees."""

import contextlib
from collections.abc import AsyncIterator
from datetime import date
from typing import Any, cast
from uuid import UUID

import pytest

from spa import jobs
from spa.app.lifecycle import Job, RunMode, WindowClosedError, WindowState, allowed
from spa.settings import DatabaseJobSettings


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "log_to_stderr", lambda: None)


@pytest.mark.parametrize("status", [0, 1])
def test_the_exit_status_is_the_runs(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _quiet(monkeypatch)

    async def finished(args: object) -> int:
        return status

    monkeypatch.setattr(jobs, "_run", finished)
    assert jobs.main(["dispatch"]) == status


def test_an_error_exits_nonzero_and_logs_only_its_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _quiet(monkeypatch)

    async def broken(args: object) -> int:
        raise ConnectionError("detail-marker-7f3a")  # stands in for connection details

    monkeypatch.setattr(jobs, "_run", broken)
    assert jobs.main(["prune"]) == 1
    assert "outbox.job_failed command=prune error=ConnectionError" in caplog.text
    assert "detail-marker-7f3a" not in caplog.text


TENANT = "00000000-0000-4000-8000-0000000008a1"
DB_URL = "postgresql+asyncpg://spa_worker@localhost/spa"


def test_ingest_arguments_are_parsed() -> None:
    args = jobs.parse_args(["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09"])
    assert (args.source, args.tenant, args.period, args.force_fetch) == (
        "leeds",
        UUID(TENANT),
        date(2026, 9, 1),
        False,
    )
    assert jobs.parse_args([*_ingest(), "--force-fetch"]).force_fetch is True


def test_detect_arguments_are_parsed() -> None:
    args = jobs.parse_args(["detect", "--tenant", TENANT, "--from-period", "2026-05"])
    assert (args.tenant, args.manifest, args.from_period, args.limit) == (
        UUID(TENANT),
        None,
        date(2026, 5, 1),
        24,
    )
    assert jobs.parse_args([*_ingest(), "--no-detect"]).no_detect is True


def _ingest() -> list[str]:
    return ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09"]


@pytest.mark.parametrize(
    "argv",
    [
        ["ingest", "leeds", "--period", "2026-09"],  # no tenant
        ["ingest", "leeds", "--tenant", TENANT],  # no period
        ["ingest", "--tenant", TENANT, "--period", "2026-09"],  # no source
        ["ingest", "kent", "--tenant", TENANT, "--period", "2026-09"],  # not available (K1)
        ["ingest", "leeds", "--tenant", TENANT.upper(), "--period", "2026-09"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-9"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-13"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09-01"],
        ["prune", "--tenant", TENANT],  # ingest options elsewhere
        ["consume", "--force-fetch"],
        ["detect"],  # no tenant
        ["detect", "--tenant", TENANT, "--manifest", TENANT, "--limit", "3"],
        ["detect", "--tenant", TENANT, "--manifest", TENANT, "--from-period", "2026-09"],
        ["detect", "--tenant", TENANT, "--limit", "101"],
        ["detect", "--tenant", TENANT, "--no-detect"],
        ["resolve", "--tenant", TENANT, "--from-period", "2026-09"],
        ["prune", "--no-detect"],
        ["cases"],  # no tenant
        ["cases", "--tenant", TENANT, "--manifest", TENANT],
        ["cases", "--tenant", TENANT, "--limit", "3"],
        ["cases", "--tenant", TENANT, "--no-cases"],
        ["prune", "--no-cases"],
    ],
)
def test_bad_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(argv)
    assert caught.value.code == 2


@pytest.mark.parametrize("status", [0, 1])
def test_an_import_run_sets_the_exit_status(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _quiet(monkeypatch)
    seen: list[str] = []

    async def finished(args: object) -> int:
        seen.append(getattr(args, "command", ""))
        return status

    monkeypatch.setattr(jobs, "_run", finished)
    assert jobs.main(_ingest()) == status and seen == ["ingest"]


def test_prune_and_ingest_need_no_queue_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SPA_QUEUE_CONNECTION", "SPA_ENVELOPE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPA_DATABASE_URL", DB_URL)
    monkeypatch.setenv("SPA_WINDOW_STATE", "local-open")
    assert DatabaseJobSettings().window_state == "local-open"


def test_ingestion_runs_only_in_an_open_window_never_at_startup() -> None:
    assert allowed(WindowState.OPEN, RunMode.NORMAL, Job.INGEST)
    for state in (WindowState.RESTORING, WindowState.CLOSING, WindowState.CLOSED):
        assert not allowed(state, RunMode.NORMAL, Job.INGEST)
    for state in WindowState:
        assert not allowed(state, RunMode.STARTUP, Job.INGEST)


# --- Prune steps are independent (R28-03) ---


def _step(ran: list[str], name: str, outcome: bool | Exception) -> tuple[str, Any]:
    async def step() -> bool:
        ran.append(name)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return name, step


async def test_an_outbox_prune_failure_never_stops_staging_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ran: list[str] = []
    steps = [_step(ran, "outbox", ConnectionError("detail-marker")), _step(ran, "staging", True)]
    assert await jobs.prune(steps) == 1
    assert ran == ["outbox", "staging"]
    assert "prune.step_failed step=outbox error=ConnectionError" in caplog.text
    assert "detail-marker" not in caplog.text


@pytest.mark.parametrize(
    ("outbox", "staging", "status"),
    [
        (True, True, 0),
        (True, False, 1),  # a skipped manifest or staging past its deadline
        (WindowClosedError("closing"), WindowClosedError("closing"), 0),
        (True, RuntimeError(), 1),
    ],
)
async def test_the_prune_status_reports_any_step_that_did_not_finish(
    outbox: bool | Exception, staging: bool | Exception, status: int
) -> None:
    ran: list[str] = []
    steps = [_step(ran, "outbox", outbox), _step(ran, "staging", staging)]
    assert await jobs.prune(steps) == status
    assert ran == ["outbox", "staging"]


def test_cases_arguments_are_parsed_and_chaining_can_be_switched_off() -> None:
    args = jobs.parse_args(["cases", "--tenant", TENANT])
    assert (args.command, args.tenant, args.no_cases) == ("cases", UUID(TENANT), False)
    assert jobs.parse_args(["detect", "--tenant", TENANT, "--no-cases"]).no_cases is True
    assert jobs.parse_args([*_ingest(), "--no-cases"]).no_cases is True


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("SEALED", 0),
        ("ALREADY_BUILT", 0),
        ("BUILD_IN_PROGRESS", 0),
        ("WINDOW_CLOSED", 0),
        ("PLAN_STALE", 1),
        ("SOURCE_CHANGED", 1),
        ("CAP_EXCEEDED", 1),
        ("INVARIANT_FAILED", 1),
        ("COMMIT_UNKNOWN", 1),
        ("MAINTENANCE_REQUIRED", 3),
    ],
)
def test_a_case_build_sets_the_exit_status(outcome: str, status: int) -> None:
    from spa.app.cases import BuildOutcome, BuildResult

    result = BuildResult(BuildOutcome(outcome))
    assert jobs.built(result, UUID(TENANT)) == status


def test_a_maintenance_refusal_exits_3_at_every_stage() -> None:
    from spa.app.duplicates import DetectResult
    from spa.app.duplicates import Outcome as Detection
    from spa.app.normalize import NormalizeResult
    from spa.app.normalize import Outcome as Normalization
    from spa.app.suppliers import Outcome as Resolution
    from spa.app.suppliers import ResolveResult

    manifest, tenant = UUID(TENANT), UUID(TENANT)
    assert jobs._status(NormalizeResult(manifest, Normalization.MAINTENANCE_REQUIRED)) == 3
    assert jobs._resolved(ResolveResult(manifest, Resolution.MAINTENANCE_REQUIRED), tenant) == 3
    assert jobs._detected(DetectResult(manifest, Detection.MAINTENANCE_REQUIRED), tenant) == 3
    assert jobs.MAINTENANCE_EXIT == 3


@pytest.mark.parametrize("refused_by", ["resolution", "chained detection"])
async def test_the_resolution_backlog_stops_at_a_maintenance_refusal(refused_by: str) -> None:
    # Whichever step refused, the next version would probe the same relations: no later
    # version starts, and earlier failures stay reported.
    first, second, third = (UUID(int=n) for n in (1, 2, 3))
    seen: list[UUID] = []

    async def step(manifest_id: UUID) -> int:
        seen.append(manifest_id)
        return {first: 1, second: 3}[manifest_id]

    assert await jobs.resolve_each([first, second, third], step) == 3
    assert seen == [first, second]


async def test_no_case_build_follows_a_maintenance_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[object] = []

    @contextlib.asynccontextmanager
    async def engine(*args: object, **kwargs: object) -> AsyncIterator[object]:
        yield object()

    class Builder:
        def __init__(self, *args: object) -> None:
            return None

        async def run(self, tenant_id: UUID) -> object:
            built.append(tenant_id)
            raise AssertionError("no build after a refusal")

    async def refused(*args: object) -> int:
        return 3

    async def identity(*args: object) -> None:
        return None

    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql+asyncpg://spa_worker@localhost/spa")
    monkeypatch.setenv("SPA_WINDOW_STATE", "local-open")
    monkeypatch.setattr(jobs, "identity_engine", engine)
    monkeypatch.setattr(jobs, "require_identity", identity)
    monkeypatch.setattr(jobs, "_detecting_job", refused)
    monkeypatch.setattr(jobs, "CaseBuilder", Builder)
    args = jobs.parse_args(["detect", "--tenant", TENANT])
    assert await jobs._database_job(args) == 3
    assert built == []


@pytest.mark.parametrize(("source", "admission"), [("database", "normal"), ("local-open", None)])
async def test_a_database_job_admits_through_the_database_window_only_when_configured(
    monkeypatch: pytest.MonkeyPatch, source: str, admission: str | None
) -> None:
    seen: dict[str, Any] = {}

    @contextlib.asynccontextmanager
    async def engine(*args: object, **kwargs: Any) -> AsyncIterator[object]:
        seen.update(kwargs)
        yield object()

    async def identity(*args: object) -> None:
        return None

    async def refused(*args: object) -> int:
        return 3

    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql+asyncpg://spa_worker@localhost/spa")
    monkeypatch.setenv("SPA_WINDOW_STATE", source)
    monkeypatch.setattr(jobs, "identity_engine", engine)
    monkeypatch.setattr(jobs, "require_identity", identity)
    monkeypatch.setattr(jobs, "_detecting_job", refused)
    args = jobs.parse_args(["detect", "--tenant", TENANT, "--no-cases"])
    assert await jobs._database_job(args) == 3
    assert seen["admission"] == admission


def test_synthetic_ingest_takes_its_sizes() -> None:
    sized = ["ingest", "synthetic", "--tenant", TENANT, "--period", "2026-09"]
    args = jobs.parse_args([*sized, "--records", "500", "--pairs", "4", "--boundary", "3"])
    source = jobs.ingest_source(args)
    assert source.spec.adapter_version == "leeds-synthetic/1"
    assert (
        len(__import__("asyncio").run(source.fetch(date(2026, 9, 1), None)).body.splitlines())
        == 501
    )
    leeds = jobs.ingest_source(jobs.parse_args(_ingest()))
    assert leeds.spec.adapter_version == "leeds/1"


@pytest.mark.parametrize("size", ["--records", "--pairs", "--boundary"])
def test_sizes_are_for_the_synthetic_source_only(size: str) -> None:
    with pytest.raises(SystemExit):
        jobs.parse_args([*_ingest(), size, "5"])


# --- campaign: the hosted run's fixed sequence, as the worker ---------------------------------


def _record_campaign(monkeypatch: pytest.MonkeyPatch, fail: str | None = None) -> list[Any]:
    calls: list[Any] = []

    async def ingest(args: Any, engine: Any, gate: Any) -> int:
        calls.append(("ingest", args.tenant, args.period, args.records))
        return 1 if fail == f"{args.tenant}:{args.period:%Y-%m}" else 0

    async def detect(args: Any, detector: Any, store: Any) -> int:
        calls.append(("detect", args.tenant, args.from_period))
        return 0

    async def build(tenant: Any, engine: Any, gate: Any) -> int:
        calls.append(("cases", tenant))
        return 0

    monkeypatch.setattr(jobs, "_detecting_job", ingest)
    monkeypatch.setattr(jobs, "_detect", detect)
    monkeypatch.setattr(jobs, "_build", build)
    return calls


def test_the_campaign_runs_both_tenants_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_campaign(monkeypatch)
    assert __import__("asyncio").run(jobs.campaign(cast(Any, None), cast(Any, None))) == 0
    a, b = jobs.CAMPAIGN_TENANTS
    months = [date(2026, m, 1) for m in range(2, 9)]
    for tenant, sized in ((a, 19_043), (b, 200)):
        mine = [c for c in calls if c[1] == tenant]
        ingests = [c for c in mine if c[0] == "ingest"]
        assert [c[2] for c in ingests[:1]] == [months[0]]
        assert {c[2] for c in ingests[1:3]} == set(
            months[1:3]
        )  # the overlapping pair, concurrently
        assert [c[2] for c in ingests[3:]] == months[3:]
        assert [c[3] for c in ingests if c[2] in months[1:3]] == [sized, sized]
        assert mine[-2:] == [("detect", tenant, months[0]), ("cases", tenant)]


def test_a_failed_step_fails_the_campaign_but_the_rest_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, _ = jobs.CAMPAIGN_TENANTS
    calls = _record_campaign(monkeypatch, fail=f"{a}:2026-03")
    assert __import__("asyncio").run(jobs.campaign(cast(Any, None), cast(Any, None))) == 1
    assert ("cases", jobs.CAMPAIGN_TENANTS[1]) in calls


def test_the_campaign_runs_as_the_worker_and_takes_no_options() -> None:
    assert jobs.parse_args(["campaign"]).command == "campaign"
    with pytest.raises(SystemExit):
        jobs.parse_args(["campaign", "--tenant", TENANT])
