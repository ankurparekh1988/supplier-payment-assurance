"""``draft/2``: the model's answer as typed claims over refs, with no free text anywhere.

Every string in a draft is a closed code, a ref, a claim id or a closed path. The schema
is offered to the model as its strict response format, and :func:`parse` enforces it
again on whatever comes back: an extra key, an unknown code or a bound exceeded is a
schema failure, whatever the text says.
"""

import json
import re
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
    "credit_matched": ("reversal", "credit"),
    "no_credit": ("reversal",),
    "case_severity": ("severity",),
    "case_status": ("status",),
    "case_exposure": ("exposure",),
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
}
STANCE: Final = {
    "same_gross": SUPPORTS, "different_gross": CHALLENGES,
    "same_supplier_text": SUPPORTS, "different_supplier_text": CHALLENGES,
    "same_source_period": SUPPORTS, "different_source_period": CHALLENGES,
    "date_gap": CONTEXT, "flagged_pair": SUPPORTS, "credit_matched": CHALLENGES,
    "no_credit": CONTEXT, "case_severity": CONTEXT, "case_status": CONTEXT,
    "case_exposure": CONTEXT,
}  # fmt: skip
PREDICATES: Final = tuple(STANCE)
PATHS: Final = (
    "family", "revision", "severity", "amount", "n", "exposure", "reasons", "status",
    "role", "gross", "date", "source", "period", "record", "reversal", "supplier_text",
    "credit", "rule", "disposition", "earlier", "later",
)  # fmt: skip
"""Every field a value may name: the case's, a member's and a flag's."""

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
}
BOUNDS: Final = {"claims": 8, "missing": 4, "next_steps": 4, "reasoning": 4, "limitations": 4}


@dataclass(frozen=True, slots=True)
class Value:
    """A value a claim cites: a ref and one of its fields."""

    ref: str
    path: str


@dataclass(frozen=True, slots=True)
class Claim:
    """One typed claim."""

    id: str
    predicate: str
    subject: str
    object: str | None
    values: tuple[Value, ...]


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
    """A parsed ``draft/2``."""

    assessment: str
    claims: tuple[Claim, ...]
    missing: tuple[Item, ...]
    next_steps: tuple[Item, ...]
    reasoning: tuple[Reason, ...]
    limitations: tuple[str, ...]


def _string(enum: Any) -> dict[str, Any]:
    return {"type": "string", "enum": list(enum)}


_REF = {"type": "string", "pattern": f"^{REF.pattern}$"}
_ID = {"type": "string", "pattern": f"^{CLAIM_ID.pattern}$"}


def _object(properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def _array(items: dict[str, Any], key: str, minimum: int = 0) -> dict[str, Any]:
    return {"type": "array", "items": items, "minItems": minimum, "maxItems": BOUNDS.get(key, 2)}


def _claims(letter: str, paired: bool) -> dict[str, Any]:
    """The claims about one kind of subject: their predicates, object and paths.

    ``enum``, ``null`` and ``anyOf`` are what strict mode documents; Azure lists ``pattern``
    and array bounds as unsupported, so :func:`parse` and the validator still check those.
    """
    table = PAIR_PATHS if paired else SINGLE_PATHS
    names = [p for p in table if SUBJECT_LETTER[p] == letter]
    ref = {"type": "string", "pattern": f"^{letter}[0-9]{{1,3}}$"}
    paths = dict.fromkeys(path for name in names for path in table[name])
    return _object(
        {
            "id": _ID,
            "predicate": _string(names),
            "subject": ref,
            "object": ref if paired else {"type": "null"},
            "values": {
                "type": "array",
                "items": _object({"ref": ref, "path": _string(paths)}),
                "minItems": 1,
                "maxItems": 4,
            },
        }
    )


DRAFT_SCHEMA: Final = _object(
    {
        "assessment": _string(ASSESSMENTS),
        "claims": _array(
            {"anyOf": [_claims("p", True), *(_claims(x, False) for x in ("f", "p", "c"))]},
            "claims",
        ),
        "missing": _array(_object({"code": _string(MISSING), "subject": _REF}), "missing"),
        "next_steps": _array(_object({"code": _string(NEXT_STEPS), "subject": _REF}), "next_steps"),
        "reasoning": _array(
            _object({"code": _string(REASONS), "claims": _array(_ID, "pair", minimum=1)}),
            "reasoning",
        ),
        "limitations": _array(_string(LIMITATIONS), "limitations"),
    }
)
"""The strict response format offered to the model."""


class SchemaError(ValueError):
    """The text is not a ``draft/2``."""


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


def _list(value: Any, key: str, low: int = 0, high: int | None = None) -> list[Any]:
    top = BOUNDS[key] if high is None else high
    if not isinstance(value, list) or not low <= len(value) <= top:
        raise SchemaError("wrong list")
    return value


def _claim(raw: Any) -> Claim:
    c = _keys(raw, ("id", "predicate", "subject", "object", "values"))
    obj = None if c["object"] is None else _match(c["object"], REF)
    values = tuple(
        Value(_match(v["ref"], REF), _closed(v["path"], PATHS))
        for v in (_keys(x, ("ref", "path")) for x in _list(c["values"], "claims", 1, 4))
    )
    return Claim(
        _match(c["id"], CLAIM_ID), _closed(c["predicate"], PREDICATES),
        _match(c["subject"], REF), obj, values,
    )  # fmt: skip


def _item(raw: Any, codes: Any) -> Item:
    i = _keys(raw, ("code", "subject"))
    return Item(_closed(i["code"], codes), _match(i["subject"], REF))


def parse(text: str) -> Draft:
    """Parse the model's text as a strict ``draft/2``.

    Args:
        text (str): The response text.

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
                tuple(_match(k, CLAIM_ID) for k in _list(r["claims"], "reasoning", 1, 2)),
            )
            for r in (_keys(x, ("code", "claims")) for x in _list(d["reasoning"], "reasoning"))
        )
        return Draft(
            _closed(d["assessment"], ASSESSMENTS),
            tuple(_claim(c) for c in _list(d["claims"], "claims")),
            tuple(_item(m, MISSING) for m in _list(d["missing"], "missing")),
            tuple(_item(n, NEXT_STEPS) for n in _list(d["next_steps"], "next_steps")),
            reasoning,
            tuple(_closed(x, LIMITATIONS) for x in _list(d["limitations"], "limitations")),
        )
    except (KeyError, TypeError) as exc:
        raise SchemaError("malformed") from exc
