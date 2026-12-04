"""An independent oracle for ``dup/1``: brute force over the written rule definitions.

Nothing here reuses the algorithm's indexes, blocking, state or window counts: every pair
and every credit relation is enumerated directly (O(n^2)), and the string predicates are
re-derived (an OSA dynamic programme, an explicit swap search). It is the reference the
detection algorithm must equal exactly (design §9, §14.3, §15.2).
"""

import calendar
import unicodedata
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from uuid import UUID

from spa.domain.duplicates import Row, Semantics, SlotState, SourcePolicy

_DROP = {
    "Zs",
    "Zl",
    "Zp",
    "Pc",
    "Pd",
    "Ps",
    "Pe",
    "Pi",
    "Pf",
    "Po",
    "Sm",
    "Sc",
    "Sk",
    "So",
    "Cc",
    "Cf",
}
_LEGAL = {"ltd", "plc", "llp"}
_WINDOW = {1: 92, 2: 92, 3: 14, 4: 14}


def fmt(ref: str | None) -> str | None:
    if ref is None:
        return None
    s = "".join(
        c for c in unicodedata.normalize("NFKC", ref).casefold()
        if unicodedata.category(c) not in _DROP
    )  # fmt: skip
    return s or None


def _nd(c: str) -> bool:
    return unicodedata.category(c) == "Nd"


def one_swap(a: str, b: str) -> bool:
    if len(a) != len(b) or len(a) > 64:
        return False
    return any(
        a[i] != a[i + 1]
        and not _nd(a[i])
        and not _nd(a[i + 1])
        and a[:i] + a[i + 1] + a[i] + a[i + 2 :] == b
        for i in range(len(a) - 1)
    )


def osa(a: str, b: str) -> int:
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def _touches_digit(a: str, b: str) -> bool:
    # Every way of making a into b with one edit; a digit edited in any of them excludes.
    edits: set[str] = set()
    if len(a) == len(b):
        for i in range(len(a)):
            for c in set(b):
                if a[:i] + c + a[i + 1 :] == b and c != a[i]:
                    edits |= {a[i], c}
        for i in range(len(a) - 1):
            if a[:i] + a[i + 1] + a[i] + a[i + 2 :] == b and a[i] != a[i + 1]:
                edits |= {a[i], a[i + 1]}
    else:
        long, short = (a, b) if len(a) > len(b) else (b, a)
        for i in range(len(long)):
            if long[:i] + long[i + 1 :] == short:
                edits.add(long[i])
    return any(_nd(c) for c in edits)


def alias(ka: str, kb: str) -> bool:
    if ka[:2] != kb[:2]:
        return False
    a, b = ka[2:], kb[2:]
    if min(len(a), len(b)) < 8 or osa(a, b) != 1 or _touches_digit(a, b):
        return False
    fa, fb = a.split(" ")[-1], b.split(" ")[-1]
    return not (fa != fb and (fa in _LEGAL or fb in _LEGAL))


def _end(p: date) -> date:
    return p.replace(day=calendar.monthrange(p.year, p.month)[1])


def _month_list(lo: date, hi: date) -> list[date]:
    out, y, m = [], lo.year, lo.month
    while (y, m) <= (hi.year, hi.month):
        out.append(date(y, m, 1))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


@dataclass
class Expected:
    pairs: dict[tuple[UUID, UUID], int]  # (earlier, later) -> rule
    below_floor: int
    below_amount: Decimal
    status: dict[UUID, tuple[str, int, int, UUID | None]]


def expected(
    policy: SourcePolicy,
    target_manifest: UUID,
    states: dict[date, SlotState],
    rows: list[Row],
    keys: dict[UUID, str],
) -> Expected:
    shared = policy.semantics is Semantics.SHARED_KEY

    def order(r: Row) -> tuple[date, date, int, str]:
        return (r.date, r.period, r.record, str(r.id))

    def aligned(r: Row) -> bool:
        return (
            r.period - timedelta(policy.a_back)
            <= r.date
            <= _end(r.period) + timedelta(policy.a_fwd)
        )

    def covered(lo: date, hi: date) -> bool:
        months = _month_list(lo - timedelta(policy.a_fwd), hi + timedelta(policy.a_back))
        return all(states.get(m) is SlotState.CURRENT_RESOLVED for m in months)

    pos = [r for r in rows if r.amount > 0]
    neg = [r for r in rows if r.amount < 0]
    target = [p for p in pos if p.manifest_id == target_manifest]

    def holds(rule: int, q: Row, p: Row) -> bool:
        if q.amount != p.amount:
            return False
        if rule == 4:
            kq, kp = keys.get(q.supplier), keys.get(p.supplier)
            return q.supplier != p.supplier and kq is not None and kp is not None and alias(kp, kq)
        if q.supplier != p.supplier:
            return False
        if rule == 3:
            return True
        if not shared or q.reference is None or p.reference is None:
            return False
        if rule == 1:
            return q.reference == p.reference
        fq, fp = fmt(q.reference), fmt(p.reference)
        if q.reference == p.reference or fq is None or fp is None:
            return False
        return fq == fp or one_swap(fp, fq)

    found: dict[tuple[UUID, UUID], int] = {}
    for p in target:
        for rule in (1, 2, 3, 4):
            cands = [
                q for q in pos
                if order(q) < order(p) and holds(rule, q, p)
            ]  # fmt: skip
            if not cands:
                continue
            q = max(cands, key=order)
            if (p.date - q.date).days > _WINDOW[rule]:
                continue
            k = (q.id, p.id)
            found[k] = min(found.get(k, 9), rule)
    by_id = {r.id: r for r in rows}
    below, amount = 0, Decimal("0.00")
    for k, rule in list(found.items()):
        if rule == 3 and by_id[k[1]].amount < Decimal("500.00"):
            below += 1
            amount += by_id[k[1]].amount
            del found[k]

    def base(p: Row, c: Row) -> bool:
        return (
            p.supplier == c.supplier and c.amount == -p.amount
            and p.date <= c.date <= p.date + timedelta(31)
        )  # fmt: skip

    def strong(p: Row, c: Row) -> bool:
        if not (base(p, c) and aligned(c)):
            return False
        return not shared or (p.reference is not None and p.reference == c.reference)

    def possible(p: Row, c: Row) -> bool:
        if not base(p, c) or strong(p, c):
            return False
        if not aligned(c):
            return (
                not shared
                or p.reference is None
                or c.reference is None
                or p.reference == c.reference
            )
        return shared and (p.reference is None or c.reference is None)

    def competes(p2: Row, c: Row) -> bool:
        # Any positive the credit could also reverse: matches ignoring alignment, and under
        # SHARED_KEY unless both references are present and different.
        if not base(p2, c):
            return False
        return (
            not shared or p2.reference is None or c.reference is None or p2.reference == c.reference
        )

    status: dict[UUID, tuple[str, int, int, UUID | None]] = {}
    for p in target:
        s = [c for c in neg if strong(p, c)]
        w = [c for c in neg if possible(p, c)]
        if w:
            st = "AMBIGUOUS_CREDIT"
        elif len(s) >= 2 or (len(s) == 1 and any(q.id != p.id and competes(q, s[0]) for q in pos)):
            st = "CONTESTED"
        elif not (aligned(p) and covered(p.date - timedelta(31), p.date + timedelta(31))):
            st = "INCOMPLETE"
        elif len(s) == 1:
            st = "MATCHED"
        else:
            st = "NONE"
        status[p.id] = (st, len(s), len(w), s[0].id if st == "MATCHED" else None)
    return Expected(found, below, amount, status)
