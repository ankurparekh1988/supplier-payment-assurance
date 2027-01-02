"""``draft/3``: the model's answer as typed claims over refs, with no free text anywhere.

Every string in a draft is a closed code, a ref or a claim id. The schema
is offered to the model as its strict response format, and :func:`parse` enforces it
again on whatever comes back: an extra key, an unknown code or a bound exceeded is a
schema failure, whatever the text says. What each claim cites isn't the model's to say:
:func:`citations` derives it from the claim's predicate and refs.
"""

import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from spa.domain.facts import REF

CLAIM_ID: Final = re.compile(r"k[0-9]{1,2}")
ASSESSMENTS: Final = ("possible_duplicate", "likely_legitimate", "undetermined")

SUPPORTS, CHALLENGES, CONTEXT = "supports", "challenges", "context"
PAIR_PATHS: Final[dict[str, tuple[str, ...]]] = {
    "same_gross": ("gross",),
    "different_gross": ("gross",),
    "same_supplier_text": ("supplier_text",),
    "different_supplier_text": ("supplier_text",),
    "same_source_period": ("source", "period"),
    "different_source_period": ("source", "period"),
    "date_gap": ("date",),
}
"""The pair predicates: each compares these paths of the flag pair's two members."""
SINGLE_PATHS: Final[dict[str, tuple[str, ...]]] = {
    "flagged_pair": ("earlier", "later"),
    "credit_matched": ("reversal",),
    "no_credit": ("reversal",),
    "case_severity": ("severity",),
    "case_status": ("status",),
    "case_exposure": ("exposure",),
    "rule_in_force": ("payment", "effective_from", "effective_to"),
}
"""The other predicates: these paths of their subject alone."""
SUBJECT_LETTER: Final = {
    **dict.fromkeys(PAIR_PATHS, "p"),
    "flagged_pair": "f",
    "credit_matched": "p",
    "no_credit": "p",
    "case_severity": "c",
    "case_status": "c",
    "case_exposure": "c",
    "rule_in_force": "r",
}
STANCE: Final = {
    "same_gross": SUPPORTS, "different_gross": CHALLENGES,
    "same_supplier_text": SUPPORTS, "different_supplier_text": CHALLENGES,
    "same_source_period": SUPPORTS, "different_source_period": CHALLENGES,
    "date_gap": CONTEXT, "flagged_pair": SUPPORTS, "credit_matched": CHALLENGES,
    "no_credit": CONTEXT, "case_severity": CONTEXT, "case_status": CONTEXT,
    "case_exposure": CONTEXT, "rule_in_force": CONTEXT,
}  # fmt: skip
PREDICATES: Final = tuple(STANCE)
REASONS: Final[dict[str, tuple[tuple[str, ...], str]]] = {
    "same_amount_and_supplier": (
        ("same_gross", "same_supplier_text"),
        "Both payments have the same gross amount and the same published supplier name.",
    ),
    "same_source_and_period": (
        ("same_source_period",),
        "Both payments have the same source and period.",
    ),
    "flagged_by_rule": (("flagged_pair",), "The duplicate rule flagged this pair."),
    "amount_differs": (("different_gross",), "The gross amounts differ."),
    "supplier_differs": (("different_supplier_text",), "The published supplier names differ."),
    "separate_source_or_period": (
        ("different_source_period",),
        "The payments come from different sources or periods.",
    ),
    "credit_offsets": (("credit_matched",), "A matched credit offsets one of the payments."),
    "no_offsetting_credit": (("no_credit",), "No matching credit was found for this payment."),
}
"""Each reasoning code: exactly the predicates it cites, and its fixed sentence."""

MISSING: Final = {
    "invoice_reference": "Invoice reference",
    "remittance_evidence": "Remittance evidence",
    "bank_details": "Bank details",
    "purchase_order": "Purchase order",
    "payment_date": "Payment date",
    "credit_status": "Credit status",
}
MISSING_FIELDS: Final = {"payment_date": "date", "credit_status": "reversal"}
"""Missing codes that name a field the facts can hold: refused while it is shown."""
NEXT_STEPS: Final = {
    "request_invoice": "Request the invoice",
    "check_remittance": "Check the remittance advice",
    "confirm_bank_details": "Confirm the bank details",
    "contact_budget_holder": "Contact the budget holder",
}
LIMITATIONS: Final = {
    "no_invoice_data": "Invoice data is not part of the published records",
    "no_remittance_data": "Remittance data is not part of the published records",
    "supplier_text_not_compared": "Published supplier names were not compared",
    "single_source_only": "Only one published source was available",
    "no_procedure_rule": "No procedure rule in force was found for this payment",
}
PROCEDURE_GAP: Final = "no_procedure_rule"
"""Stated exactly when a rule lookup found nothing: the draft rests on payment facts only."""
BOUNDS: Final = {"claims": 16, "missing": 4, "next_steps": 4, "reasoning": 6, "limitations": 4}


@dataclass(frozen=True, slots=True)
class Claim:
    """One typed claim."""

    id: str
    predicate: str
    subject: str
    object: str | None


@dataclass(frozen=True, slots=True)
class Item:
    """A ``missing`` or ``next_steps`` item: a closed code about a ref."""

    code: str
    subject: str


@dataclass(frozen=True, slots=True)
class Reason:
    """A reasoning item: a closed code citing claims."""

    code: str
    claims: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Draft:
    """A parsed ``draft/3``."""

    assessment: str
    claims: tuple[Claim, ...]
    missing: tuple[Item, ...]
    next_steps: tuple[Item, ...]
    reasoning: tuple[Reason, ...]
    limitations: tuple[str, ...]


def enum_of(enum: Any) -> dict[str, Any]:
    """A strict string schema allowing only these values."""
    return {"type": "string", "enum": list(enum)}


# Azure's strict mode doesn't support ``pattern`` or array bounds, so none is offered: the
# prompt states a ref's and an id's form and each list's limit, and :func:`parse` enforces them.
_TEXT = {"type": "string"}


def closed_object(properties: dict[str, Any]) -> dict[str, Any]:
    """A strict object schema: every property required, no others."""
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def array_of(items: dict[str, Any]) -> dict[str, Any]:
    """An array schema, unbounded: strict mode offers no bounds."""
    return {"type": "array", "items": items}


def _claims(table: dict[str, tuple[str, ...]], other: dict[str, Any]) -> dict[str, Any]:
    """The claims of one table: their predicates and what they allow as an object.

    The predicate comes first, and no two variants share one, so it alone picks the variant.
    """
    return closed_object(
        {"predicate": enum_of(table), "id": _TEXT, "subject": _TEXT, "object": other}
    )


DRAFT_SCHEMA: Final = closed_object(
    {
        "assessment": enum_of(ASSESSMENTS),
        "claims": array_of(
            {"anyOf": [_claims(PAIR_PATHS, _TEXT), _claims(SINGLE_PATHS, {"type": "null"})]}
        ),
        "missing": array_of(closed_object({"code": enum_of(MISSING), "subject": _TEXT})),
        "next_steps": array_of(closed_object({"code": enum_of(NEXT_STEPS), "subject": _TEXT})),
        "reasoning": array_of(
            closed_object({"code": enum_of(REASONS), "claims": array_of(_TEXT)}),
        ),
        "limitations": array_of(enum_of(LIMITATIONS)),
    }
)
"""The strict response format offered to the model."""


class SchemaError(ValueError):
    """The text is not a ``draft/3``."""


def _keys(value: Any, names: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(names):
        raise SchemaError("wrong keys")
    return value


def _closed(value: Any, allowed: Any) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise SchemaError("not a closed code")
    return value


def _match(value: Any, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise SchemaError("not a ref or claim id")
    return value


def _list(
    value: Any, key: str, bounds: Mapping[str, int], low: int = 0, high: int | None = None
) -> list[Any]:
    top = bounds.get(key, sys.maxsize) if high is None else high
    if not isinstance(value, list) or not low <= len(value) <= top:
        raise SchemaError("wrong list")
    return value


def _claim(raw: Any) -> Claim:
    c = _keys(raw, ("id", "predicate", "subject", "object"))
    obj = None if c["object"] is None else _match(c["object"], REF)
    return Claim(
        _match(c["id"], CLAIM_ID), _closed(c["predicate"], PREDICATES),
        _match(c["subject"], REF), obj,
    )  # fmt: skip


def _item(raw: Any, codes: Any) -> Item:
    i = _keys(raw, ("code", "subject"))
    return Item(_closed(i["code"], codes), _match(i["subject"], REF))


def citations(claim: Claim) -> tuple[tuple[str, str], ...]:
    """The (ref, path) pairs a claim rests on, from the predicate tables.

    Args:
        claim (Claim): A claim whose subject and object fit its predicate.

    Returns:
        tuple[tuple[str, str], ...]: Each path, for every payment the claim compares.
    """
    paths = PAIR_PATHS.get(claim.predicate) or SINGLE_PATHS[claim.predicate]
    refs = [r for r in (claim.subject, claim.object) if r is not None]
    return tuple((ref, path) for path in paths for ref in refs)


def parse(text: str, *, bounds: Mapping[str, int] = BOUNDS) -> Draft:
    """Parse the model's text as a strict ``draft/3``.

    Args:
        text (str): The response text.
        bounds (Mapping[str, int]): Each list's limit; a list not named here has none.

    Returns:
        Draft: The draft.

    Raises:
        SchemaError: If anything is extra, missing, unknown or out of bounds.
    """
    try:
        raw = json.loads(text)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise SchemaError("not JSON") from exc
    d = _keys(raw, ("assessment", "claims", "missing", "next_steps", "reasoning", "limitations"))
    try:
        reasoning = tuple(
            Reason(
                _closed(r["code"], REASONS),
                tuple(_match(k, CLAIM_ID) for k in _list(r["claims"], "reasoning", bounds, 1, 2)),
            )
            for r in (
                _keys(x, ("code", "claims")) for x in _list(d["reasoning"], "reasoning", bounds)
            )
        )
        return Draft(
            _closed(d["assessment"], ASSESSMENTS),
            tuple(_claim(c) for c in _list(d["claims"], "claims", bounds)),
            tuple(_item(m, MISSING) for m in _list(d["missing"], "missing", bounds)),
            tuple(_item(n, NEXT_STEPS) for n in _list(d["next_steps"], "next_steps", bounds)),
            reasoning,
            tuple(_closed(x, LIMITATIONS) for x in _list(d["limitations"], "limitations", bounds)),
        )
    except (KeyError, TypeError) as exc:
        raise SchemaError("malformed") from exc
