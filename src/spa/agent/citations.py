"""The draft validator: every claim cited, visible, bound to its pair and true.

The steps run in order and the first that fails decides: schema, identifiers, source,
visibility, binding (with the pair rule), truth, the rule lookup's outcome, missing facts,
completeness and one-sidedness, then reasoning. A failure keeps only closed codes, where it
failed and the text's digest, never the text. Values are always read from the manifest of
the request that produced the draft, never from the model, so a claim is judged on what the
model was shown.
"""

import hashlib
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from uuid import UUID

from spa.agent.draft import (
    CHALLENGES,
    MISSING_FIELDS,
    PAIR_PATHS,
    PROCEDURE_GAP,
    REASONS,
    SINGLE_PATHS,
    STANCE,
    SUBJECT_LETTER,
    SUPPORTS,
    Claim,
    Draft,
    Item,
    SchemaError,
    citations,
    parse,
)
from spa.agent.pack import ModelInputManifest
from spa.domain.evidence import BINDING_KEYS, Evidence, EvidenceKind, verify

FAILURES = (
    "schema", "identifiers", "subject", "object", "source", "visibility", "binding", "pair",
    "truth", "procedure", "missing_subject", "missing_present", "completeness", "one_sided",
    "reasoning",
)  # fmt: skip
"""The closed failure codes, stored on the run; never text.

``binding`` is only in runs before ``draft/3``, when the model named each claim's fields.
``procedure`` is a rule lookup's outcome misstated: a found rule left uncited, or the gap
unstated, or stated when no lookup came back empty.
"""

Pair = tuple[str, str]
"""A flag pair's earlier and later member refs."""

MONEY_PATHS = ("amount", "exposure", "gross")
"""The paths shown as GBP money, each named as its source field."""
KINDS = {
    "c": EvidenceKind.CASE, "p": EvidenceKind.MEMBER, "f": EvidenceKind.FLAG,
    "r": EvidenceKind.CLAUSE,
}  # fmt: skip
"""The evidence kind behind each ref letter."""
SUPPLIER_COMPARISONS = ("same_supplier_text", "different_supplier_text")
"""The claims that compare supplier text, so a draft can't also say it never did."""


@dataclass(frozen=True, slots=True)
class Invalid:
    """A refused draft: its failure codes and its text's digest only.

    Attributes:
        codes (tuple[str, ...]): The failing step's codes (:data:`FAILURES`).
        digest (str): SHA-256 of the raw text.
        at (str | None): Where it failed: a claim id, or ``missing[0]``-style for an item
            or a reason; None for a rule about the whole draft, or off-schema text.
    """

    codes: tuple[str, ...]
    digest: str
    at: str | None = None


@dataclass(frozen=True, slots=True)
class Valid:
    """A draft that passed every step, with what rendering reads.

    Attributes:
        draft (Draft): The draft.
        shown (ModelInputManifest): The producing request's manifest.
        registered (Mapping[str, Evidence]): The run's evidence, by id.
        status (str): The binding's checked case status.
        digest (str): SHA-256 of the raw text.
    """

    draft: Draft
    shown: ModelInputManifest
    registered: Mapping[str, Evidence]
    status: str
    digest: str


class _FailedError(Exception):
    def __init__(self, code: str, at: str | None) -> None:
        super().__init__(code)
        self.code = code
        self.at = at


def _require(ok: bool, code: str, at: str | None = None) -> None:
    if not ok:
        raise _FailedError(code, at)


def pairs(shown: ModelInputManifest) -> dict[str, Pair]:
    """Each flag's pair in the manifest, by flag ref (only flags with both ends shown)."""
    ends: dict[str, dict[str, str]] = {}
    for r in shown.relations:
        ends.setdefault(r.flag, {})[r.role] = r.member
    return {f: (e["earlier"], e["later"]) for f, e in ends.items() if len(e) == 2}


def pairs_of(claim: Claim, shown: ModelInputManifest) -> set[Pair]:
    """The flag pairs a claim is about: its own pair, its flag's, or its member's."""
    flags = pairs(shown)
    if claim.predicate in PAIR_PATHS and claim.object is not None:
        pair = (claim.subject, claim.object)
        return {pair} if pair in flags.values() else set()
    if claim.predicate == "flagged_pair":
        return {flags[claim.subject]} if claim.subject in flags else set()
    if SUBJECT_LETTER[claim.predicate] == "p":
        return {p for p in flags.values() if claim.subject in p}
    return set()


def _values(draft: Draft) -> Iterator[tuple[Claim, str, str]]:
    for c in draft.claims:
        for ref, path in citations(c):
            yield c, ref, path


def _identifiers(draft: Draft) -> None:
    ids = [c.id for c in draft.claims]
    _require(len(ids) == len(set(ids)), "identifiers")
    by_id = {c.id: c for c in draft.claims}
    seen: set[tuple[str, frozenset[tuple[str, str | None]]]] = set()
    for r in draft.reasoning:
        _require(len(r.claims) == len(set(r.claims)), "identifiers")
        _require(all(k in by_id for k in r.claims), "identifiers")
        key = (r.code, frozenset((by_id[k].subject, by_id[k].object) for k in r.claims))
        _require(key not in seen, "identifiers")
        seen.add(key)


def _shape(draft: Draft) -> None:
    """Each claim's refs fit its predicate, so what it cites can be derived."""
    for c in draft.claims:
        letter, paired = SUBJECT_LETTER[c.predicate], c.predicate in PAIR_PATHS
        refs = [c.subject] if c.object is None or not paired else [c.subject, c.object]
        _require(all(r[0] == letter for r in refs), "subject", c.id)
        _require((c.object is not None) == paired, "object", c.id)


def _evidence(
    ref: str,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    at: str | None = None,
) -> Evidence:
    """The one registered, sealed row behind ``ref`` in every request of the run."""
    entries = [e for shown in manifests.values() for e in shown.entries]
    ids = {e.evidence_id for e in entries if e.ref == ref}
    _require(len(ids) == 1, "source", at)
    (evidence_id,) = ids
    # A row backs exactly one ref; text slots share their member's row and are not refs here.
    sharing = {e.ref for e in entries if e.evidence_id == evidence_id and e.ref[0] in KINDS}
    _require(sharing == {ref}, "source", at)
    evidence = registered.get(evidence_id)
    _require(evidence is not None and verify(evidence), "source", at)
    assert evidence is not None  # noqa: S101 - required just above
    _require(evidence.kind == KINDS.get(ref[0]), "source", at)
    _require(set(evidence.source_binding) == BINDING_KEYS[evidence.kind], "source", at)
    return evidence


def _source(
    draft: Draft,
    manifests: Mapping[int, ModelInputManifest],
    request_no: int,
    registered: Mapping[str, Evidence],
) -> None:
    # Refs are stable across a run's requests; the producing request is looked at first.
    ordered = [manifests[n] for n in sorted(manifests, key=lambda n: n != request_no)]
    for c, ref, path in _values(draft):
        evidence = _evidence(ref, manifests, registered, c.id)
        entry = next((e for m in ordered if (e := m.entry(ref, path)) is not None), None)
        if entry is not None and path in MONEY_PATHS:
            sealed = evidence.fields.get(path)
            _require(type(entry.displayed) is int and entry.displayed == sealed, "source", c.id)


def _endpoints(
    draft: Draft,
    shown: ModelInputManifest,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
) -> None:
    # Rendering names these payments by their source identity, though no value cites them.
    flags = pairs(shown)
    refs = {
        m for c in draft.claims if c.predicate == "flagged_pair" for m in flags.get(c.subject, ())
    }
    refs |= {i.subject for i in (*draft.missing, *draft.next_steps) if i.subject[0] == "p"}
    for ref in sorted(refs):
        _evidence(ref, manifests, registered)


def _shown_ref(shown: ModelInputManifest, ref: str) -> bool:
    return any(e.ref == ref for e in shown.entries) or any(
        ref in (r.flag, r.member) for r in shown.relations
    )


def _visible(shown: ModelInputManifest, ref: str, path: str) -> bool:
    if path == "status":
        return ref.startswith("c") and _shown_ref(shown, ref)  # the binding's own status
    if path in ("earlier", "later"):
        return any((r.flag, r.role) == (ref, path) for r in shown.relations)
    return shown.entry(ref, path) is not None


def _visibility(
    draft: Draft, shown: ModelInputManifest | None, run_id: UUID, request_no: int
) -> ModelInputManifest:
    _require(shown is not None, "visibility")
    assert shown is not None  # noqa: S101 - required just above
    _require((shown.run_id, shown.request_no) == (run_id, request_no), "visibility")
    for c in draft.claims:
        refs = [c.subject] if c.object is None else [c.subject, c.object]
        _require(all(_shown_ref(shown, r) for r in refs), "visibility", c.id)
    for c, ref, path in _values(draft):
        _require(_visible(shown, ref, path), "visibility", c.id)
    for name, items in (("missing", draft.missing), ("next_steps", draft.next_steps)):
        for i, item in enumerate(items):
            _require(_shown_ref(shown, item.subject), "visibility", f"{name}[{i}]")
    return shown


def _pair_rule(draft: Draft, shown: ModelInputManifest) -> None:
    flags = pairs(shown)
    for c in draft.claims:
        if c.predicate in PAIR_PATHS:
            # Distinct members: exactly one flag's earlier and later.
            _require((c.subject, c.object) in flags.values(), "pair", c.id)
        elif SUBJECT_LETTER[c.predicate] == "p":
            _require(bool(pairs_of(c, shown)), "pair", c.id)


def _displayed(shown: ModelInputManifest, ref: str, path: str) -> Any:
    entry = shown.entry(ref, path)
    return None if entry is None else entry.displayed


def _gbp(c: Claim, shown: ModelInputManifest) -> bool:
    entries = [shown.entry(r, p) for r, p in citations(c) if p in MONEY_PATHS]
    return all(e is not None and (e.type, e.unit) == ("money", "GBP") for e in entries)


def _holds(c: Claim, shown: ModelInputManifest, status: str) -> bool:
    if not _gbp(c, shown):
        return False  # a wrong money type or unit
    s, o = c.subject, c.object
    if c.predicate in PAIR_PATHS:
        assert o is not None  # noqa: S101 - the shape step required it
        left = [_displayed(shown, s, p) for p in PAIR_PATHS[c.predicate]]
        right = [_displayed(shown, o, p) for p in PAIR_PATHS[c.predicate]]
        if None in left or None in right:
            return False  # an unknown fact proves nothing
        if c.predicate == "date_gap":
            return True
        return (left == right) == c.predicate.startswith("same_")
    if c.predicate == "flagged_pair":
        return s in pairs(shown)
    if c.predicate == "credit_matched":
        return bool(_displayed(shown, s, "reversal") == "MATCHED")
    if c.predicate == "no_credit":
        return bool(_displayed(shown, s, "reversal") == "NONE")
    if c.predicate == "case_status":
        return bool(status)
    if c.predicate == "rule_in_force":
        return _displayed(shown, s, "effective_from") is not None
    return _displayed(shown, s, SINGLE_PATHS[c.predicate][0]) is not None


def _day(value: Any) -> date | None:
    return None if value is None else date.fromisoformat(str(value))


def _rule_true(
    c: Claim,
    shown: ModelInputManifest,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
) -> None:
    """A rule claim's clause was found for a shown payment, and was in force on its date.

    Read from the sealed rows, not only the manifest: the clause's own payment must be the
    payment its ref is shown for, and that payment's date inside the version's window.
    """
    if c.predicate != "rule_in_force":
        return
    clause = _evidence(c.subject, manifests, registered, c.id)
    ref = _displayed(shown, c.subject, "payment")
    _require(isinstance(ref, str) and ref[:1] == "p" and _shown_ref(shown, ref), "truth", c.id)
    member = _evidence(ref, manifests, registered, c.id)
    g, m = clause.fields, member.fields
    _require(g.get("payment_id") == member.source_binding["payment_id"], "truth", c.id)
    paid, start, end = (
        _day(m.get("payment_date")),
        _day(g["effective_from"]),
        _day(g["effective_to"]),
    )
    _require(paid is not None and start is not None and start <= paid, "truth", c.id)
    assert paid is not None  # noqa: S101 - required just above
    _require(end is None or paid < end, "truth", c.id)


def _procedure(draft: Draft, shown: ModelInputManifest) -> None:
    """The lookup's outcome as it was: each found rule cited, the gap stated only if real."""
    found = any(lookup.found for lookup in shown.lookups)
    gap = any(not lookup.found for lookup in shown.lookups)
    _require((PROCEDURE_GAP in draft.limitations) == gap, "procedure")
    cited = {c.subject for c in draft.claims if c.predicate == "rule_in_force"}
    rules = {e.ref for e in shown.entries if e.ref.startswith("r")}
    _require(not found or (bool(rules) and rules <= cited), "procedure")


def signals(pair: Pair, shown: ModelInputManifest) -> set[tuple[str, str, str | None]]:
    """The pair's supporting and challenging signals, derived from its manifest facts.

    A substantive draft about the pair must claim each one on the other side.
    """
    e, lt = pair
    found: set[tuple[str, str, str | None]] = set()
    for same, different in (
        ("same_gross", "different_gross"),
        ("same_supplier_text", "different_supplier_text"),
        ("same_source_period", "different_source_period"),
    ):
        paths = PAIR_PATHS[same]
        left = [_displayed(shown, e, p) for p in paths]
        right = [_displayed(shown, lt, p) for p in paths]
        if None not in left and None not in right:
            found.add((same if left == right else different, e, lt))
    for m in pair:
        if _displayed(shown, m, "reversal") == "MATCHED":
            found.add(("credit_matched", m, None))
    return found


def _completeness(draft: Draft, shown: ModelInputManifest) -> None:
    if draft.assessment == "undetermined":
        _require(bool(draft.missing or draft.limitations), "completeness")
        return
    stance = SUPPORTS if draft.assessment == "possible_duplicate" else CHALLENGES
    opposing = CHALLENGES if stance == SUPPORTS else SUPPORTS
    matching = [c for c in draft.claims if STANCE[c.predicate] == stance and pairs_of(c, shown)]
    _require(bool(matching), "completeness")
    named = {
        p for c in draft.claims if STANCE[c.predicate] != "context" for p in pairs_of(c, shown)
    }
    claimed = {(c.predicate, c.subject, c.object) for c in draft.claims}
    for pair in named:
        for signal in signals(pair, shown):
            if STANCE[signal[0]] == opposing:
                _require(signal in claimed, "one_sided")


def _reasoning(draft: Draft, shown: ModelInputManifest) -> None:
    by_id = {c.id: c for c in draft.claims}
    for i, r in enumerate(draft.reasoning):
        cited = [by_id[k] for k in r.claims]
        required, _ = REASONS[r.code]
        at = f"reasoning[{i}]"
        _require(sorted(c.predicate for c in cited) == sorted(required), "reasoning", at)
        common = set.intersection(*(pairs_of(c, shown) for c in cited))
        _require(bool(common), "reasoning", at)


def validate(
    raw: str,
    *,
    run_id: UUID,
    request_no: int,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    status: str,
) -> Valid | Invalid:
    """Validate the model's text as a cited ``draft/3`` for the request that produced it.

    Args:
        raw (str): The response text.
        run_id (UUID): The run.
        request_no (int): The request that produced the draft (1, or 2 for A5).
        manifests (Mapping[int, ModelInputManifest]): The run's manifests, by request.
        registered (Mapping[str, Evidence]): Every evidence row the run released.
        status (str): The binding's checked case status (never a later lookup).

    Returns:
        Valid | Invalid: The checked draft, or the first failing step's code.
    """
    digest = hashlib.sha256(raw.encode()).hexdigest()
    try:
        draft = parse(raw)
    except SchemaError:
        return Invalid(("schema",), digest)
    try:
        _identifiers(draft)
        _shape(draft)
        _source(draft, manifests, request_no, registered)
        shown = _visibility(draft, manifests.get(request_no), run_id, request_no)
        _endpoints(draft, shown, manifests, registered)
        _pair_rule(draft, shown)
        for c in draft.claims:
            _require(_holds(c, shown, status), "truth", c.id)
            _rule_true(c, shown, manifests, registered)
        compared = any(c.predicate in SUPPLIER_COMPARISONS for c in draft.claims)
        _require(not compared or "supplier_text_not_compared" not in draft.limitations, "truth")
        _procedure(draft, shown)
        fields = [
            (f"missing[{n}]", i.subject, MISSING_FIELDS[i.code])
            for n, i in enumerate(draft.missing)
            if i.code in MISSING_FIELDS
        ]
        # Each such field is a payment's: a case or flag can't be missing it.
        for at, ref, _ in fields:
            _require(ref[0] == "p", "missing_subject", at)
        for at, ref, f in fields:
            _require(_displayed(shown, ref, f) is None, "missing_present", at)
        _completeness(draft, shown)
        _reasoning(draft, shown)
    except _FailedError as failed:
        return Invalid((failed.code,), digest, failed.at)
    return Valid(draft, shown, registered, status, digest)


def _alone(
    one: Draft,
    shown: ModelInputManifest,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    run_id: UUID,
    request_no: int,
    status: str,
) -> None:
    """Every check one claim can fail on its own, in :func:`validate`'s order."""
    (c,) = one.claims
    _shape(one)
    _source(one, manifests, request_no, registered)
    _visibility(one, shown, run_id, request_no)
    _endpoints(one, shown, manifests, registered)
    _pair_rule(one, shown)
    _require(_holds(c, shown, status), "truth", c.id)
    _rule_true(c, shown, manifests, registered)


def holds_alone(
    claim: Claim,
    *,
    run_id: UUID,
    request_no: int,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    status: str,
) -> bool:
    """Whether one claim passes every check it can fail on its own, on this request.

    Args:
        claim (Claim): The claim.
        run_id (UUID): The run.
        request_no (int): The request it would be drafted from.
        manifests (Mapping[int, ModelInputManifest]): The run's manifests, by request.
        registered (Mapping[str, Evidence]): Every evidence row the run released.
        status (str): The binding's checked case status.

    Returns:
        bool: True if the claim is well formed, sourced, shown, on a flagged pair and true.
    """
    shown = manifests.get(request_no)
    if shown is None:
        return False
    one = Draft("undetermined", (claim,), (), (), (), ())
    try:
        _alone(one, shown, manifests, registered, run_id, request_no, status)
    except _FailedError:
        return False
    return True


Check = tuple[str, str | None]
"""One failing check: its code and where it failed (:attr:`Invalid.at`)."""


def _first(found: list[Check], step: Callable[[], object]) -> bool:
    try:
        step()
    except _FailedError as failed:
        found.append((failed.code, failed.at))
        return False
    return True


def diagnose(
    raw: str,
    *,
    run_id: UUID,
    request_no: int,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    status: str,
) -> tuple[Check, ...]:
    """Every failing check, for diagnosis: :func:`validate` stops at the first and decides.

    Each claim is checked alone up to its first failure, then each item, the rules about
    the whole draft, and each reason alone. A refused draft can then be fixed in one pass,
    not one rule at a time. Nothing here admits a draft.

    Args:
        raw (str): The response text.
        run_id (UUID): The run.
        request_no (int): The request that produced the draft.
        manifests (Mapping[int, ModelInputManifest]): The run's manifests, by request.
        registered (Mapping[str, Evidence]): Every evidence row the run released.
        status (str): The binding's checked case status.

    Returns:
        tuple[Check, ...]: The failures in that order; empty for a valid draft.
    """
    try:
        draft = parse(raw)
    except SchemaError:
        return (("schema", None),)
    found: list[Check] = []
    shown = manifests.get(request_no)
    if not _first(
        found,
        lambda: _visibility(
            replace(draft, claims=(), missing=(), next_steps=()), shown, run_id, request_no
        ),
    ):
        return tuple(found)  # fmt: skip
    assert shown is not None  # noqa: S101 - the visibility step required it
    _first(found, lambda: _identifiers(draft))
    empty = replace(draft, claims=(), missing=(), next_steps=(), reasoning=())
    for c in draft.claims:
        one = replace(empty, claims=(c,))

        def each(one: Draft = one) -> None:
            _alone(one, shown, manifests, registered, run_id, request_no, status)

        _first(found, each)
    lists = (("missing", draft.missing), ("next_steps", draft.next_steps))
    for name, listed in lists:
        for i, item in enumerate(listed):
            alone = (item,)
            only = (
                replace(empty, missing=alone)
                if name == "missing"
                else replace(empty, next_steps=alone)
            )
            at = f"{name}[{i}]"

            def items(
                only: Draft = only, at: str = at, item: Item = item, name: str = name
            ) -> None:
                try:
                    _visibility(only, shown, run_id, request_no)
                    _endpoints(only, shown, manifests, registered)
                except _FailedError as failed:
                    raise _FailedError(failed.code, at) from None
                if name == "missing" and item.code in MISSING_FIELDS:
                    _require(item.subject[0] == "p", "missing_subject", at)
                    shows = _displayed(shown, item.subject, MISSING_FIELDS[item.code])
                    _require(shows is None, "missing_present", at)

            _first(found, items)
    compared = any(c.predicate in SUPPLIER_COMPARISONS for c in draft.claims)
    unmarked = not compared or "supplier_text_not_compared" not in draft.limitations
    _first(found, lambda: _require(unmarked, "truth"))
    _first(found, lambda: _procedure(draft, shown))
    _first(found, lambda: _completeness(draft, shown))
    by_id = {c.id: c for c in draft.claims}
    for i, r in enumerate(draft.reasoning):
        # Each reason alone, at its own index: one dangling id hides no other failure.
        at = f"reasoning[{i}]"
        if not all(k in by_id for k in r.claims):
            found.append(("identifiers", at))
            continue

        only = replace(draft, reasoning=(r,))

        def reason(one: Draft = only, at: str = at) -> None:
            try:
                _reasoning(one, shown)
            except _FailedError as failed:
                raise _FailedError(failed.code, at) from None

        _first(found, reason)
    return tuple(found)
