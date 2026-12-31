"""Anomaly cases: one per flagged payment, its case exposure and lifecycle (SPA-16).

A run for one target (source, month) plans changes only to cases whose payment is in
that target. The evidence digest decides whether a flagged payment's case keeps its
version (the head run moves) or gets a new one.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup

CASE_TYPE: Final = "ANOMALY"
_UNRESOLVED: Final = frozenset(
    {dup.Reversal.CONTESTED, dup.Reversal.AMBIGUOUS_CREDIT, dup.Reversal.INCOMPLETE}
)
_RANK: Final = {dup.Severity.LOW: 0, dup.Severity.MEDIUM: 1, dup.Severity.HIGH: 2}
_ZERO: Final = Decimal("0.00")


class CaseStatus(StrEnum):
    """An anomaly case's review status."""

    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    CONFIRMED_BY_HUMAN = "CONFIRMED_BY_HUMAN"
    DISMISSED_BY_HUMAN = "DISMISSED_BY_HUMAN"
    SUPERSEDED = "SUPERSEDED"


class Decision(StrEnum):
    """A reviewer's decision code."""

    NO_ISSUE = "NO_ISSUE"
    CREDIT_CLEARED = "CREDIT_CLEARED"
    RECOVERY_REQUESTED = "RECOVERY_REQUESTED"
    BUDGET_HOLDER_QUERY = "BUDGET_HOLDER_QUERY"


DECISION_STATUS: Final[dict[Decision, CaseStatus | None]] = {
    Decision.NO_ISSUE: CaseStatus.DISMISSED_BY_HUMAN,
    Decision.CREDIT_CLEARED: CaseStatus.DISMISSED_BY_HUMAN,
    Decision.RECOVERY_REQUESTED: CaseStatus.CONFIRMED_BY_HUMAN,
    Decision.BUDGET_HOLDER_QUERY: None,
}
"""The status a decision moves the case to; None: non-final, status unchanged. A
confirmation is a workflow decision: nothing is recovered or sent automatically."""


class Change(StrEnum):
    """What a run does to one case."""

    NEW = "NEW"
    MOVE_HEAD = "MOVE_HEAD"
    NEW_VERSION = "NEW_VERSION"
    REOPEN = "REOPEN"
    SUPERSEDE = "SUPERSEDE"


@dataclass(frozen=True, slots=True)
class CaseContent:
    """A flagged payment's case content in one run.

    Attributes:
        payment (UUID): The payment.
        source (str): Its source.
        period (date): Its publication month.
        kinds (tuple[Kind, ...]): Its flags, in kind order.
        severity (dup.Severity): The highest of its flags.
        amount (Decimal): The gross payment amount.
        reversal (dup.Reversal | None): Its reversal status; None for a credit.
        credit_id (UUID | None): The matched credit, if any.
        exposure (Decimal | None): Case exposure; None means no exposure measure.
        credit_unresolved (bool): A credit may reverse it but couldn't be settled.
        digest (str): SHA-256 over its evidence.
    """

    payment: UUID
    source: str
    period: date
    kinds: tuple[anom.Kind, ...]
    severity: dup.Severity
    amount: Decimal
    reversal: dup.Reversal | None
    credit_id: UUID | None
    exposure: Decimal | None
    credit_unresolved: bool
    digest: str


@dataclass(frozen=True, slots=True)
class ExistingCase:
    """A stored case, as a run sees it.

    Attributes:
        id (UUID): The case.
        payment (UUID): Its payment.
        source (str): Its source.
        period (date): Its payment's publication month.
        status (CaseStatus): Its status.
        version (int): Its version.
        digest (str): The digest of its current version.
    """

    id: UUID
    payment: UUID
    source: str
    period: date
    status: CaseStatus
    version: int
    digest: str


def _sha(fields: Iterable[str | None]) -> str:
    return hashlib.sha256(b"".join(dup.field_bytes(v) for v in fields)).hexdigest()


def case_key(tenant_id: UUID, payment_id: UUID) -> str:
    """Return the deterministic case key.

    Args:
        tenant_id (UUID): The tenant.
        payment_id (UUID): The payment.

    Returns:
        str: SHA-256, hex.
    """
    return _sha([str(tenant_id), CASE_TYPE, str(payment_id)])


def _opt(value: object | None) -> str | None:
    return None if value is None else str(value)


def _company_fields(evidence: anom.CompanyEvidence | None) -> list[str | None]:
    if evidence is None or not isinstance(evidence, anom.CompanyFact):
        return [_opt(evidence)]
    e = evidence
    return [
        e.number, _opt(e.incorporated_on), _opt(e.dissolved_on), e.status,
        e.checked_at.isoformat(), e.method, str(e.link_version), str(e.check_id),
    ]  # fmt: skip


def contents(
    evaluation: anom.Evaluation,
    reversals: Mapping[UUID, tuple[dup.Reversal, UUID | None]],
    companies: Mapping[UUID, anom.CompanyEvidence],
    *,
    source: str,
) -> dict[UUID, CaseContent]:
    """Return one case content per flagged payment.

    Args:
        evaluation (anom.Evaluation): The run's evaluation.
        reversals (Mapping): Reversal status and matched credit per flagged positive.
        companies (Mapping): Company evidence per company-form supplier.
        source (str): The target's source.

    Returns:
        dict[UUID, CaseContent]: By payment, in canonical row order.

    Raises:
        KeyError: A dissolution flag has no reversal status.
    """
    rule = [anom.RULE_VERSION, anom.fingerprint()]
    rows: dict[UUID, dup.Row] = {}
    kinds: dict[UUID, list[anom.Flag]] = {}
    for f in evaluation.flags:
        rows[f.payment.id] = f.payment
        kinds.setdefault(f.payment.id, []).append(f)
    out: dict[UUID, CaseContent] = {}
    for payment, flags in kinds.items():
        row = rows[payment]
        flagged = tuple(f.kind for f in flags)
        reversal, credit = reversals.get(payment, (None, None))
        exposure: Decimal | None = None
        unresolved = False
        if anom.Kind.POST_DISSOLUTION in flagged:
            reversal, credit = reversals[payment]
            exposure = _ZERO if reversal is dup.Reversal.MATCHED else row.amount
            unresolved = reversal in _UNRESOLVED
        fields: list[str | None] = [*rule, str(payment)]
        for o in evaluation.outcomes[payment]:
            fields += [o.kind.value, o.verdict.value, _opt(o.gap)]
            for name, value in o.evidence:
                fields += [name, value]
        fields += [_opt(reversal), _opt(credit), _opt(exposure), "t" if unresolved else "f"]
        fields += _company_fields(companies.get(row.supplier))
        out[payment] = CaseContent(
            payment=payment,
            source=source,
            period=row.period,
            kinds=flagged,
            severity=max((f.severity for f in flags), key=_RANK.__getitem__),
            amount=row.amount,
            reversal=reversal,
            credit_id=credit,
            exposure=exposure,
            credit_unresolved=unresolved,
            digest=_sha(fields),
        )
    return out


def _change(case: ExistingCase | None, content: CaseContent | None) -> Change | None:
    if content is None:
        return Change.SUPERSEDE if case and case.status is CaseStatus.REVIEW_REQUIRED else None
    if case is None:
        return Change.NEW
    same = case.digest == content.digest
    if case.status is CaseStatus.SUPERSEDED:
        return Change.REOPEN
    if case.status is CaseStatus.REVIEW_REQUIRED:
        return Change.MOVE_HEAD if same else Change.NEW_VERSION
    return Change.MOVE_HEAD if same else Change.REOPEN


def plan_cases(
    target: tuple[str, date],
    flagged: Mapping[UUID, CaseContent],
    existing: Sequence[ExistingCase],
) -> list[tuple[Change, UUID, CaseContent | None]]:
    """Plan a run's case changes for one target (source, month).

    Args:
        target (tuple[str, date]): The run's source and month.
        flagged (Mapping[UUID, CaseContent]): This run's cases, by payment.
        existing (Sequence[ExistingCase]): Stored cases; others' months are ignored.

    Returns:
        list: (change, payment, content) in payment order; content is None to supersede.
    """
    mine = {c.payment: c for c in existing if (c.source, c.period) == target}
    plan: list[tuple[Change, UUID, CaseContent | None]] = []
    for payment in sorted(mine.keys() | flagged.keys(), key=str):
        content = flagged.get(payment)
        change = _change(mine.get(payment), content)
        if change is not None:
            plan.append((change, payment, content))
    return plan
