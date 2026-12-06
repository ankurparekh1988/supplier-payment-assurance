"""Duplicate review cases: grouping, member reversal statuses and potential exposure (FR-6).

A case groups SPA-09's published pairs into one question per underlying exposure. Pairs
connect within a **family** (rules 1-3 one supplier, rule 4 near-alias suppliers); a
suppressed pair connects members but never creates a case or exposure of its own. For a
case of amount ``a`` with ``n`` distinct members, ``m`` of them cancelled by a ``MATCHED``
credit from their own run, the potential exposure is ``(n - 1 - m) * a``: never a
confirmed loss.

Each member's reversal status comes from its own pinned run: the stored row, or, when the
run stored none, the same alignment and coverage rule detection used to decide not to
store it. A missing row is never assumed to be ``NONE``.

Everything here is pure and deterministic.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import (
    Context,
    Decimal,
    DivisionByZero,
    Inexact,
    InvalidOperation,
    Overflow,
)
from enum import StrEnum
from typing import Final
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.money import Money
from spa.domain.states import CaseState
from spa.domain.supplier_names import fingerprint as name_fingerprint

EXPOSURE_LIMIT: Final = Decimal("100000000000000000")
"""|exposure| < 10**17: members per build (<= 40,000) times amounts below £1 trillion."""
_PENNY = Decimal("0.01")
# Explicit context: results never depend on the caller's decimal context, and anything
# inexact or out of range raises instead of rounding.
_CTX = Context(prec=34, traps=[InvalidOperation, Inexact, Overflow, DivisionByZero])


class Family(StrEnum):
    """Which pairs may connect into one case."""

    SAME_SUPPLIER = "SAME_SUPPLIER"
    NEAR_ALIAS = "NEAR_ALIAS"


FAMILY_OF: Final = {
    dup.Rule.SAME_SUPPLIER_REFERENCE: Family.SAME_SUPPLIER,
    dup.Rule.SAME_SUPPLIER_NEAR_REFERENCE: Family.SAME_SUPPLIER,
    dup.Rule.SAME_SUPPLIER_WINDOW: Family.SAME_SUPPLIER,
    dup.Rule.NEAR_ALIAS_WINDOW: Family.NEAR_ALIAS,
}


class MemberReversal(StrEnum):
    """A member payment's reversal status, from its own run (``UNKNOWN``: no run)."""

    MATCHED = "MATCHED"
    CONTESTED = "CONTESTED"
    AMBIGUOUS_CREDIT = "AMBIGUOUS_CREDIT"
    INCOMPLETE = "INCOMPLETE"
    NONE = "NONE"
    UNKNOWN = "UNKNOWN"


class ReversalSource(StrEnum):
    """Where a member's status came from."""

    ROW = "ROW"
    DERIVED = "DERIVED"
    NO_RUN = "NO_RUN"


class IncompleteReason(StrEnum):
    """Why a case can't be decided yet (closed set)."""

    GAP_TARGET = "GAP_TARGET"
    CREDIT_UNRESOLVED = "CREDIT_UNRESOLVED"
    MEMBER_UNTARGETED = "MEMBER_UNTARGETED"
    SCOPE_EDGE = "SCOPE_EDGE"


class Decision(StrEnum):
    """A reviewer's decision code (the requirements' recovery reason codes)."""

    NOT_DUPLICATE = "NOT_DUPLICATE"
    CREDIT_CLEARED = "CREDIT_CLEARED"
    DUPLICATE_RECOVERY_REQUESTED = "DUPLICATE_RECOVERY_REQUESTED"
    BUDGET_HOLDER_QUERY = "BUDGET_HOLDER_QUERY"


DECISION_STATUS: Final[dict[Decision, CaseState | None]] = {
    Decision.NOT_DUPLICATE: CaseState.DISMISSED_BY_HUMAN,
    Decision.CREDIT_CLEARED: CaseState.DISMISSED_BY_HUMAN,
    Decision.DUPLICATE_RECOVERY_REQUESTED: CaseState.CONFIRMED_BY_HUMAN,
    Decision.BUDGET_HOLDER_QUERY: None,
}
"""The status a decision moves the case to; None: non-final, status unchanged."""


class ExposureError(ValueError):
    """Raised when a value can't be an exact, bounded exposure."""


@dataclass(frozen=True, slots=True, order=True)
class Exposure:
    """A potential exposure in GBP: exact, 2 places, signed, below 10**17 in magnitude.

    Separate from ``Money`` (below £1 trillion), which a case total can exceed.

    Attributes:
        amount (Decimal): The amount in pounds, exactly 2 places.
    """

    amount: Decimal

    def __init__(self, value: Decimal | int | str) -> None:
        """Create an exposure.

        Args:
            value (Decimal | int | str): The amount in pounds, at most 2 places.

        Raises:
            ExposureError: If value is a float or bool, not finite, not a whole number of
                pennies, or not below 10**17 in magnitude.
        """
        object.__setattr__(self, "amount", _checked(value))

    @classmethod
    def zero(cls) -> Exposure:
        """Return £0.00.

        Returns:
            Exposure: Zero.
        """
        return cls(0)

    @classmethod
    def of(cls, money: Money) -> Exposure:
        """Return the exposure equal to an amount of money.

        Args:
            money (Money): The amount.

        Returns:
            Exposure: The same amount.
        """
        return cls(money.amount)

    def __add__(self, other: Exposure) -> Exposure:
        """Add exactly; raise ExposureError beyond the bound."""
        return Exposure(_op(_CTX.add, self.amount, other.amount))

    def __sub__(self, other: Exposure) -> Exposure:
        """Subtract exactly; raise ExposureError beyond the bound."""
        return Exposure(_op(_CTX.subtract, self.amount, other.amount))

    def times(self, count: int) -> Exposure:
        """Multiply by a whole number of copies.

        Args:
            count (int): The multiplier; may be zero or negative.

        Returns:
            Exposure: The product.

        Raises:
            ExposureError: Beyond the bound.
        """
        if isinstance(count, bool) or not isinstance(count, int):
            raise ExposureError("count must be an int")
        return Exposure(_op(_CTX.multiply, self.amount, Decimal(count)))

    def __str__(self) -> str:
        """Return the boundary form, e.g. ``"-5.00"``."""
        return f"{self.amount:f}"


def _op(fn: object, a: Decimal, b: Decimal) -> Decimal:
    try:
        return fn(a, b)  # type: ignore[operator, no-any-return]
    except (InvalidOperation, Inexact, Overflow) as exc:
        raise ExposureError("exposure arithmetic out of range") from exc


def _checked(value: object) -> Decimal:
    if isinstance(value, bool | float):
        raise ExposureError(f"exposure must not be built from {type(value).__name__}")
    if isinstance(value, Decimal):
        number = value
    elif isinstance(value, int | str):
        try:
            number = Decimal(value)
        except InvalidOperation as exc:
            raise ExposureError("not a decimal amount") from exc
    else:
        raise ExposureError(f"exposure must not be built from {type(value).__name__}")
    if not number.is_finite():
        raise ExposureError("exposure must be finite")
    if number.copy_abs() >= EXPOSURE_LIMIT:
        raise ExposureError("exposure out of range")
    try:
        return _CTX.quantize(number, _PENNY)
    except (InvalidOperation, Inexact) as exc:
        raise ExposureError("exposure must be a whole number of pennies") from exc


def unstored_reversal(
    policy: dup.SourcePolicy, row: dup.Row, slots: Sequence[dup.Slot]
) -> dup.Reversal:
    """Return the status detection gave a target payment it stored no reversal row for.

    SPA-09 stores no row for ``NONE`` or for ``INCOMPLETE`` with no credit relation seen.
    It chose between them with this rule: aligned and covered for 31 days each way over
    the run's own snapshot means ``NONE``; anything less is ``INCOMPLETE``.

    Args:
        policy (dup.SourcePolicy): The source policy of the payment's run.
        row (dup.Row): The payment, a target payment of that run.
        slots (Sequence[dup.Slot]): That run's stored slot snapshot.

    Returns:
        dup.Reversal: ``NONE`` or ``INCOMPLETE``.
    """
    state = {s.period: s.state for s in slots}
    window = timedelta(days=dup.N_REV)
    months = dup.slots_for(policy, row.date - window, row.date + window)
    covered = all(state.get(m) is dup.SlotState.CURRENT_RESOLVED for m in months)
    if dup.aligned(policy, row) and covered:
        return dup.Reversal.NONE
    return dup.Reversal.INCOMPLETE


# --- Grouping, member statuses, credits and revision content ---------------------------

CASE_TYPE: Final = "DUPLICATE"
_UNRESOLVED: Final = frozenset(
    {MemberReversal.CONTESTED, MemberReversal.AMBIGUOUS_CREDIT, MemberReversal.INCOMPLETE}
)
_SEVERITY_RANK: Final = {dup.Severity.LOW: 0, dup.Severity.MEDIUM: 1, dup.Severity.HIGH: 2}


class CaseInvariantError(Exception):
    """Evidence that breaks a case invariant: nothing may be published; a product defect.

    Attributes:
        reason (str): A short code, e.g. ``MIXED_AMOUNT`` or ``CREDIT_CONFLICT``.
    """

    def __init__(self, reason: str) -> None:
        """Create the error.

        Args:
            reason (str): A short code naming the broken invariant.
        """
        super().__init__(reason)
        self.reason = reason


class LineRole(StrEnum):
    """A member's role in the exposure arithmetic."""

    ORIGINAL = "ORIGINAL"
    COPY = "COPY"


@dataclass(frozen=True, slots=True)
class FlagIn:
    """One stored SPA-09 flag of a pinned current run.

    Attributes:
        run_id (UUID): The run that owns it (the later payment's target run).
        pair_key (str): Its stable logical id.
        rule (dup.Rule): The rule it is recorded under.
        earlier (UUID): The earlier payment.
        later (UUID): The later payment.
        amount (Decimal): The pair's amount.
        disposition (str): ``CANDIDATE`` or ``SUPPRESSED_REVERSAL``.
        reversal_status (dup.Reversal): The later payment's status in this run.
        credit (UUID | None): The matched credit, when ``MATCHED``.
        day_gap (int): Days between the payments.
        gap_boundary (bool): The rule's window reaches a gap slot.
        unaligned (bool): An endpoint is dated outside its alignment bound.
        severity (dup.Severity): The triage rank.
        reference_relation (str): How the references relate.
        expense_relation (str): How the expense types relate.
    """

    run_id: UUID
    pair_key: str
    rule: dup.Rule
    earlier: UUID
    later: UUID
    amount: Decimal
    disposition: str
    reversal_status: dup.Reversal
    credit: UUID | None
    day_gap: int
    gap_boundary: bool
    unaligned: bool
    severity: dup.Severity
    reference_relation: str
    expense_relation: str

    @property
    def candidate(self) -> bool:
        """Return whether the pair is a candidate (not suppressed)."""
        return self.disposition == "CANDIDATE"


@dataclass(frozen=True, slots=True)
class PaymentIn:
    """A member payment, version-pinned.

    Attributes:
        source (str): Its source.
        row (dup.Row): The payment as detection read it (id, manifest, period, record,
            date, amount, ...).
    """

    source: str
    row: dup.Row


@dataclass(frozen=True, slots=True)
class RunIn:
    """A pinned current run: its snapshot and its stored reversal rows.

    Attributes:
        run_id (UUID): The run.
        source (str): Its source.
        period (date): Its target month.
        manifest_id (UUID): Its target version.
        slots (tuple[dup.Slot, ...]): Its stored slot snapshot.
        reversals (Mapping[UUID, tuple[dup.Reversal, UUID | None]]): Stored rows by
            payment id: status and matched credit.
    """

    run_id: UUID
    source: str
    period: date
    manifest_id: UUID
    slots: tuple[dup.Slot, ...]
    reversals: Mapping[UUID, tuple[dup.Reversal, UUID | None]]


@dataclass(frozen=True, slots=True)
class GapTarget:
    """A month with no current run: its pairs are unknown.

    Attributes:
        source (str): Its source.
        period (date): The month.
        state (str): Its state (``PENDING``, ``UNAVAILABLE``, ``CURRENT_UNRESOLVED``, ...).
    """

    source: str
    period: date
    state: str


@dataclass(frozen=True, slots=True)
class MemberStatus:
    """A member's reversal status and where it came from.

    Attributes:
        status (MemberReversal): The status.
        source (ReversalSource): ``ROW``, ``DERIVED`` or ``NO_RUN``.
        target_run_id (UUID | None): Its own run; None only for ``NO_RUN``.
        credit (UUID | None): The matched credit, only when ``MATCHED``.
    """

    status: MemberReversal
    source: ReversalSource
    target_run_id: UUID | None
    credit: UUID | None


@dataclass(frozen=True, slots=True)
class Component:
    """One family's connected payments.

    Attributes:
        family (Family): The family.
        anchor (UUID): The earliest member in canonical order: the original.
        anchor_order (tuple[date, date, int, str]): The anchor's canonical order.
        members (frozenset[UUID]): Every member.
        flags (tuple[FlagIn, ...]): Its flags, sorted by pair key.
        amount (Decimal): The one amount every flag shares.
        has_candidate (bool): At least one candidate flag (only then a case).
    """

    family: Family
    anchor: UUID
    anchor_order: tuple[date, date, int, str]
    members: frozenset[UUID]
    flags: tuple[FlagIn, ...]
    amount: Decimal
    has_candidate: bool


@dataclass(frozen=True, slots=True)
class Line:
    """One member's line in a revision.

    Attributes:
        payment_id (UUID): The member.
        role (LineRole): ``ORIGINAL`` for the anchor, else ``COPY``.
        gross (Money): The payment's amount.
        status (MemberStatus): Its reversal status and provenance.
        contribution (Exposure): 0 for the original, ``a`` for a copy, minus ``a`` if
            credited.
    """

    payment_id: UUID
    role: LineRole
    gross: Money
    status: MemberStatus
    contribution: Exposure


@dataclass(frozen=True, slots=True)
class RevisionContent:
    """Everything one case revision states, computed from pinned evidence.

    Attributes:
        family (Family): The family.
        anchor (UUID): The original.
        grouping_key (str): SHA-256 of tenant, case type, family and anchor (FR-6).
        amount (Money): The case amount ``a``.
        n (int): Distinct members.
        m (int): Members cancelled by a ``MATCHED`` credit.
        candidate_flags (int): Candidate flags.
        suppressed_flags (int): Suppressed flags.
        severity (dup.Severity): The highest candidate severity.
        reasons (frozenset[IncompleteReason]): Why it can't be decided; empty when it can.
        exposure (Exposure): ``(n - 1 - m) * a``.
        lines (tuple[Line, ...]): One per member, by payment id.
        flags (tuple[FlagIn, ...]): Its flags, by pair key.
        gaps (tuple[GapTarget, ...]): Gap targets whose scope holds a member.
        digest (str): The logical digest (no run ids).
    """

    family: Family
    anchor: UUID
    grouping_key: str
    amount: Money
    n: int
    m: int
    candidate_flags: int
    suppressed_flags: int
    severity: dup.Severity
    reasons: frozenset[IncompleteReason]
    exposure: Exposure
    lines: tuple[Line, ...]
    flags: tuple[FlagIn, ...]
    gaps: tuple[GapTarget, ...]
    digest: str


def components(flags: Sequence[FlagIn], payments: Mapping[UUID, PaymentIn]) -> list[Component]:
    """Group flags into each family's connected components.

    Every flag connects its endpoints, suppressed or not; a component is a case only if it
    holds a candidate flag.

    Args:
        flags (Sequence[FlagIn]): Every flag of every pinned run.
        payments (Mapping[UUID, PaymentIn]): Every endpoint, by id.

    Returns:
        list[Component]: Sorted by family, then anchor in canonical order.

    Raises:
        CaseInvariantError: ``MIXED_AMOUNT`` if a component's flags or members disagree
            on amount.
    """
    parent: dict[tuple[Family, UUID], tuple[Family, UUID]] = {}

    def find(x: tuple[Family, UUID]) -> tuple[Family, UUID]:
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != root:
            parent[x], x = root, parent[x]
        return root

    for f in flags:
        family = FAMILY_OF[f.rule]
        a, b = (family, f.earlier), (family, f.later)
        parent.setdefault(a, a)
        parent.setdefault(b, b)
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb, key=str)] = min(ra, rb, key=str)
    members: dict[tuple[Family, UUID], set[UUID]] = {}
    for node in parent:
        members.setdefault(find(node), set()).add(node[1])
    owned: dict[tuple[Family, UUID], list[FlagIn]] = {}
    for f in flags:
        owned.setdefault(find((FAMILY_OF[f.rule], f.earlier)), []).append(f)
    out = []
    for root, ids in members.items():
        own = sorted(owned[root], key=lambda f: f.pair_key)
        amounts = {f.amount for f in own} | {payments[i].row.amount for i in ids}
        if len(amounts) != 1:
            raise CaseInvariantError("MIXED_AMOUNT")
        anchor = min(ids, key=lambda i: payments[i].row.order)
        out.append(
            Component(
                root[0], anchor, payments[anchor].row.order, frozenset(ids), tuple(own),
                amounts.pop(),
                any(f.candidate for f in own),
            )
        )  # fmt: skip
    out.sort(key=lambda c: (c.family.value, c.anchor_order))
    return out


def member_statuses(
    payments: Mapping[UUID, PaymentIn],
    runs_by_manifest: Mapping[UUID, RunIn],
    policies: Mapping[str, dup.SourcePolicy],
) -> dict[UUID, MemberStatus]:
    """Return each member's reversal status from its own pinned run.

    Args:
        payments (Mapping[UUID, PaymentIn]): The members.
        runs_by_manifest (Mapping[UUID, RunIn]): Pinned current runs by target version.
        policies (Mapping[str, dup.SourcePolicy]): Source policies by source.

    Returns:
        dict[UUID, MemberStatus]: By payment id.
    """
    out: dict[UUID, MemberStatus] = {}
    for pid, payment in payments.items():
        run = runs_by_manifest.get(payment.row.manifest_id)
        if run is None:
            out[pid] = MemberStatus(MemberReversal.UNKNOWN, ReversalSource.NO_RUN, None, None)
        elif pid in run.reversals:
            status, credit = run.reversals[pid]
            out[pid] = MemberStatus(
                MemberReversal(status.value), ReversalSource.ROW, run.run_id, credit
            )
        else:
            derived = unstored_reversal(policies[payment.source], payment.row, run.slots)
            out[pid] = MemberStatus(
                MemberReversal(derived.value), ReversalSource.DERIVED, run.run_id, None
            )
    return out


def verify_credits(
    statuses: Mapping[UUID, MemberStatus], credit_owners: Mapping[UUID, set[UUID]]
) -> None:
    """Check every used credit cancels exactly one payment across all pinned runs.

    Args:
        statuses (Mapping[UUID, MemberStatus]): Member statuses.
        credit_owners (Mapping[UUID, set[UUID]]): For each used credit, every payment it
            is ``MATCHED`` to in any pinned run.

    Raises:
        CaseInvariantError: ``CREDIT_CONFLICT`` if a credit has another owner or two
            members share one.
    """
    seen: dict[UUID, UUID] = {}
    for pid, status in statuses.items():
        if status.credit is None:
            continue
        if seen.setdefault(status.credit, pid) != pid:
            raise CaseInvariantError("CREDIT_CONFLICT")
        if credit_owners.get(status.credit, set()) != {pid}:
            raise CaseInvariantError("CREDIT_CONFLICT")


def check_flag_statuses(flags: Iterable[FlagIn], statuses: Mapping[UUID, MemberStatus]) -> None:
    """Check each flag's stored status equals its later member's own-run status.

    Args:
        flags (Iterable[FlagIn]): The flags.
        statuses (Mapping[UUID, MemberStatus]): Member statuses.

    Raises:
        CaseInvariantError: ``FLAG_STATUS`` on any disagreement.
    """
    for f in flags:
        later = statuses[f.later]
        if (f.reversal_status.value, f.credit) != (later.status.value, later.credit):
            raise CaseInvariantError("FLAG_STATUS")


def grouping_key(tenant_id: UUID, family: Family, anchor: UUID) -> str:
    """Return the deterministic grouping key (FR-6).

    Args:
        tenant_id (UUID): The tenant.
        family (Family): The family.
        anchor (UUID): The component's original.

    Returns:
        str: SHA-256, hex.
    """
    return _sha([str(tenant_id), CASE_TYPE, family.value, str(anchor)])


def _sha(fields: Iterable[str | None]) -> str:
    return hashlib.sha256(b"".join(dup.field_bytes(v) for v in fields)).hexdigest()


def _b(value: bool) -> str:
    return "t" if value else "f"


def revision_content(
    component: Component,
    payments: Mapping[UUID, PaymentIn],
    statuses: Mapping[UUID, MemberStatus],
    gaps: Sequence[GapTarget],
    policies: Mapping[str, dup.SourcePolicy],
    tenant_id: UUID,
) -> RevisionContent:
    """Compute a case revision's content: lines, exposure, reasons and digest.

    Args:
        component (Component): A component with a candidate flag.
        payments (Mapping[UUID, PaymentIn]): Its members.
        statuses (Mapping[UUID, MemberStatus]): Their statuses.
        gaps (Sequence[GapTarget]): Every gap target of the build.
        policies (Mapping[str, dup.SourcePolicy]): Source policies by source.
        tenant_id (UUID): The tenant.

    Returns:
        RevisionContent: The content.

    Raises:
        CaseInvariantError: ``NO_CANDIDATE``, ``MEMBER_AMOUNT`` or ``M_EXCEEDS``.
    """
    if not component.has_candidate:
        raise CaseInvariantError("NO_CANDIDATE")
    amount = Money(component.amount)
    a = Exposure.of(amount)
    ids = sorted(component.members, key=str)
    for pid in ids:
        if payments[pid].row.amount != component.amount:
            raise CaseInvariantError("MEMBER_AMOUNT")
    m = sum(1 for pid in ids if statuses[pid].status is MemberReversal.MATCHED)
    n = len(ids)
    if m > n - 1:
        raise CaseInvariantError("M_EXCEEDS")
    lines = []
    for pid in ids:
        role = LineRole.ORIGINAL if pid == component.anchor else LineRole.COPY
        value = a if role is LineRole.COPY else Exposure.zero()
        if statuses[pid].status is MemberReversal.MATCHED:
            value = value - a
        lines.append(Line(pid, role, amount, statuses[pid], value))
    exposure = a.times(n - 1 - m)
    if sum((ln.contribution for ln in lines), Exposure.zero()) != exposure:
        raise CaseInvariantError("LINES_SUM")
    touching = tuple(
        sorted(
            (
                g for g in gaps
                if any(
                    payments[pid].source == g.source
                    and payments[pid].row.period in dup.scope(policies[g.source], g.period)
                    for pid in ids
                )
            ),
            key=lambda g: (g.source, g.period),
        )
    )  # fmt: skip
    reasons = set()
    if touching:
        reasons.add(IncompleteReason.GAP_TARGET)
    if any(statuses[pid].status in _UNRESOLVED for pid in ids):
        reasons.add(IncompleteReason.CREDIT_UNRESOLVED)
    if any(statuses[pid].status is MemberReversal.UNKNOWN for pid in ids):
        reasons.add(IncompleteReason.MEMBER_UNTARGETED)
    if any(f.gap_boundary or f.unaligned for f in component.flags):
        reasons.add(IncompleteReason.SCOPE_EDGE)
    candidates = [f for f in component.flags if f.candidate]
    severity = max((f.severity for f in candidates), key=_SEVERITY_RANK.__getitem__)
    content = RevisionContent(
        component.family, component.anchor,
        grouping_key(tenant_id, component.family, component.anchor), amount, n, m,
        len(candidates), len(component.flags) - len(candidates), severity,
        frozenset(reasons), exposure, tuple(lines), component.flags, touching, "",
    )  # fmt: skip
    return _with_digest(content)


_RULE_FINGERPRINTS: Final = (dup.RULE_VERSION, dup.fingerprint(), name_fingerprint())


def _with_digest(c: RevisionContent) -> RevisionContent:
    fields: list[str | None] = [*_RULE_FINGERPRINTS, c.family.value, str(c.amount.amount)]
    for ln in c.lines:
        s = ln.status
        fields += [str(ln.payment_id), ln.role.value, s.status.value, s.source.value]
        fields.append(None if s.credit is None else str(s.credit))
    for f in c.flags:
        fields += [
            f.pair_key, f.rule.name, f.disposition, f.reversal_status.value,
            None if f.credit is None else str(f.credit), str(f.day_gap),
            f.reference_relation, f.expense_relation, _b(f.gap_boundary), _b(f.unaligned),
            f.severity.value,
        ]  # fmt: skip
    fields += sorted(r.value for r in c.reasons)
    for g in c.gaps:
        fields += [g.source, g.period.isoformat(), g.state]
    return RevisionContent(
        c.family, c.anchor, c.grouping_key, c.amount, c.n, c.m, c.candidate_flags,
        c.suppressed_flags, c.severity, c.reasons, c.exposure, c.lines, c.flags, c.gaps,
        _sha(fields),
    )  # fmt: skip
