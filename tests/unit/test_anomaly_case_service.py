"""The anomaly decision unit of work, against fakes (SPA-16)."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest

from spa.app.anomaly_cases import (
    AnomalyCaseService,
    AnomalyDetail,
    AnomalySummary,
    LockedAnomaly,
    decode_cursor,
    encode_cursor,
    request_digest,
)
from spa.app.authz import HumanIdentity, Principal, Role
from spa.app.cases import StoredDecision
from spa.app.errors import (
    EvidenceNotCurrentError,
    IdempotencyConflictError,
    InvalidRequestError,
    NotDecidableError,
    StepUpRequiredError,
    VersionConflictError,
)
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.domain.anomaly_cases import Decision

CASE = UUID(int=7)
HEAD = UUID(int=9)
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
PERSON = HumanIdentity(oid=UUID(int=1), tid=UUID(int=2), sid="sid")


def summary(status: str = "REVIEW_REQUIRED", version: int = 1) -> AnomalySummary:
    return AnomalySummary(
        CASE, UUID(int=3), "leeds-spending", date(2026, 9, 1), date(2026, 9, 15), "Acme Ltd",
        status, "HIGH", ("POST_DISSOLUTION",), "6000.00", "6000.00", False, True, version,
    )  # fmt: skip


@dataclass
class FakeTx:
    calls: list[str] = field(default_factory=list)
    stored: StoredDecision | None = None
    now_value: datetime = NOW
    status: str = "REVIEW_REQUIRED"
    current: bool = True
    moved: list[tuple[str, int]] = field(default_factory=list)
    audited: list[tuple[str, str]] = field(default_factory=list)
    inserted: list[dict[str, object]] = field(default_factory=list)

    async def lock_case(self, case_id: UUID) -> LockedAnomaly:
        self.calls.append("lock_case")
        return LockedAnomaly(case_id, self.status, 1, HEAD, "d" * 64)

    async def now(self) -> datetime:
        self.calls.append("now")
        return self.now_value

    async def find_decision(self, *args: Any) -> StoredDecision | None:
        self.calls.append("find_decision")
        return self.stored

    async def head_current(self, head_run_id: UUID) -> bool:
        self.calls.append("head_current")
        return self.current

    async def insert_decision(self, row: dict[str, object]) -> None:
        self.calls.append("insert_decision")
        self.inserted.append(row)

    async def transition(self, case_id: UUID, status: str, expected_version: int) -> int:
        self.calls.append("transition")
        self.moved.append((status, expected_version))
        return 1

    async def audit(self, *args: Any, **kwargs: Any) -> None:
        self.calls.append("audit")
        self.audited.append((str(args[2]), kwargs.get("outcome", "SUCCEEDED")))

    async def detail(self, case_id: UUID) -> AnomalyDetail:
        return AnomalyDetail(summary(), HEAD, "NONE", None, (), ())

    async def decision(self, decision_id: UUID) -> tuple[str, bool]:
        return ("NO_ISSUE", True)

    async def list_cases(self, *args: Any) -> list[AnomalySummary]:
        return [summary(), summary()]

    async def gap_counts(self) -> dict[str, int]:
        return {"UNUSUAL_AMOUNT.HISTORY_GAP": 3}


@dataclass
class FakeAuthorized:
    principal: Principal
    now: datetime
    transaction: Any


class FakeIdentity:
    def __init__(self, tx: FakeTx, roles: frozenset[Role]) -> None:
        self.tx = tx
        pseudonym = "s1:" + "A" * 43
        self.principal = Principal(PERSON, pseudonym, UUID(int=5), roles, step_up_at=NOW)

    @asynccontextmanager
    async def authorize(self, *args: Any) -> AsyncIterator[FakeAuthorized]:
        self.tx.calls.append("authorize")

        class Wrapped:
            def anomalies(_self) -> FakeTx:  # noqa: N805
                return self.tx

        yield FakeAuthorized(self.principal, NOW, Wrapped())


def service(tx: FakeTx, roles: frozenset[Role] = frozenset({Role.ASSURANCE_ANALYST})) -> Any:
    identity = FakeIdentity(tx, roles)
    return AnomalyCaseService(identity, Gate(LocalOpenWindow(), RunMode.NORMAL))  # type: ignore[arg-type]


async def decide(tx: FakeTx, decision: Decision = Decision.NO_ISSUE, version: int = 1) -> Any:
    return await service(tx).decide("t", None, CASE, decision, version, uuid4())


async def test_the_decision_locks_checks_freshness_key_currency_then_writes_and_audits() -> None:
    tx = FakeTx()
    result = await decide(tx)
    assert tx.calls == [
        "authorize", "lock_case", "now", "find_decision", "head_current", "insert_decision",
        "transition", "audit",
    ]  # fmt: skip
    assert result.replayed is False
    assert tx.moved == [("DISMISSED_BY_HUMAN", 1)]
    assert tx.audited == [("case.decided", "SUCCEEDED")]
    [row] = tx.inserted
    assert (row["v"], row["r"], row["dg"]) == (1, HEAD, "d" * 64)


async def test_a_budget_holder_query_keeps_the_status_and_moves_the_version() -> None:
    tx = FakeTx()
    await decide(tx, Decision.BUDGET_HOLDER_QUERY)
    assert tx.moved == [("REVIEW_REQUIRED", 1)]
    assert tx.audited == [("case.queried", "SUCCEEDED")]


@pytest.mark.parametrize(
    ("tx", "version", "error"),
    [
        (FakeTx(current=False), 1, EvidenceNotCurrentError),
        (FakeTx(status="DISMISSED_BY_HUMAN"), 1, NotDecidableError),
        (FakeTx(), 2, VersionConflictError),
    ],
)
async def test_a_refused_decision_writes_nothing_and_is_audited(
    tx: FakeTx, version: int, error: type[Exception]
) -> None:
    with pytest.raises(error):
        await decide(tx, version=version)
    assert tx.inserted == [] and tx.moved == []
    assert tx.audited == [("case.decision_refused", "REFUSED")]


async def test_freshness_is_checked_after_the_lock_against_the_database_clock() -> None:
    tx = FakeTx(now_value=NOW + timedelta(minutes=16))
    with pytest.raises(StepUpRequiredError):
        await decide(tx)
    assert tx.inserted == []


async def test_a_matching_replay_comes_first_and_a_reused_key_conflicts() -> None:
    digest = request_digest(CASE, "NO_ISSUE", 1)
    tx = FakeTx(stored=StoredDecision(UUID(int=11), CASE, digest), current=False)
    result = await decide(tx)
    assert result.replayed and "head_current" not in tx.calls
    other = FakeTx(stored=StoredDecision(UUID(int=11), CASE, "0" * 64))
    with pytest.raises(IdempotencyConflictError):
        await decide(other)


async def test_an_auditor_has_no_case_access() -> None:
    from spa.app.errors import ForbiddenError

    with pytest.raises(ForbiddenError):
        await service(FakeTx(), frozenset({Role.AUDITOR})).detail("t", None, CASE)


async def test_a_page_has_a_cursor_that_round_trips() -> None:
    page = await service(FakeTx()).list_cases("t", None, None, None, None, None, 1)
    assert len(page.items) == 1 and page.next_cursor is not None
    assert decode_cursor(page.next_cursor) == (0, "6000.00", str(CASE))
    assert decode_cursor(encode_cursor(summary())) == (0, "6000.00", str(CASE))


async def test_a_page_carries_the_gap_counts_of_the_latest_runs() -> None:
    page = await service(FakeTx()).list_cases("t", None, None, None, None, None, 1)
    assert page.gaps == {"UNUSUAL_AMOUNT.HISTORY_GAP": 3}


@pytest.mark.parametrize("cursor", ["", "e30", "WyIwIiwiMSJd", "WyI5IiwiMSIsIngiXQ"])
async def test_a_malformed_cursor_kind_or_limit_is_a_client_error(cursor: str) -> None:
    with pytest.raises(InvalidRequestError):
        decode_cursor(cursor)
    with pytest.raises(InvalidRequestError):
        await service(FakeTx()).list_cases("t", None, None, "DUPLICATE", None, None, 10)
    with pytest.raises(InvalidRequestError):
        await service(FakeTx()).list_cases("t", None, None, None, None, None, 101)


def _cursor(*values: str) -> str:
    import base64
    import json

    raw = json.dumps(list(values), separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


_NOT_AMOUNTS = ["1E+9", "1e3", "100", "100.0", "100.000", "+100.00", "0x10",
                "1" * 13 + ".00", " 100.00", "Infinity", "NaN"]  # fmt: skip


@pytest.mark.parametrize("amount", _NOT_AMOUNTS)
def test_a_cursor_amount_must_be_a_payment_amount(amount: str) -> None:
    # Checked as text before any Decimal is built, so no exponent ever expands.
    with pytest.raises(InvalidRequestError):
        decode_cursor(_cursor("0", amount, str(CASE)))


@pytest.mark.parametrize("amount", ["-300.00", "0.01", "999999999999.99", "-999999999999.99"])
def test_a_signed_payment_amount_round_trips_in_a_cursor(amount: str) -> None:
    assert decode_cursor(_cursor("1", amount, str(CASE))) == (1, amount, str(CASE))


def test_the_api_decision_codes_are_the_domain_codes() -> None:
    from typing import get_args

    from spa.api.anomalies import DecisionCode

    assert set(get_args(DecisionCode)) == {d.value for d in Decision}


@pytest.mark.parametrize("gross", ["1000000000000.00", "99999999999999999.99", "0.00"])
def test_the_post_dissolution_total_accepts_the_stored_aggregate_range(gross: str) -> None:
    # Two 500000000000.00 payments sum past a single payment's 12 integer digits.
    from spa.api.cases import PostDissolutionView

    view = PostDissolutionView(gross_value=gross, payments=2, credit_unresolved=0, current=True)
    assert view.gross_value == gross


@pytest.mark.parametrize("gross", ["100000000000000000.00", "-1.00", "1.0", "1e3"])
def test_the_post_dissolution_total_refuses_values_outside_it(gross: str) -> None:
    from pydantic import ValidationError

    from spa.api.cases import PostDissolutionView

    with pytest.raises(ValidationError):
        PostDissolutionView(gross_value=gross, payments=2, credit_unresolved=0, current=True)
