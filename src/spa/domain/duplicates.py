"""Duplicate and near-duplicate payment candidates, rule ``dup/1`` (FR-4).

A candidate is a triage lead, never a finding. Detection runs for one **target version**
(tenant, source, period, current manifest) over a bounded, derived read scope of
publication slots, and records the pairs whose **later** endpoint belongs to the target.
Each rule pairs a payment with its nearest earlier match in canonical order (payment
date, period, record number, payment id). Rules are computed independently; only an
identical pair found by two rules is recorded once, under the first in precedence.

1. ``SAME_SUPPLIER_REFERENCE``: same supplier and amount, equal reference.
2. ``SAME_SUPPLIER_NEAR_REFERENCE``: same supplier and amount, references that differ as
   text but are equal after formatting, or one permitted adjacent swap apart.
3. ``SAME_SUPPLIER_WINDOW``: same supplier and amount, £500.00 or more (an owner-approved
   initial FR-4 scope; pairs under it are counted, never flagged).
4. ``NEAR_ALIAS_WINDOW``: different suppliers whose ``name-norm/1`` keys are one edit
   apart (no digit edit, no legal-form change, no short key), same amount.

Rules 1 and 2 run only for sources whose references are shared keys (``SHARED_KEY``).
Leeds publishes a per-line identifier (``LINE_ID``, an owner policy), so only rules 3 and
4 run there. A credit suppresses a pair only when it and the pair's later payment match
each other uniquely and every slot that could hold a competitor was read; anything less
is an evidence gap. No suppression or reversal claim is ever made for an earlier endpoint.

Everything here is pure and deterministic for a given Unicode database. The rule is
frozen by its fingerprint: changing any parameter or step is a new rule version.
"""

from __future__ import annotations

import bisect
import calendar
import datetime as dt
import hashlib
import json
import time
import unicodedata
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from enum import IntEnum, StrEnum
from typing import Final
from uuid import UUID

from spa.domain.supplier_names import LEGAL_FORMS

RULE_VERSION: Final = "dup/1"
N_WINDOW: Final = 14
N_REF: Final = 92
N_REV: Final = 31
RULE3_FLOOR: Final = Decimal("500.00")
MEDIUM_FLOOR: Final = Decimal("5000.00")
L_ALIAS: Final = 8
L_SWAP: Final = 64
REMOVED: Final = frozenset(
    {"Zs", "Zl", "Zp", "Pc", "Pd", "Ps", "Pe", "Pi", "Pf", "Po", "Sm", "Sc", "Sk", "So", "Cc", "Cf"}
)
"""General categories dropped from a reference's formatting form. Only ``Cc`` and ``Cf``
of the C classes: private-use and unassigned code points are kept (R56-I03)."""
LEGAL: Final = frozenset(form for _, form in LEGAL_FORMS)

EXPECTED_FINGERPRINT: Final[str | None] = (
    "70e26b24f2075df52d912899adf0b0b2c90c9ab1d453ec8176a1c30058a70259"
)
"""The frozen ``dup/1`` (design §14-§15, accepted R56, Unicode 15.0.0). Nothing publishes
unless the running rule matches; any change is a new rule version and a new approval."""


class Semantics(StrEnum):
    """What a source's reference identifies."""

    LINE_ID = "LINE_ID"
    SHARED_KEY = "SHARED_KEY"


@dataclass(frozen=True, slots=True)
class SourcePolicy:
    """A source's frozen detection policy.

    Attributes:
        source (str): The source key.
        semantics (Semantics): What its reference identifies.
        a_back (int): Days a payment may be dated before its publication month.
        a_fwd (int): Days it may be dated after the month ends.
    """

    source: str
    semantics: Semantics
    a_back: int
    a_fwd: int


POLICIES: Final = {"leeds-spending": SourcePolicy("leeds-spending", Semantics.LINE_ID, 92, 0)}
"""Approved sources. Any other source is refused, never defaulted."""


class Rule(IntEnum):
    """The rules, in precedence order."""

    SAME_SUPPLIER_REFERENCE = 1
    SAME_SUPPLIER_NEAR_REFERENCE = 2
    SAME_SUPPLIER_WINDOW = 3
    NEAR_ALIAS_WINDOW = 4


WINDOWS: Final = {Rule(1): N_REF, Rule(2): N_REF, Rule(3): N_WINDOW, Rule(4): N_WINDOW}


class SlotState(StrEnum):
    """A publication slot's state in a run's snapshot."""

    CURRENT_RESOLVED = "CURRENT_RESOLVED"
    CURRENT_UNRESOLVED = "CURRENT_UNRESOLVED"
    PENDING = "PENDING"
    UNAVAILABLE = "UNAVAILABLE"
    ABSENT = "ABSENT"


class Reversal(StrEnum):
    """A target payment's reversal status (precedence: the order of the checks)."""

    AMBIGUOUS_CREDIT = "AMBIGUOUS_CREDIT"
    CONTESTED = "CONTESTED"
    INCOMPLETE = "INCOMPLETE"
    MATCHED = "MATCHED"
    NONE = "NONE"


class Severity(StrEnum):
    """A triage rank, never a statement about truth or intent."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


class CapExceededError(Exception):
    """A bounded quantity was exceeded: nothing is published.

    Attributes:
        cap (str): Which cap.
    """

    def __init__(self, cap: str) -> None:
        """Name the cap.

        Args:
            cap (str): Which cap was exceeded.
        """
        super().__init__(cap)
        self.cap = cap

    @property
    def candidate(self) -> bool:
        """Whether it is a candidate-generation overflow rather than a capacity one.

        Returns:
            bool: True for bucket, variant, edge and verification caps.
        """
        return self.cap in {"bucket", "variants", "variant_bytes", "edges", "verifications"}


class RuleNotFrozenError(Exception):
    """The running rule isn't the approved, frozen one."""


@dataclass(frozen=True, slots=True)
class Caps:
    """The operational envelope (provisional until owner approval; not semantics).

    Attributes:
        flags (int): ``F_max``, published flags.
        reversal_rows (int): ``R_max``, published reversal rows.
        reversal_probes (int): ``W_rev_max``, reversal window counts.
        bucket (int): ``S_max``, distinct target keys sharing one variant.
        variants (int): ``B_var``, variant entries indexed plus probes generated.
        variant_bytes (int): Characters across those variants.
        edges (int): ``E_max``, verified neighbour edges.
        verifications (int): Exact verifications.
        rows (int): Rows kept across the read scope.
        seconds (float): Whole-job compute deadline.
    """

    flags: int = 10_000
    reversal_rows: int = 20_000
    reversal_probes: int = 3_000_000
    bucket: int = 64
    variants: int = 5_000_000
    variant_bytes: int = 200_000_000
    edges: int = 100_000
    verifications: int = 1_000_000
    rows: int = 1_100_000
    seconds: float = 120.0

    def fingerprint(self) -> str:
        """Return the envelope's fingerprint.

        Returns:
            str: SHA-256, hex, of the canonical caps.
        """
        values = {name: getattr(self, name) for name in self.__slots__}
        canonical = json.dumps(values, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("ascii")).hexdigest()


@dataclass(frozen=True, slots=True)
class Slot:
    """One publication slot of a run's snapshot.

    Attributes:
        period (date): The month's first day.
        state (SlotState): Its state.
        manifest_id (UUID | None): The current version, if any.
        rule_version (str | None): The supplier rule it was resolved under.
        rule_fingerprint (str | None): That rule's fingerprint.
    """

    period: date
    state: SlotState
    manifest_id: UUID | None = None
    rule_version: str | None = None
    rule_fingerprint: str | None = None


@dataclass(frozen=True, slots=True)
class Row:
    """One resolved payment or credit of a read slot.

    Attributes:
        id (UUID): The payment.
        manifest_id (UUID): Its version.
        period (date): Its publication month.
        record (int): Its record number.
        date (date): Its payment date.
        amount (Decimal): Signed; never zero here.
        reference (str | None): Trimmed; None when blank.
        expense (str | None): Its expense type.
        supplier (UUID): Its resolved supplier.
    """

    id: UUID
    manifest_id: UUID
    period: date
    record: int
    date: date
    amount: Decimal
    reference: str | None
    expense: str | None
    supplier: UUID

    @property
    def order(self) -> tuple[dt.date, dt.date, int, str]:
        """Canonical order within one source.

        Returns:
            tuple: (payment date, period, record number, payment id).
        """
        return (self.date, self.period, self.record, str(self.id))


@dataclass(frozen=True, slots=True)
class Flag:
    """One recorded pair of a run.

    Attributes:
        pair_key (str): The stable logical id.
        rule (Rule): The rule it is recorded under.
        earlier (Row): The earlier payment.
        later (Row): The later payment (in the target).
        day_gap (int): Calendar days between them.
        reference_relation (str): How the references relate.
        expense_relation (str): ``EQUAL``, ``DIFFERENT`` or ``MISSING``.
        reversal (Reversal): The later payment's reversal status.
        credit_id (UUID | None): Its matched credit, when ``MATCHED``.
        gap_boundary (bool): The rule's window reaches a gap slot.
        unaligned (bool): An endpoint is dated outside its alignment bound.
        severity (Severity): The triage rank.
    """

    pair_key: str
    rule: Rule
    earlier: Row
    later: Row
    day_gap: int
    reference_relation: str
    expense_relation: str
    reversal: Reversal
    credit_id: UUID | None
    gap_boundary: bool
    unaligned: bool
    severity: Severity

    @property
    def disposition(self) -> str:
        """``SUPPRESSED_REVERSAL`` when the later payment's credit is matched.

        Returns:
            str: The disposition.
        """
        return "SUPPRESSED_REVERSAL" if self.reversal is Reversal.MATCHED else "CANDIDATE"


@dataclass(frozen=True, slots=True)
class ReversalRow:
    """A target payment's persisted reversal evidence.

    Attributes:
        payment (Row): The target payment.
        status (Reversal): Its status.
        strong (int): Strong credit relations seen.
        possible (int): Possible-only relations seen.
        credit_id (UUID | None): The matched credit, only when ``MATCHED``.
    """

    payment: Row
    status: Reversal
    strong: int
    possible: int
    credit_id: UUID | None


@dataclass(slots=True)
class Aggregates:
    """Run counts computed by the application (not recomputable from stored rows).

    Attributes:
        eligible (int): Eligible target payments.
        below_floor_pairs (int): Rule-3 pairs under the floor (not flagged).
        below_floor_amount (Decimal): Their gross later-copy amount, not exposure.
        swap_not_checked (int): Target references over ``L_SWAP`` (SHARED_KEY only).
        unaligned (int): Eligible target payments dated outside their bound.
        gap_payments (int): Eligible target payments whose window reaches a gap.
        reversal_none (int): Covered target payments with no credit seen.
        reversal_incomplete_unseen (int): Uncovered target payments with no credit seen.
    """

    eligible: int = 0
    below_floor_pairs: int = 0
    below_floor_amount: Decimal = Decimal("0.00")
    swap_not_checked: int = 0
    unaligned: int = 0
    gap_payments: int = 0
    reversal_none: int = 0
    reversal_incomplete_unseen: int = 0


@dataclass(slots=True)
class Detection:
    """What one run computed.

    Attributes:
        flags (list[Flag]): Sorted by ``pair_key``.
        reversals (list[ReversalRow]): Sorted by payment id text.
        aggregates (Aggregates): The application-computed counts.
        work (dict[str, int]): Counted work, for telemetry and the caps.
    """

    flags: list[Flag]
    reversals: list[ReversalRow]
    aggregates: Aggregates
    work: dict[str, int] = field(default_factory=dict)


# --- Specification and fingerprint -----------------------------------------------------


def fingerprint() -> str:
    """Return the fingerprint of the rule as it runs here.

    Returns:
        str: SHA-256, hex, over every parameter, step, policy and the Unicode database.
    """
    spec = {
        "rule": RULE_VERSION,
        "rules": {r.name: {"precedence": int(r), "window": WINDOWS[r]} for r in Rule},
        "policies": {
            k: [p.semantics.value, p.a_back, p.a_fwd] for k, p in sorted(POLICIES.items())
        },
        "n_rev": N_REV,
        "floors": {"rule3": str(RULE3_FLOOR), "others": "0.01", "medium": str(MEDIUM_FLOOR)},
        "ref_format": ["NFKC", "casefold", sorted(REMOVED), "empty -> unusable"],
        "l_swap": L_SWAP,
        "swap": "adjacent, characters differ, neither Nd",
        "alias": [L_ALIAS, "same branch", "OSA distance 1", "no Nd edit", "legal", sorted(LEGAL)],
        "order": ["payment_date", "period", "record_number", "payment_id"],
        "ownership": "later endpoint in target",
        "reversal": [
            "count-based",
            "precedence AMBIGUOUS_CREDIT CONTESTED INCOMPLETE MATCHED NONE",
            "mutual uniqueness, covered neighbourhood",
            "later endpoint only",
        ],
        "severity": ["rule1/2 HIGH", "rule4 MEDIUM", "rule3 >= medium and not DIFFERENT MEDIUM"],
        "scope": "month(start-a_fwd-a_back-max(W,n_rev))..month(end+a_fwd+n_rev+a_back)",
        "unicode": unicodedata.unidata_version,
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def require_frozen(expected: str | None = EXPECTED_FINGERPRINT) -> str:
    """Refuse unless the running rule is the approved one.

    Args:
        expected (str | None): The approved fingerprint; None means not frozen yet.

    Returns:
        str: The fingerprint, when it matches.

    Raises:
        RuleNotFrozenError: Not frozen, or the running rule differs.
    """
    actual = fingerprint()
    if expected is None or actual != expected:
        raise RuleNotFrozenError
    return actual


# --- Calendar and scope ----------------------------------------------------------------


def _month(day: date) -> date:
    return day.replace(day=1)


def month_end(period: date) -> date:
    """Return the last day of a period.

    Args:
        period (date): Any day of the month.

    Returns:
        date: Its last day.
    """
    return period.replace(day=calendar.monthrange(period.year, period.month)[1])


def _months(first: date, last: date) -> list[date]:
    out, cur = [], _month(first)
    while cur <= _month(last):
        out.append(cur)
        cur = (cur + timedelta(days=32)).replace(day=1)
    return out


def back_window(policy: SourcePolicy) -> int:
    """Return the widest backward window the policy's rules use.

    Args:
        policy (SourcePolicy): The source policy.

    Returns:
        int: Days.
    """
    return max(N_REF, N_WINDOW) if policy.semantics is Semantics.SHARED_KEY else N_WINDOW


def scope(policy: SourcePolicy, period: date) -> list[date]:
    """Return the publication slots a target period's run reads.

    Args:
        policy (SourcePolicy): The source policy.
        period (date): The target month's first day.

    Returns:
        list[date]: Months, oldest first.
    """
    back = policy.a_fwd + policy.a_back + max(back_window(policy), N_REV)
    forward = policy.a_fwd + N_REV + policy.a_back
    return _months(period - timedelta(days=back), month_end(period) + timedelta(days=forward))


def v_max(policy: SourcePolicy) -> int:
    """Return the most slots any target month needs, over a full 400-year cycle.

    Args:
        policy (SourcePolicy): The source policy.

    Returns:
        int: The cap derived from the policy.
    """
    return max(len(scope(policy, date(y, m, 1))) for y in range(2000, 2400) for m in range(1, 13))


def aligned(policy: SourcePolicy, row: Row) -> bool:
    """Say whether a row is dated within its publication month's alignment bound.

    Args:
        policy (SourcePolicy): The source policy.
        row (Row): The row.

    Returns:
        bool: True inside ``[start - a_back, end + a_fwd]``.
    """
    start = row.period
    return (
        start - timedelta(days=policy.a_back)
        <= row.date
        <= month_end(start) + timedelta(days=policy.a_fwd)
    )


def _slots_for(policy: SourcePolicy, low: date, high: date) -> list[date]:
    # The slots that can hold an aligned row dated in [low, high].
    return _months(low - timedelta(days=policy.a_fwd), high + timedelta(days=policy.a_back))


# Public name for case building, which rederives unstored reversal statuses with exactly
# this coverage rule. A name only: the rule and its fingerprint are unchanged.
slots_for = _slots_for


# --- References and keys ---------------------------------------------------------------


def ref_format(reference: str | None) -> str | None:
    """Return a reference's formatting form.

    Args:
        reference (str | None): The trimmed reference, None when blank.

    Returns:
        str | None: NFKC, case-folded, without ``REMOVED`` categories; None when absent
        or when nothing is left (unusable for near-reference matching).
    """
    if reference is None:
        return None
    folded = unicodedata.normalize("NFKC", reference).casefold()
    kept = "".join(c for c in folded if unicodedata.category(c) not in REMOVED)
    return kept or None


def _digit(char: str) -> bool:
    return unicodedata.category(char) == "Nd"


def swaps(form: str) -> list[str]:
    """Return a formatting form's permitted one-swap variants.

    Args:
        form (str): A non-empty formatting form of at most ``L_SWAP`` characters.

    Returns:
        list[str]: Adjacent swaps of two different characters, neither a decimal digit.
    """
    out = []
    for i in range(len(form) - 1):
        a, b = form[i], form[i + 1]
        if a != b and not _digit(a) and not _digit(b):
            out.append(form[:i] + b + a + form[i + 2 :])
    return out


def edited(a: str, b: str) -> tuple[str, ...] | None:
    """Return the edited characters when two strings are exactly one OSA edit apart.

    Args:
        a (str): One string.
        b (str): The other.

    Returns:
        tuple[str, ...] | None: Both characters of a substitution or a transposition,
        or the one inserted or deleted character (unique: deleting different positions
        gives the same string only inside a run of one character); None otherwise.
    """
    if a == b:
        return None
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        if len(diff) == 1:
            return (a[diff[0]], b[diff[0]])
        i, j = [*diff, 0, 0][:2]
        if len(diff) == 2 and j == i + 1 and a[i] == b[j] and a[j] == b[i]:
            return (a[i], a[j])
        return None
    if abs(len(a) - len(b)) != 1:
        return None
    short, long = (a, b) if len(a) < len(b) else (b, a)
    i = 0
    while i < len(short) and short[i] == long[i]:
        i += 1
    return (long[i],) if short[i:] == long[i + 1 :] else None


def near_alias(key_a: str, key_b: str) -> bool:
    """Say whether two supplier keys qualify for rule 4.

    Args:
        key_a (str): One ``name-norm/1`` key, prefixed by its branch.
        key_b (str): The other.

    Returns:
        bool: Same branch, both long enough, one edit apart, no decimal digit edited and
        no legal-form change.
    """
    if key_a[:2] != key_b[:2]:
        return False
    a, b = key_a[2:], key_b[2:]
    if len(a) < L_ALIAS or len(b) < L_ALIAS:
        return False
    chars = edited(a, b)
    if chars is None or any(_digit(c) for c in chars):
        return False
    final_a, final_b = a.rsplit(" ", 1)[-1], b.rsplit(" ", 1)[-1]
    return not (final_a != final_b and (final_a in LEGAL or final_b in LEGAL))


def deletion_variants(body: str) -> set[str]:
    """Return a key body and every string with one character removed.

    Args:
        body (str): A key without its branch prefix.

    Returns:
        set[str]: At most ``len(body) + 1`` variants.
    """
    return {body} | {body[:i] + body[i + 1 :] for i in range(len(body))}


def reference_relation(semantics: Semantics, a: Row, b: Row) -> str:
    """Return how two payments' references relate.

    Args:
        semantics (Semantics): The source's reference semantics.
        a (Row): One payment.
        b (Row): The other.

    Returns:
        str: ``MISSING`` when either is absent; ``LINE_ID`` for line-id sources;
        otherwise ``EQUAL``, ``UNUSABLE``, ``FORMAT_VARIANT``, ``TRANSPOSITION`` or
        ``DIFFERENT``.
    """
    if a.reference is None or b.reference is None:
        return "MISSING"
    if semantics is Semantics.LINE_ID:
        return "LINE_ID"
    if a.reference == b.reference:
        return "EQUAL"
    fa, fb = ref_format(a.reference), ref_format(b.reference)
    if fa is None or fb is None:
        return "UNUSABLE"
    if fa == fb:
        return "FORMAT_VARIANT"
    if len(fa) == len(fb) and len(fa) <= L_SWAP and fb in swaps(fa):
        return "TRANSPOSITION"
    return "DIFFERENT"


def _expense_relation(a: Row, b: Row) -> str:
    if a.expense is None or b.expense is None:
        return "MISSING"
    return "EQUAL" if a.expense == b.expense else "DIFFERENT"


def severity(rule: Rule, amount: Decimal, relation: str) -> Severity:
    """Return a pair's triage rank.

    Args:
        rule (Rule): Its rule.
        amount (Decimal): Its amount.
        relation (str): Its reference relation.

    Returns:
        Severity: HIGH for rules 1-2; MEDIUM for rule 4 and for rule 3 at £5,000.00
        or more without differing references; otherwise LOW.
    """
    if rule in (Rule.SAME_SUPPLIER_REFERENCE, Rule.SAME_SUPPLIER_NEAR_REFERENCE):
        return Severity.HIGH
    if rule is Rule.NEAR_ALIAS_WINDOW:
        return Severity.MEDIUM
    return Severity.MEDIUM if amount >= MEDIUM_FLOOR and relation != "DIFFERENT" else Severity.LOW


# --- Canonical encodings and digests (mirrored in SQL by migration 0007) -----------------


def field_bytes(value: str | None) -> bytes:
    """Encode one field: a NULL marker, or a presence marker, a 4-byte length and UTF-8.

    Args:
        value (str | None): The field as canonical text.

    Returns:
        bytes: Its encoding.
    """
    if value is None:
        return b"\x00"
    encoded = value.encode("utf-8")
    return b"\x01" + len(encoded).to_bytes(4, "big") + encoded


def _encode(values: Iterable[str | None]) -> bytes:
    return b"".join(field_bytes(v) for v in values)


def _text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return "t" if value else "f"
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


def pair_key(rule: Rule, earlier: UUID, later: UUID) -> str:
    """Return a pair's stable logical id.

    Args:
        rule (Rule): The rule.
        earlier (UUID): The earlier payment.
        later (UUID): The later payment.

    Returns:
        str: SHA-256, hex, of the rule version, rule name and both ids.
    """
    data = _encode([RULE_VERSION, rule.name, str(earlier), str(later)])
    return hashlib.sha256(data).hexdigest()


def snapshot_digest(source: str, slots: Sequence[Slot]) -> str:
    """Return the digest of a run's complete snapshot.

    Args:
        source (str): The source key.
        slots (Sequence[Slot]): Every slot, any order.

    Returns:
        str: SHA-256, hex.
    """
    data = b"".join(
        _encode(
            [
                source,
                s.period.isoformat(),
                s.state.value,
                _text(s.manifest_id),
                s.rule_version,
                s.rule_fingerprint,
            ]
        )
        for s in sorted(slots, key=lambda s: s.period)
    )
    return hashlib.sha256(data).hexdigest()


FLAG_FIELDS: Final = (
    "pair_key", "rule", "earlier_payment_id", "later_payment_id", "earlier_manifest_id",
    "later_manifest_id", "earlier_supplier_id", "later_supplier_id", "amount", "day_gap",
    "reference_relation", "expense_relation", "reversal_status", "credit_payment_id",
    "gap_boundary", "unaligned", "severity", "disposition",
)  # fmt: skip
COUNTS: Final = (
    "slots", "gap_slots", "flags", "rule1_flags", "rule2_flags", "rule3_flags", "rule4_flags",
    "suppressed", "reversal_rows", "matched", "contested", "ambiguous", "incomplete_rows",
    "eligible", "below_floor_pairs", "below_floor_amount", "swap_not_checked", "unaligned",
    "gap_payments", "reversal_none", "reversal_incomplete_unseen",
)  # fmt: skip
"""A run's counts in stored column order: database-recounted, then application-computed
(from ``eligible`` on: over rows that aren't stored, covered by the evidence digest)."""
REVERSAL_FIELDS: Final = (
    "payment_id", "status", "strong_count", "possible_count", "credit_payment_id",
)  # fmt: skip


def flag_values(flag: Flag) -> tuple[object, ...]:
    """Return a flag's stored values, in ``FLAG_FIELDS`` order.

    Args:
        flag (Flag): The flag.

    Returns:
        tuple: The values.
    """
    return (
        flag.pair_key, flag.rule.name, flag.earlier.id, flag.later.id, flag.earlier.manifest_id,
        flag.later.manifest_id, flag.earlier.supplier, flag.later.supplier, flag.later.amount,
        flag.day_gap, flag.reference_relation, flag.expense_relation, flag.reversal.value,
        flag.credit_id, flag.gap_boundary, flag.unaligned, flag.severity.value,
        flag.disposition,
    )  # fmt: skip


def reversal_values(row: ReversalRow) -> tuple[object, ...]:
    """Return a reversal row's stored values, in ``REVERSAL_FIELDS`` order.

    Args:
        row (ReversalRow): The row.

    Returns:
        tuple: The values.
    """
    return (row.payment.id, row.status.value, row.strong, row.possible, row.credit_id)


def evidence_digest(
    identity: Sequence[object],
    counts: Sequence[object],
    flags: Sequence[Sequence[object]],
    reversals: Sequence[Sequence[object]],
) -> str:
    """Return the digest over a run's identity, counts and complete evidence.

    Args:
        identity (Sequence[object]): Tenant, source, target manifest, rule fingerprint,
            snapshot digest.
        counts (Sequence[object]): The run's counts, in stored column order.
        flags (Sequence[Sequence[object]]): Flag values, sorted by pair key.
        reversals (Sequence[Sequence[object]]): Reversal values, sorted by payment id text.

    Returns:
        str: SHA-256, hex.
    """
    h = hashlib.sha256()
    h.update(_encode(_text(v) for v in identity))
    h.update(_encode(_text(v) for v in counts))
    for values in flags:
        h.update(_encode(_text(v) for v in values))
    h.update(b"\x02")
    for values in reversals:
        h.update(_encode(_text(v) for v in values))
    return h.hexdigest()


# --- Detection ---------------------------------------------------------------------------


class _Budget:
    def __init__(self, caps: Caps) -> None:
        self.caps = caps
        self.work: dict[str, int] = defaultdict(int)
        self._deadline = time.monotonic() + caps.seconds
        self._ticks = 0

    def spend(self, name: str, n: int = 1) -> None:
        self.work[name] += n
        if self.work[name] > getattr(self.caps, name):
            raise CapExceededError(name)
        self._ticks += 1
        if self._ticks & 0x3FFF == 0 and time.monotonic() > self._deadline:
            raise CapExceededError("seconds")


class _Sorted:
    """Rows of one partition in canonical order, with their keys for bisection."""

    __slots__ = ("keys", "rows")

    def __init__(self) -> None:
        self.rows: list[Row] = []
        self.keys: list[tuple[dt.date, dt.date, int, str]] = []

    def seal(self) -> None:
        self.rows.sort(key=lambda r: r.order)
        self.keys = [r.order for r in self.rows]

    def before(self, row: Row) -> Row | None:
        i = bisect.bisect_left(self.keys, row.order) - 1
        return self.rows[i] if i >= 0 else None


def _partition(rows: Iterable[Row], key: Callable[[Row], object]) -> dict[object, _Sorted]:
    out: dict[object, _Sorted] = defaultdict(_Sorted)
    for r in rows:
        out[key(r)].rows.append(r)
    for part in out.values():
        part.seal()
    return dict(out)


class _Dates:
    """Sorted dates of one partition, for window counts."""

    __slots__ = ("dates", "rows")

    def __init__(self, rows: list[Row]) -> None:
        self.rows = sorted(rows, key=lambda r: r.order)
        self.dates = [r.date for r in self.rows]

    def count(self, low: date, high: date) -> int:
        return bisect.bisect_right(self.dates, high) - bisect.bisect_left(self.dates, low)

    def only(self, low: date, high: date) -> Row:
        return self.rows[bisect.bisect_left(self.dates, low)]


def _dates(rows: Iterable[Row], key: Callable[[Row], object]) -> dict[object, _Dates]:
    groups: dict[object, list[Row]] = defaultdict(list)
    for r in rows:
        groups[key(r)].append(r)
    return {k: _Dates(v) for k, v in groups.items()}


@dataclass(frozen=True, slots=True)
class Target:
    """The run's target.

    Attributes:
        policy (SourcePolicy): The source policy.
        period (date): The target month.
        manifest_id (UUID): Its current version.
    """

    policy: SourcePolicy
    period: date
    manifest_id: UUID


def detect(
    target: Target,
    slots: Sequence[Slot],
    rows: Sequence[Row],
    keys: dict[UUID, str],
    caps: Caps,
) -> Detection:
    """Compute one run's flags, reversal evidence and counts.

    Args:
        target (Target): The target version.
        slots (Sequence[Slot]): The complete snapshot of the read scope.
        rows (Sequence[Row]): Resolved rows of every ``CURRENT_RESOLVED`` slot.
        keys (dict[UUID, str]): Each supplier's ``name-norm/1`` key.
        caps (Caps): The operational envelope.

    Returns:
        Detection: The run's evidence.

    Raises:
        CapExceededError: A cap was exceeded; nothing may be published.
    """
    policy = target.policy
    budget = _Budget(caps)
    budget.spend("rows", len(rows))
    state = {s.period: s.state for s in slots}

    def covered(low: date, high: date) -> bool:
        return all(
            state.get(m) is SlotState.CURRENT_RESOLVED for m in _slots_for(policy, low, high)
        )

    positives = [r for r in rows if r.amount > 0]
    credits = [r for r in rows if r.amount < 0]
    in_target = [r for r in positives if r.manifest_id == target.manifest_id]
    agg = Aggregates(eligible=len(in_target))
    is_aligned = {r.id: aligned(policy, r) for r in rows}

    found: dict[tuple[UUID, UUID], Rule] = {}
    pairs: dict[tuple[UUID, UUID], tuple[Row, Row]] = {}

    def add(rule: Rule, earlier: Row | None, later: Row) -> None:
        if earlier is None or (later.date - earlier.date).days > WINDOWS[rule]:
            return
        key = (earlier.id, later.id)
        if key not in found or rule < found[key]:
            found[key] = rule
            pairs[key] = (earlier, later)

    by_amount = _partition(positives, lambda r: (r.supplier, r.amount))
    for p in in_target:
        add(Rule.SAME_SUPPLIER_WINDOW, by_amount[(p.supplier, p.amount)].before(p), p)

    if policy.semantics is Semantics.SHARED_KEY:
        _reference_rules(positives, target, add, agg)
    _alias_rule(positives, in_target, keys, by_amount, add, budget)

    flags: list[Flag] = []
    statuses = _reversals(policy, positives, credits, in_target, is_aligned, covered, budget)
    for key, rule in found.items():
        earlier, later = pairs[key]
        if rule is Rule.SAME_SUPPLIER_WINDOW and later.amount < RULE3_FLOOR:
            agg.below_floor_pairs += 1
            agg.below_floor_amount += later.amount
            continue
        budget.spend("flags")
        relation = reference_relation(policy.semantics, earlier, later)
        status, _, _, credit = statuses[later.id]
        flags.append(
            Flag(
                pair_key(rule, earlier.id, later.id), rule, earlier, later,
                (later.date - earlier.date).days, relation, _expense_relation(earlier, later),
                status, credit,
                not covered(later.date - timedelta(days=WINDOWS[rule]), later.date),
                not (is_aligned[earlier.id] and is_aligned[later.id]),
                severity(rule, later.amount, relation),
            )
        )  # fmt: skip
    flags.sort(key=lambda f: f.pair_key)

    reversals: list[ReversalRow] = []
    widest = max(WINDOWS[r] for r in Rule if _runs(policy, r))
    for p in in_target:
        status, strong, possible, credit = statuses[p.id]
        if not is_aligned[p.id]:
            agg.unaligned += 1
        if not covered(p.date - timedelta(days=widest), p.date):
            agg.gap_payments += 1
        if status is Reversal.NONE:
            agg.reversal_none += 1
        elif status is Reversal.INCOMPLETE and strong + possible == 0:
            agg.reversal_incomplete_unseen += 1
        else:
            budget.spend("reversal_rows")
            reversals.append(ReversalRow(p, status, strong, possible, credit))
    reversals.sort(key=lambda r: str(r.payment.id))
    return Detection(flags, reversals, agg, dict(budget.work))


def _runs(policy: SourcePolicy, rule: Rule) -> bool:
    return policy.semantics is Semantics.SHARED_KEY or rule >= Rule.SAME_SUPPLIER_WINDOW


def _reference_rules(
    positives: list[Row],
    target: Target,
    add: Callable[[Rule, Row | None, Row], None],
    agg: Aggregates,
) -> None:
    with_ref = [r for r in positives if r.reference is not None]
    exact = _partition(with_ref, lambda r: (r.supplier, r.amount, r.reference))
    for part in exact.values():
        for i, p in enumerate(part.rows):
            if p.manifest_id == target.manifest_id and i > 0:
                add(Rule.SAME_SUPPLIER_REFERENCE, part.rows[i - 1], p)
    forms = {r.id: ref_format(r.reference) for r in with_ref}
    usable = [r for r in with_ref if forms[r.id] is not None]
    by_form = _partition(usable, lambda r: (r.supplier, r.amount, forms[r.id]))
    # Rule 2 pairs each payment with its one nearest earlier match, whether that match is
    # equal after formatting or one swap apart: collect both kinds, then add the nearer.
    nearest: dict[UUID, Row] = {}

    def consider(p: Row, q: Row | None) -> None:
        if q is not None and (p.id not in nearest or q.order > nearest[p.id].order):
            nearest[p.id] = q

    for part in by_form.values():
        # The latest occurrence of each of the two most recent distinct exact texts: the
        # nearest earlier member with a different text is one of them (R56-I03).
        recent: list[Row] = []
        for p in part.rows:
            if p.manifest_id == target.manifest_id:
                consider(p, next((q for q in recent if q.reference != p.reference), None))
            recent = [p, *[q for q in recent if q.reference != p.reference][:1]]
    for p in usable:
        if p.manifest_id != target.manifest_id:
            continue
        form = forms[p.id] or ""
        if len(form) > L_SWAP:
            agg.swap_not_checked += 1
        else:
            for variant in swaps(form):
                found_part = by_form.get((p.supplier, p.amount, variant))
                consider(p, found_part.before(p) if found_part is not None else None)
        add(Rule.SAME_SUPPLIER_NEAR_REFERENCE, nearest.get(p.id), p)


def _alias_rule(
    positives: list[Row],
    in_target: list[Row],
    keys: dict[UUID, str],
    by_amount: dict[object, _Sorted],
    add: Callable[[Rule, Row | None, Row], None],
    budget: _Budget,
) -> None:
    def usable(supplier: UUID) -> str | None:
        key = keys.get(supplier)
        return key if key is not None and len(key) - 2 >= L_ALIAS else None

    index: dict[tuple[str, str], set[UUID]] = defaultdict(set)
    for supplier in sorted({p.supplier for p in in_target}, key=str):
        key = usable(supplier)
        if key is None:
            continue
        for v in deletion_variants(key[2:]):
            budget.spend("variants")
            budget.spend("variant_bytes", len(v))
            bucket = index[(key[:2], v)]
            bucket.add(supplier)
            if len(bucket) > budget.caps.bucket:
                raise CapExceededError("bucket")
    neighbours: dict[UUID, set[UUID]] = defaultdict(set)
    checked: set[tuple[UUID, UUID]] = set()
    for other in sorted({p.supplier for p in positives}, key=str):
        key = usable(other)
        if key is None:
            continue
        for v in deletion_variants(key[2:]):
            budget.spend("variants")
            budget.spend("variant_bytes", len(v))
            for supplier in index.get((key[:2], v), ()):
                pair = (supplier, other)
                if supplier == other or pair in checked:
                    continue
                checked.add(pair)
                budget.spend("verifications")
                if near_alias(keys[supplier], key):
                    budget.spend("edges")
                    neighbours[supplier].add(other)
    for p in in_target:
        nearest: Row | None = None
        for other in neighbours.get(p.supplier, ()):
            part = by_amount.get((other, p.amount))
            q = part.before(p) if part is not None else None
            if q is not None and (nearest is None or q.order > nearest.order):
                nearest = q
        add(Rule.NEAR_ALIAS_WINDOW, nearest, p)


def _reversals(
    policy: SourcePolicy,
    positives: list[Row],
    credits: list[Row],
    in_target: list[Row],
    is_aligned: dict[UUID, bool],
    covered: Callable[[date, date], bool],
    budget: _Budget,
) -> dict[UUID, tuple[Reversal, int, int, UUID | None]]:
    shared = policy.semantics is Semantics.SHARED_KEY
    good = [c for c in credits if is_aligned[c.id]]
    bad = [c for c in credits if not is_aligned[c.id]]
    win = timedelta(days=N_REV)
    if shared:
        strong = _dates((c for c in good if c.reference is not None),
                        lambda c: (c.supplier, -c.amount, c.reference))  # fmt: skip
        unaligned = _dates((c for c in bad if c.reference is not None),
                           lambda c: (c.supplier, -c.amount, c.reference))  # fmt: skip
        no_ref = _dates((c for c in credits if c.reference is None),
                        lambda c: (c.supplier, -c.amount))  # fmt: skip
        any_credit = _dates(credits, lambda c: (c.supplier, -c.amount))
        pos_ref = _dates((p for p in positives if p.reference is not None),
                         lambda p: (p.supplier, p.amount, p.reference))  # fmt: skip
        pos_no_ref = _dates((p for p in positives if p.reference is None),
                            lambda p: (p.supplier, p.amount))  # fmt: skip
    else:
        strong = _dates(good, lambda c: (c.supplier, -c.amount))
        unaligned = _dates(bad, lambda c: (c.supplier, -c.amount))
        pos_all = _dates(positives, lambda p: (p.supplier, p.amount))
    empty = _Dates([])

    def count(table: dict[object, _Dates], key: object, low: date, high: date) -> int:
        budget.spend("reversal_probes")
        return table.get(key, empty).count(low, high)

    out: dict[UUID, tuple[Reversal, int, int, UUID | None]] = {}
    for p in in_target:
        low, high = p.date, p.date + win
        if shared:
            if p.reference is None:
                s, w = 0, count(any_credit, (p.supplier, p.amount), low, high)
            else:
                k = (p.supplier, p.amount, p.reference)
                s = count(strong, k, low, high)
                w = count(no_ref, (p.supplier, p.amount), low, high) + count(
                    unaligned, k, low, high
                )
        else:
            k2 = (p.supplier, p.amount)
            s = count(strong, k2, low, high)
            w = count(unaligned, k2, low, high)
        credit: Row | None = None
        if w > 0:
            status = Reversal.AMBIGUOUS_CREDIT
        elif s >= 2:
            status = Reversal.CONTESTED
        else:
            others = 0
            if s == 1:
                key = (p.supplier, p.amount, p.reference) if shared else (p.supplier, p.amount)
                credit = strong[key].only(low, high)
                c_low, c_high = credit.date - win, credit.date
                if shared:
                    others = count(pos_ref, key, c_low, c_high) + count(
                        pos_no_ref, (p.supplier, p.amount), c_low, c_high
                    )
                else:
                    others = count(pos_all, key, c_low, c_high)
                others -= 1  # p itself
            if others > 0:
                status = Reversal.CONTESTED
            elif not (is_aligned[p.id] and covered(p.date - win, p.date + win)):
                status = Reversal.INCOMPLETE
            elif s == 1:
                status = Reversal.MATCHED
            else:
                status = Reversal.NONE
        matched = credit.id if status is Reversal.MATCHED and credit is not None else None
        out[p.id] = (status, s, w, matched)
    return out
