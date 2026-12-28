"""The draft validator: every claim cited, visible, bound to its pair and true.

The steps run in order and the first that fails decides: schema, identifiers, source,
visibility, binding (with the pair rule), truth, missing facts, completeness and
one-sidedness, then reasoning. A failure keeps only closed codes and the text's digest,
never the text. Values are always read from the manifest of the request that produced
the draft, never from the model, so a claim is judged on what the model was shown.
"""

import hashlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from spa.agent.draft import (
    CHALLENGES,
    MISSING_FIELDS,
    PAIR_PATHS,
    REASONS,
    SINGLE_PATHS,
    STANCE,
    SUBJECT_LETTER,
    SUPPORTS,
    Claim,
    Draft,
    SchemaError,
    parse,
)
from spa.agent.pack import ModelInputManifest
from spa.domain.evidence import BINDING_KEYS, Evidence, EvidenceKind, verify

FAILURES = (
    "schema", "identifiers", "source", "visibility", "subject", "object", "binding", "pair",
    "truth", "missing_subject", "missing_present", "completeness", "one_sided", "reasoning",
)  # fmt: skip
"""The closed failure codes, stored on the run; never text."""

Pair = tuple[str, str]
"""A flag pair's earlier and later member refs."""

MONEY_PATHS = ("amount", "exposure", "gross")
"""The paths shown as GBP money, each named as its source field."""
KINDS = {"c": EvidenceKind.CASE, "p": EvidenceKind.MEMBER, "f": EvidenceKind.FLAG}
"""The evidence kind behind each ref letter."""
SUPPLIER_COMPARISONS = ("same_supplier_text", "different_supplier_text")
"""The claims that compare supplier text, so a draft can't also say it never did."""


@dataclass(frozen=True, slots=True)
class Invalid:
    """A refused draft: its failure codes and its text's digest only.

    Attributes:
        codes (tuple[str, ...]): The failing step's codes (:data:`FAILURES`).
        digest (str): SHA-256 of the raw text.
    """

    codes: tuple[str, ...]
    digest: str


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
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _require(ok: bool, code: str) -> None:
    if not ok:
        raise _FailedError(code)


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
        for v in c.values:
            yield c, v.ref, v.path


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


def _evidence(
    ref: str, manifests: Mapping[int, ModelInputManifest], registered: Mapping[str, Evidence]
) -> Evidence:
    """The one registered, sealed row behind ``ref`` in every request of the run."""
    entries = [e for shown in manifests.values() for e in shown.entries]
    ids = {e.evidence_id for e in entries if e.ref == ref}
    _require(len(ids) == 1, "source")
    (evidence_id,) = ids
    # A row backs exactly one ref; text slots share their member's row and are not refs here.
    sharing = {e.ref for e in entries if e.evidence_id == evidence_id and e.ref[0] in KINDS}
    _require(sharing == {ref}, "source")
    evidence = registered.get(evidence_id)
    _require(evidence is not None and verify(evidence), "source")
    assert evidence is not None  # noqa: S101 - required just above
    _require(evidence.kind == KINDS.get(ref[0]), "source")
    _require(set(evidence.source_binding) == BINDING_KEYS[evidence.kind], "source")
    return evidence


def _source(
    draft: Draft,
    manifests: Mapping[int, ModelInputManifest],
    request_no: int,
    registered: Mapping[str, Evidence],
) -> None:
    # Refs are stable across a run's requests; the producing request is looked at first.
    ordered = [manifests[n] for n in sorted(manifests, key=lambda n: n != request_no)]
    for _, ref, path in _values(draft):
        evidence = _evidence(ref, manifests, registered)
        entry = next((e for m in ordered if (e := m.entry(ref, path)) is not None), None)
        if entry is not None and path in MONEY_PATHS:
            sealed = evidence.fields.get(path)
            _require(type(entry.displayed) is int and entry.displayed == sealed, "source")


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
        _require(all(_shown_ref(shown, r) for r in refs), "visibility")
    for _, ref, path in _values(draft):
        _require(_visible(shown, ref, path), "visibility")
    for item in (*draft.missing, *draft.next_steps):
        _require(_shown_ref(shown, item.subject), "visibility")
    return shown


def _binding(draft: Draft, shown: ModelInputManifest) -> None:
    flags = pairs(shown)
    for c in draft.claims:
        letter = SUBJECT_LETTER[c.predicate]
        if c.predicate in PAIR_PATHS:
            # The pair rule: distinct members, exactly one flag's earlier and later.
            _require(c.object is not None and (c.subject, c.object) in flags.values(), "pair")
            assert c.object is not None  # noqa: S101 - required just above
            required = {(r, p) for p in PAIR_PATHS[c.predicate] for r in (c.subject, c.object)}
        else:
            _require(c.subject[0] == letter, "subject")
            _require(c.object is None, "object")
            if letter == "p":
                _require(bool(pairs_of(c, shown)), "pair")
            required = {(c.subject, p) for p in SINGLE_PATHS[c.predicate]}
        cited = [(v.ref, v.path) for v in c.values]
        _require(len(cited) == len(set(cited)) and set(cited) == required, "binding")


def _displayed(shown: ModelInputManifest, ref: str, path: str) -> Any:
    entry = shown.entry(ref, path)
    return None if entry is None else entry.displayed


def _gbp(c: Claim, shown: ModelInputManifest) -> bool:
    entries = [shown.entry(v.ref, v.path) for v in c.values if v.path in MONEY_PATHS]
    return all(e is not None and (e.type, e.unit) == ("money", "GBP") for e in entries)


def _holds(c: Claim, shown: ModelInputManifest, status: str) -> bool:
    if not _gbp(c, shown):
        return False  # a wrong money type or unit
    s, o = c.subject, c.object
    if c.predicate in PAIR_PATHS:
        assert o is not None  # noqa: S101 - the binding step required it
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
        matched = _displayed(shown, s, "reversal") == "MATCHED"
        return matched and _displayed(shown, s, "credit") is not None
    if c.predicate == "no_credit":
        return bool(_displayed(shown, s, "reversal") == "NONE")
    if c.predicate == "case_status":
        return bool(status)
    return _displayed(shown, s, SINGLE_PATHS[c.predicate][0]) is not None


def _signals(pair: Pair, shown: ModelInputManifest) -> set[tuple[str, str, str | None]]:
    """The pair's supporting and challenging signals, derived from its manifest facts."""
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
        for signal in _signals(pair, shown):
            if STANCE[signal[0]] == opposing:
                _require(signal in claimed, "one_sided")


def _reasoning(draft: Draft, shown: ModelInputManifest) -> None:
    by_id = {c.id: c for c in draft.claims}
    for r in draft.reasoning:
        cited = [by_id[k] for k in r.claims]
        required, _ = REASONS[r.code]
        _require(sorted(c.predicate for c in cited) == sorted(required), "reasoning")
        common = set.intersection(*(pairs_of(c, shown) for c in cited))
        _require(bool(common), "reasoning")


def validate(
    raw: str,
    *,
    run_id: UUID,
    request_no: int,
    manifests: Mapping[int, ModelInputManifest],
    registered: Mapping[str, Evidence],
    status: str,
) -> Valid | Invalid:
    """Validate the model's text as a cited ``draft/2`` for the request that produced it.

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
        _source(draft, manifests, request_no, registered)
        shown = _visibility(draft, manifests.get(request_no), run_id, request_no)
        _endpoints(draft, shown, manifests, registered)
        _binding(draft, shown)
        _require(all(_holds(c, shown, status) for c in draft.claims), "truth")
        compared = any(c.predicate in SUPPLIER_COMPARISONS for c in draft.claims)
        _require(not compared or "supplier_text_not_compared" not in draft.limitations, "truth")
        fields = [
            (i.subject, MISSING_FIELDS[i.code]) for i in draft.missing if i.code in MISSING_FIELDS
        ]
        # Each such field is a payment's: a case or flag can't be missing it.
        _require(all(ref[0] == "p" for ref, _ in fields), "missing_subject")
        _require(all(_displayed(shown, ref, f) is None for ref, f in fields), "missing_present")
        _completeness(draft, shown)
        _reasoning(draft, shown)
    except _FailedError as failed:
        return Invalid((failed.code,), digest)
    return Valid(draft, shown, registered, status, digest)
