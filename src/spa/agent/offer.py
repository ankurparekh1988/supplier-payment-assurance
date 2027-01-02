"""What a draft may say on one request, offered to the model; and the server's completion.

The server already knows which claims the shown facts make true: :func:`offer` builds every
one of them with the validator's own checks, and the reasoning codes, assessments and
missing items they support. The offered schema (:func:`offered_schema`) allows exactly
those values, so the model chooses among true statements and never composes one.
:func:`complete` then adds what the rules require and the model may leave out: every claim
a chosen reason cites, and every claim on the other side of the pairs the draft names.
:func:`spa.agent.citations.validate` still checks the completed draft before anything is
kept. The answer stays a ``draft/3``.
"""

import itertools
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

from spa.agent.citations import (
    SUPPLIER_COMPARISONS,
    Pair,
    holds_alone,
    pairs,
    pairs_of,
    signals,
)
from spa.agent.draft import (
    ASSESSMENTS,
    BOUNDS,
    CHALLENGES,
    DRAFT_SCHEMA,
    LIMITATIONS,
    MISSING,
    MISSING_FIELDS,
    NEXT_STEPS,
    PAIR_PATHS,
    PROCEDURE_GAP,
    REASONS,
    STANCE,
    SUPPORTS,
    Claim,
    Draft,
    Reason,
    SchemaError,
    array_of,
    closed_object,
    enum_of,
    parse,
)
from spa.agent.pack import ModelInputManifest
from spa.domain.evidence import Evidence

ALWAYS_STATED = ("no_invoice_data", "no_remittance_data")
"""Limitations every published record has: invoices and remittances are never published."""
SIDE = {"possible_duplicate": SUPPORTS, "likely_legitimate": CHALLENGES}
"""The stance each substantive assessment rests on."""
_CREDIT = ("credit_matched", "no_credit")
_CASE = ("case_severity", "case_status", "case_exposure")


@dataclass(frozen=True, slots=True)
class Offer:
    """What one request's draft may contain.

    Attributes:
        claims (tuple[Claim, ...]): Every claim that holds on the shown facts, ids ``k1``
            onwards.
        reasons (tuple[Reason, ...]): Each reasoning code those claims support, with them.
        assessments (tuple[str, ...]): The assessments some offered claim can support.
        missing (tuple[tuple[str, tuple[str, ...]], ...]): Each missing code and the
            payments it may name: a field's code only where that field is shown empty.
        payments (tuple[str, ...]): The payment refs shown, for next steps.
        gap (bool): Whether a rule lookup found nothing, so the draft states that gap.
    """

    claims: tuple[Claim, ...]
    reasons: tuple[Reason, ...]
    assessments: tuple[str, ...]
    missing: tuple[tuple[str, tuple[str, ...]], ...]
    payments: tuple[str, ...]
    gap: bool = False


def _candidates(shown: ModelInputManifest) -> list[tuple[str, str, str | None]]:
    """Every claim the shown refs could make, true or not, in a fixed order."""
    flags = pairs(shown)
    found: list[tuple[str, str, str | None]] = []
    for flag, (earlier, later) in flags.items():
        found += [(p, earlier, later) for p in PAIR_PATHS]
        found.append(("flagged_pair", flag, None))
    for member in sorted({m for pair in flags.values() for m in pair}):
        found += [(p, member, None) for p in _CREDIT]
    for case in sorted({e.ref for e in shown.entries if e.ref.startswith("c")}):
        found += [(p, case, None) for p in _CASE]
    for rule in dict.fromkeys(e.ref for e in shown.entries if e.ref.startswith("r")):
        found.append(("rule_in_force", rule, None))
    return list(dict.fromkeys(found))


def _reasons(claims: tuple[Claim, ...], shown: ModelInputManifest) -> tuple[Reason, ...]:
    found: list[Reason] = []
    for pair in dict.fromkeys(pairs(shown).values()):
        about = [c for c in claims if pair in pairs_of(c, shown)]
        for code, (required, _) in REASONS.items():
            # Every way the pair's claims can back the code: a credit reason once per payment.
            options = [[c for c in about if c.predicate == p] for p in required]
            for cited in itertools.product(*options):
                reason = Reason(code, tuple(c.id for c in cited))
                if len(set(reason.claims)) == len(cited) and reason not in found:
                    found.append(reason)
    return tuple(found)


def offer(
    shown: ModelInputManifest,
    *,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    run_id: UUID,
    request_no: int,
    status: str,
) -> Offer:
    """Everything the draft of this request may say, from the validator's own checks.

    Args:
        shown (ModelInputManifest): The manifest of the request that will draft.
        manifests (Mapping[int, ModelInputManifest]): The run's manifests, by request.
        registered (Mapping[str, Evidence]): Every evidence row the run released, by id.
        run_id (UUID): The run.
        request_no (int): The drafting request.
        status (str): The binding's checked case status.

    Returns:
        Offer: The true claims, their reasons and the allowed assessments and items.
    """
    true: list[Claim] = []
    for predicate, subject, obj in _candidates(shown):
        c = Claim(f"k{len(true) + 1}", predicate, subject, obj)
        if holds_alone(c, run_id=run_id, request_no=request_no, manifests=manifests,
                       registered=registered, status=status):  # fmt: skip
            true.append(c)
    claims = tuple(true)
    sides = {STANCE[c.predicate] for c in claims if pairs_of(c, shown)}
    assessments = tuple(a for a in ASSESSMENTS if a not in SIDE or SIDE[a] in sides)
    payments = tuple(sorted({e.ref for e in shown.entries if e.ref.startswith("p")}))
    missing = []
    for code in MISSING:
        field = MISSING_FIELDS.get(code)
        named = tuple(
            p for p in payments
            if field is None or (e := shown.entry(p, field)) is None or e.displayed is None
        )  # fmt: skip
        if named:
            missing.append((code, named))
    gap = any(not lookup.found for lookup in shown.lookups)
    return Offer(claims, _reasons(claims, shown), assessments, tuple(missing), payments, gap)


def _one(value: str | None) -> dict[str, Any]:
    return {"type": "null"} if value is None else enum_of([value])


def offered_schema(o: Offer) -> dict[str, Any]:
    """The strict response format for this request: only the offered values.

    Args:
        o (Offer): The request's offer.

    Returns:
        dict[str, Any]: A ``draft/3`` schema narrowed to the offer.
    """
    base = DRAFT_SCHEMA["properties"]
    claims = [
        closed_object({"predicate": enum_of([c.predicate]), "id": enum_of([c.id]),
                       "subject": enum_of([c.subject]), "object": _one(c.object)})
        for c in o.claims
    ]  # fmt: skip
    reasons = [
        closed_object({"code": enum_of([r.code]), "claims": array_of(enum_of(r.claims))})
        for r in o.reasons
    ]
    missing = [closed_object({"code": enum_of([c]), "subject": enum_of(s)}) for c, s in o.missing]
    steps = closed_object({"code": enum_of(NEXT_STEPS), "subject": enum_of(o.payments)})
    return closed_object({
        "assessment": enum_of(o.assessments),
        "claims": array_of({"anyOf": claims}) if claims else base["claims"],
        "missing": array_of({"anyOf": missing}) if missing else base["missing"],
        "next_steps": array_of(steps) if o.payments else base["next_steps"],
        "reasoning": array_of({"anyOf": reasons}) if reasons else base["reasoning"],
        "limitations": array_of(enum_of(LIMITATIONS if o.gap else _limitable())),
    })  # fmt: skip


def _limitable() -> tuple[str, ...]:
    # Without a gap, every code but the gap's: the request is as it was before rule lookups.
    return tuple(x for x in LIMITATIONS if x != PROCEDURE_GAP)


def _doc(d: Draft) -> dict[str, Any]:
    return {
        "assessment": d.assessment,
        "claims": [
            {"id": c.id, "predicate": c.predicate, "subject": c.subject, "object": c.object}
            for c in d.claims
        ],
        "missing": [{"code": i.code, "subject": i.subject} for i in d.missing],
        "next_steps": [{"code": i.code, "subject": i.subject} for i in d.next_steps],
        "reasoning": [{"code": r.code, "claims": list(r.claims)} for r in d.reasoning],
        "limitations": list(d.limitations),
    }


def _first[T](items: Sequence[T], key: str) -> tuple[T, ...]:
    return tuple(dict.fromkeys(items))[: BOUNDS[key]]


def _key(c: Claim) -> tuple[str, str, str | None]:
    return (c.predicate, c.subject, c.object)


class _Claims:
    """The draft's claims, extended by key: a claim already there keeps its own id."""

    def __init__(self, claims: tuple[Claim, ...]) -> None:
        self.claims = list(claims)
        self._ids = {_key(c): c.id for c in claims}

    def need(self, c: Claim) -> str:
        key = _key(c)
        if key not in self._ids:
            taken = {x.id for x in self.claims}
            # The offer's own id where it is free, so a reason's ids still name its claims.
            free = (
                c.id
                if c.id not in taken
                else next(f"k{n}" for n in range(1, 100) if f"k{n}" not in taken)
            )
            self.claims.append(replace(c, id=free))
            self._ids[key] = free
        return self._ids[key]


def _holds(r: Reason, claims: Mapping[str, Claim], shown: ModelInputManifest) -> bool:
    """Whether a reason already cites exactly its code's claims, about one pair."""
    if not all(k in claims for k in r.claims):
        return False
    cited = [claims[k] for k in r.claims]
    common = set.intersection(*(pairs_of(c, shown) for c in cited)) if cited else set()
    return sorted(c.predicate for c in cited) == sorted(REASONS[r.code][0]) and bool(common)


def _resolved(
    r: Reason, d: Draft, o: Offer, by_id: Mapping[str, Claim], shown: ModelInputManifest,
    have: _Claims,
) -> Reason:  # fmt: skip
    """The reason with any claim it lacks added, or as it came if that would be a guess.

    A reason that already holds is kept. Otherwise each cited id means the draft's claim,
    or failing that the offer's claim with that id; only an offered reason of the same
    code that contains all of them, and the only such one, completes it.
    """
    mine = {c.id: c for c in d.claims}
    if _holds(r, mine, shown):
        return r
    meant: set[tuple[str, str, str | None]] = set()
    for k in r.claims:
        claim = mine.get(k) or by_id.get(k)
        if claim is None:
            return r  # a dangling id names nothing to complete from
        meant.add(_key(claim))
    fits = [
        x for x in o.reasons
        if x.code == r.code and meant <= {_key(by_id[k]) for k in x.claims}
    ]  # fmt: skip
    if len(fits) != 1:
        return r  # none, or more than one: never guess the payment or pair
    return Reason(r.code, tuple(have.need(by_id[k]) for k in fits[0].claims))


def _named(claims: list[Claim], shown: ModelInputManifest) -> set[Pair]:
    return {p for c in claims if STANCE[c.predicate] != "context" for p in pairs_of(c, shown)}


def complete(raw: str, o: Offer, shown: ModelInputManifest) -> str:
    """The draft with what the rules require added, from the offer only.

    Each chosen reason cites the offered claims for its code, added if absent. A
    substantive assessment gets the offered claims on its own side if the draft has none,
    then each signal on the other side of a pair it names, so no draft is one-sided. Each
    pair's date gap is added whenever both dates are shown, and so are the limitations the
    published records always have (:data:`ALWAYS_STATED`), every rule a lookup found, and
    the gap when it found none. A limitation that supplier names
    weren't compared goes when a supplier claim is kept. Each list keeps its first distinct
    items up to its limit, since the offer allows more. A draft the validator would accept
    keeps its claims and reasons, gaining only those; anything this can't read is
    returned as it came, for the validator to refuse.

    Args:
        raw (str): The model's answer.
        o (Offer): The request's offer.
        shown (ModelInputManifest): The drafting request's manifest.

    Returns:
        str: The completed ``draft/3`` as JSON, or ``raw`` if it doesn't parse.
    """
    try:
        # The offer can hold more items than a draft may list: the limits apply below.
        d = parse(raw, bounds={"claims": BOUNDS["claims"]})
    except SchemaError:
        return raw
    have = _Claims(d.claims)
    by_id = {c.id: c for c in o.claims}
    reasons: list[Reason] = []
    for r in d.reasoning:
        fixed = _resolved(r, d, o, by_id, shown, have)
        if fixed not in reasons:
            reasons.append(fixed)
    side = SIDE.get(d.assessment)
    # Evidence for the assessment is the model's choice: a bare one stays bare and is refused.
    if side is not None:
        # Exactly the validator's one-sided rule: each opposing signal of a named pair.
        other = CHALLENGES if side == SUPPORTS else SUPPORTS
        owed = {x for pair in _named(have.claims, shown) for x in signals(pair, shown)}
        for c in o.claims:
            if STANCE[c.predicate] == other and _key(c) in owed:
                have.need(c)
    # The gap tells a copy days later from a payment a month on: it is always stated. A rule
    # found for the case is always cited, so the draft never hides which procedure applied.
    for c in o.claims:
        if c.predicate in ("date_gap", "rule_in_force"):
            have.need(c)
    compared = any(c.predicate in SUPPLIER_COMPARISONS for c in have.claims)
    # What the records and the lookup make true is stated; the rest is the model's, in order.
    required = ALWAYS_STATED + ((PROCEDURE_GAP,) if o.gap else ())
    kept = tuple(
        x for x in d.limitations
        if x != PROCEDURE_GAP and not (compared and x == "supplier_text_not_compared")
    )  # fmt: skip
    spare = BOUNDS["limitations"] - len(required)
    limitations: list[str] = []
    for x in dict.fromkeys(kept + required):
        if x in required or spare > 0:
            limitations.append(x)
            spare -= x not in required
    # Lists keep their first distinct items, in the model's order, up to each limit. Over
    # the claims limit the validator refuses it as off-schema: a claim is never dropped.
    done = Draft(
        d.assessment, tuple(have.claims), _first(d.missing, "missing"),
        _first(d.next_steps, "next_steps"), _first(reasons, "reasoning"),
        _first(limitations, "limitations"),
    )  # fmt: skip
    return json.dumps(_doc(done))
