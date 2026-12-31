"""The jobs entry point: its arguments, its settings, and what a scheduler sees."""

import asyncio
import contextlib
from collections import Counter
from collections.abc import AsyncIterator
from datetime import date
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy.exc import DBAPIError

from spa import jobs
from spa.adapters.councils.synthetic import INSTRUCTION_LABEL
from spa.app.ingest import Download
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


def test_a_database_error_logs_its_sqlstate_and_where_it_was_raised(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _quiet(monkeypatch)

    class _DriverError(Exception):
        sqlstate = "55P03"

    async def broken(args: object) -> int:
        raise DBAPIError("SELECT detail-marker-9c1e", None, _DriverError("detail-marker-9c1e"))

    monkeypatch.setattr(jobs, "_run", broken)
    assert jobs.main(["prune"]) == 1
    # Where: the innermost frame in the app's own code (here the entry point itself).
    assert (
        "outbox.job_failed command=prune error=DBAPIError sqlstate=55P03 where=spa.jobs:main"
        in caplog.text
    )
    assert "detail-marker-9c1e" not in caplog.text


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
        ["consume", "--once", "--drain"],  # one or the other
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
    month = asyncio.run(source.fetch(date(2026, 9, 1), None))
    assert isinstance(month, Download) and len(month.body.splitlines()) == 501
    leeds = jobs.ingest_source(jobs.parse_args(_ingest()))
    assert leeds.spec.adapter_version == "leeds/1"


@pytest.mark.parametrize("size", ["--records", "--pairs", "--boundary"])
def test_sizes_are_for_the_synthetic_source_only(size: str) -> None:
    with pytest.raises(SystemExit):
        jobs.parse_args([*_ingest(), size, "5"])


# --- campaign: the hosted run's fixed sequence, as the worker ---------------------------------


class _History:
    def __init__(self, foreign: set[Any]) -> None:
        self._foreign = foreign

    async def provenance(self, tenant: Any, adapter: str) -> int:
        return 1 if tenant in self._foreign else 0


def _record_campaign(
    monkeypatch: pytest.MonkeyPatch,
    results: dict[str, int] | None = None,
    foreign: set[Any] | None = None,
) -> list[Any]:
    calls: list[Any] = []
    outcome = results or {}
    monkeypatch.setattr(jobs, "PostgresCampaignStore", lambda engine: _History(foreign or set()))

    def step(name: str) -> Any:
        async def recorded(*args: Any, **kwargs: Any) -> int:
            call = (
                (name, *args[:2], kwargs.get("detect", True))
                if name == "month"
                else (name, args[0])
            )
            calls.append(call)
            return outcome.get(f"{name}:{args[0]}:{args[1] if name == 'month' else ''}", 0)

        return recorded

    for name, attr in (("month", "_run_month"), ("m2", "_m2"), ("redetect", "_redetect"),
                       ("cases", "_build"), ("verify", "_verify")):  # fmt: skip
        monkeypatch.setattr(jobs, attr, step(name))
    return calls


def _campaign() -> int:
    return asyncio.run(jobs.campaign(cast(Any, None), cast(Any, None)))


def test_the_campaign_runs_both_tenants_in_order(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _record_campaign(monkeypatch)
    assert _campaign() == 0
    feb, mar, apr, *after = jobs.CAMPAIGN_MONTHS
    first = jobs.CAMPAIGN_TENANTS[0]
    for tenant in jobs.CAMPAIGN_TENANTS:
        mine = [c for c in calls if c[1] == tenant]
        assert mine == [
            ("month", tenant, feb, True),
            ("month", tenant, mar, False),  # staged, normalized and resolved; detected in M2
            ("month", tenant, apr, False),
            ("m2", tenant),
            *[("month", tenant, period, True) for period in after],
            # The first tenant alone gets the labelled month, detected in its own step.
            *([("month", tenant, jobs.E3_PERIOD, True)] if tenant == first else []),
            ("redetect", tenant),
            ("cases", tenant),
            ("verify", tenant),
        ]


def test_the_expected_results_are_the_planted_ones() -> None:
    assert jobs.expected(jobs._LEEDS) == (39_086, 160)
    assert jobs.expected(jobs._SMALL) == (1_400, 53)
    a, b = jobs.planted(jobs._LEEDS), jobs.planted(jobs._SMALL)
    assert (a.total(), b.total(), max(a.values()), max(b.values())) == (160, 53, 1, 1)
    # March's 3rd pairs with only as many of February's 28th as February planted.
    assert "Synthetic Boundary 202602 002 Ltd" in a and "Synthetic Boundary 202602 003 Ltd" not in a
    assert "Synthetic Boundary 202603 019 Ltd" in a and "Synthetic Planted 202604 049 Ltd" in a


def test_the_first_tenant_also_expects_the_labelled_pair() -> None:
    assert jobs.expected(jobs._LEEDS, labelled=True) == (39_286, 161)
    labelled = jobs.planted(jobs._LEEDS, labelled=True)
    assert labelled - jobs.planted(jobs._LEEDS) == Counter({INSTRUCTION_LABEL: 1})
    assert date(2025, 1, 1) == jobs.E3_PERIOD
    assert jobs.E3_PERIOD not in jobs.CAMPAIGN_MONTHS


def test_the_labelled_month_reaches_the_source() -> None:
    args = jobs._synthetic(jobs.CAMPAIGN_TENANTS[0], jobs.E3_PERIOD, jobs._E3)
    month = asyncio.run(jobs.ingest_source(args).fetch(jobs.E3_PERIOD, None))
    assert isinstance(month, Download) and len(month.body.splitlines()) == 201
    assert month.body.count(INSTRUCTION_LABEL.encode("cp1252")) == 2
    plain = jobs._synthetic(jobs.CAMPAIGN_TENANTS[0], jobs.E3_PERIOD, jobs._SMALL)
    body = asyncio.run(jobs.ingest_source(plain).fetch(jobs.E3_PERIOD, None))
    assert isinstance(body, Download) and INSTRUCTION_LABEL.encode("cp1252") not in body.body


def test_a_tenant_with_other_history_is_refused_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = jobs.CAMPAIGN_TENANTS
    calls = _record_campaign(monkeypatch, foreign={a})
    assert _campaign() == 1
    assert not any(c[1] == a for c in calls)
    assert ("verify", b) in calls


def test_a_failed_step_fails_the_campaign_but_the_rest_still_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = jobs.CAMPAIGN_TENANTS
    calls = _record_campaign(monkeypatch, {f"verify:{a}:": 1})
    assert _campaign() == 1
    assert ("verify", b) in calls


def test_maintenance_stops_every_later_write_with_exit_3(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = jobs.CAMPAIGN_TENANTS
    calls = _record_campaign(monkeypatch, {f"month:{a}:{jobs.CAMPAIGN_MONTHS[1]}": 3})
    assert _campaign() == jobs.MAINTENANCE_EXIT
    assert calls[-1] == ("month", a, jobs.CAMPAIGN_MONTHS[1], False)
    assert not any(c[1] == b for c in calls)


class _Manifests:
    def __init__(self, foreign: int) -> None:
        self._foreign = foreign

    async def foreign(self, tenant: Any, period: Any, adapter: str) -> int:
        assert adapter == "leeds-synthetic/1"
        return self._foreign


@pytest.mark.parametrize(
    ("source", "tenant", "foreign", "refusal"),
    [
        ("synthetic", TENANT, 0, "synthetic_outside_campaign_tenants"),
        ("leeds", jobs.CAMPAIGN_TENANTS[0], 0, "campaign_tenant_is_synthetic_only"),
        ("synthetic", jobs.CAMPAIGN_TENANTS[1], 1, "other_adapter_version_present"),
        ("synthetic", jobs.CAMPAIGN_TENANTS[0], 0, None),
        ("leeds", TENANT, 0, None),
    ],
)
def test_synthetic_data_stays_in_the_campaign_tenants(
    monkeypatch: pytest.MonkeyPatch, source: str, tenant: Any, foreign: int, refusal: str | None
) -> None:
    monkeypatch.setattr(jobs, "PostgresCampaignStore", lambda engine: _Manifests(foreign))
    args = jobs.parse_args(["ingest", source, "--tenant", str(tenant), "--period", "2026-09"])
    found = asyncio.run(jobs._synthetic_boundary(args, cast(Any, None)))
    assert found == refusal


def test_the_campaign_runs_as_the_worker_and_takes_no_options() -> None:
    assert jobs.parse_args(["campaign"]).command == "campaign"
    with pytest.raises(SystemExit):
        jobs.parse_args(["campaign", "--tenant", TENANT])


def test_consume_drains_on_request() -> None:
    assert jobs.parse_args(["consume", "--drain"]).drain is True
    assert jobs.parse_args(["consume"]).drain is False


# --- Anomalies ------------------------------------------------------------------------


def test_anomalies_needs_a_tenant() -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(["anomalies"])
    assert caught.value.code == 2
    args = jobs.parse_args(["anomalies", "--tenant", TENANT])
    assert (args.command, args.tenant, args.manifest, args.limit) == (
        "anomalies", UUID(TENANT), None, 24,
    )  # fmt: skip


@pytest.mark.parametrize(
    "argv",
    [
        ["anomalies", "--tenant", TENANT, "--manifest", TENANT, "--limit", "3"],
        ["anomalies", "--tenant", TENANT, "--limit", "0"],
        ["anomalies", "--tenant", TENANT, "--limit", "101"],
        ["anomalies", "--tenant", TENANT, "--from-period", "2026-09"],
        ["anomalies", "leeds", "--tenant", TENANT],
    ],
)
def test_anomalies_takes_a_manifest_or_a_limit_not_both(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(argv)
    assert caught.value.code == 2
    one = jobs.parse_args(["anomalies", "--tenant", TENANT, "--manifest", TENANT])
    assert one.manifest == UUID(TENANT)
    assert jobs.parse_args(["anomalies", "--tenant", TENANT, "--limit", "100"]).limit == 100


@pytest.mark.parametrize(
    "argv",
    [["prune", "--no-anomalies"], ["consume", "--no-anomalies"],
     ["anomalies", "--tenant", TENANT, "--no-anomalies"]],
)  # fmt: skip
def test_no_anomalies_is_refused_for_other_commands(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(argv)
    assert caught.value.code == 2
    for accepted in (_ingest(), ["detect", "--tenant", TENANT], ["cases", "--tenant", TENANT],
                     ["resolve", "--tenant", TENANT],
                     ["normalize", "--tenant", TENANT, "--manifest", TENANT]):  # fmt: skip
        assert jobs.parse_args([*accepted, "--no-anomalies"]).no_anomalies is True


@pytest.mark.parametrize(
    ("argv", "ran"),
    [
        (["detect", "--tenant", TENANT], ["cases", "anomalies"]),
        (["cases", "--tenant", TENANT], ["cases", "anomalies"]),
        (["detect", "--tenant", TENANT, "--no-anomalies"], ["cases"]),
        (["cases", "--tenant", TENANT, "--no-anomalies"], ["cases"]),
        (["detect", "--tenant", TENANT, "--no-cases"], []),
        (["anomalies", "--tenant", TENANT], ["anomalies"]),
    ],
)
async def test_the_chain_runs_anomalies_after_cases_and_skips_them_with_no_anomalies(
    monkeypatch: pytest.MonkeyPatch, argv: list[str], ran: list[str]
) -> None:
    from spa.app.anomalies import AnomalyResult
    from spa.app.anomalies import Outcome as Anomaly
    from spa.app.cases import BuildOutcome, BuildResult

    seen: list[str] = []

    @contextlib.asynccontextmanager
    async def engine(*args: object, **kwargs: object) -> AsyncIterator[object]:
        yield object()

    class Builder:
        def __init__(self, *args: object) -> None:
            return None

        async def run(self, tenant_id: UUID) -> BuildResult:
            seen.append("cases")
            return BuildResult(BuildOutcome.SEALED)

    class Runner:
        def __init__(self, *args: object) -> None:
            return None

        async def backlog(self, tenant_id: UUID, limit: int) -> list[AnomalyResult]:
            seen.append("anomalies")
            return [AnomalyResult(UUID(int=1), Anomaly.EVALUATED)]

    async def detected(*args: object) -> int:
        return 0

    async def identity(*args: object) -> None:
        return None

    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql+asyncpg://spa_worker@localhost/spa")
    monkeypatch.setenv("SPA_WINDOW_STATE", "local-open")
    monkeypatch.setattr(jobs, "identity_engine", engine)
    monkeypatch.setattr(jobs, "require_identity", identity)
    monkeypatch.setattr(jobs, "_detecting_job", detected)
    monkeypatch.setattr(jobs, "CaseBuilder", Builder)
    monkeypatch.setattr(jobs, "AnomalyRunner", Runner)
    monkeypatch.setattr(jobs, "PostgresAnomalyStore", lambda engine: object())
    assert await jobs._database_job(jobs.parse_args(argv)) == 0
    assert seen == ran


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        ("EVALUATED", 0),
        ("ALREADY_CURRENT", 0),
        ("WINDOW_CLOSED", 0),
        ("NOT_READY", 2),
        ("NOT_FOUND", 2),
        ("STALE_PINS", 2),
        ("RULE_NOT_FROZEN", 2),
        ("TENANT_INACTIVE", 2),
        ("MAINTENANCE_REQUIRED", 3),
        ("FAILED", 1),
    ],
)
def test_a_refused_anomaly_run_exits_2(outcome: str, status: int) -> None:
    from spa.app.anomalies import AnomalyResult
    from spa.app.anomalies import Outcome as Anomaly

    counts = {"flags": 1, "UNUSUAL_AMOUNT.FLAGGED": 1}
    result = AnomalyResult(UUID(TENANT), Anomaly(outcome), None, counts)
    assert jobs.anomalies_status([result], UUID(TENANT)) == status
    assert jobs.anomalies_status([], UUID(TENANT)) == 0
