"""The agent's tools (design §8): closed argument schemas and the evidence field maps.

Three tools and two ``query_payments`` templates. No tool takes a tenant, a case, a
revision, free text, SQL, a sort or a raw UUID: ``member_detail`` takes only a payment ref
already issued in this run. Each template is named here and held as SQL by the adapter.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from uuid import UUID

from spa.agent.ports import AgentRefusal
from spa.domain.evidence import EvidenceKind, to_minor

ARGS_BYTES = 1024
"""Raw arguments larger than this are refused before they are parsed."""


@dataclass(frozen=True, slots=True)
class Template:
    """One fixed read.

    Attributes:
        name (str): The adapter's template name.
        kind (EvidenceKind): What each row becomes.
        cap (int): The most rows one call may release.
        takes_ref (bool): Whether it takes a ``payment_ref``.
    """

    name: str
    kind: EvidenceKind
    cap: int
    takes_ref: bool = False


@dataclass(frozen=True, slots=True)
class Request:
    """A validated call: the template and, for ``member_detail``, the ref.

    Attributes:
        template (Template): The read.
        payment_ref (str | None): The payment ref, still to be checked against the run's.
    """

    template: Template
    payment_ref: str | None = None


_CASE = Template("get_case", EvidenceKind.CASE, 1)
_FLAGS = Template("list_case_flags", EvidenceKind.FLAG, 50)
_PAYMENTS = {
    "case_members": Template("case_members", EvidenceKind.MEMBER, 50),
    "member_detail": Template("member_detail", EvidenceKind.MEMBER, 1, takes_ref=True),
}
TOOLS = frozenset({"get_case", "list_case_flags", "query_payments"})
"""The allow-list."""


def _strict(raw: str) -> Any:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        keys = [k for k, _ in pairs]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate key")
        return dict(pairs)

    def no_constant(name: str) -> Any:
        raise ValueError(name)

    return json.loads(raw, object_pairs_hook=unique, parse_constant=no_constant)


def parse(tool: str, raw_args: str) -> Request | None:
    """Validate a known tool's raw arguments against its closed schema.

    Args:
        tool (str): A name in :data:`TOOLS`.
        raw_args (str): The model's arguments, as sent.

    Returns:
        Request | None: The call, or None for anything outside the schema.
    """
    try:
        if len(raw_args.encode("utf-8")) > ARGS_BYTES:
            return None
        args = _strict(raw_args)
    except ValueError:  # including UnicodeError: a lone surrogate has no UTF-8 form
        return None
    if not isinstance(args, dict):
        return None
    if tool == "get_case":
        return Request(_CASE) if not args else None
    if tool == "list_case_flags":
        return Request(_FLAGS) if not args else None
    name = args.get("template")
    template = _PAYMENTS.get(name) if isinstance(name, str) else None
    if template is None:
        return None
    if not template.takes_ref:
        return Request(template) if args.keys() == {"template"} else None
    ref = args.get("payment_ref")
    if args.keys() != {"template", "payment_ref"} or not isinstance(ref, str):
        return None
    return Request(template, ref)


def scoped_args(request: Request, payments: Mapping[str, UUID]) -> dict[str, UUID] | AgentRefusal:
    """The template's arguments, with the payment ref resolved within the run's own refs.

    Args:
        request (Request): A validated call.
        payments (Mapping[str, UUID]): The payment refs issued so far, to payment ids.

    Returns:
        dict[str, UUID] | AgentRefusal: The arguments, or ``out_of_scope`` for a ref this
        run never issued (another case's, another tenant's, or made up).
    """
    if request.payment_ref is None:
        return {}
    payment = payments.get(request.payment_ref)
    return AgentRefusal.OUT_OF_SCOPE if payment is None else {"payment_id": payment}


def _minor(value: Any) -> int:
    if not isinstance(value, Decimal):
        raise TypeError("an amount must be read as a Decimal")
    return to_minor(value)


@dataclass(frozen=True, slots=True)
class Draft:
    """A row mapped to its evidence content, not yet sealed.

    Attributes:
        source_binding (dict[str, Any]): What re-reads it.
        fields (dict[str, Any]): The fields, money in minor units.
        provenance (str): Its own class (a flag takes the whole case's).
        restricted_class (str): Its restricted class.
        extra (tuple[str | None, ...]): Other classes that must also be SYNTHETIC (a
            member's linked credit).
    """

    source_binding: dict[str, Any]
    fields: dict[str, Any]
    provenance: str
    restricted_class: str
    extra: tuple[str | None, ...] = ()


def draft(kind: EvidenceKind, row: Mapping[str, Any], case_provenance: str) -> Draft:
    """Map one view row to its evidence content (design §8.2, API-visible fields only).

    Args:
        kind (EvidenceKind): The row's kind.
        row (Mapping[str, Any]): A row of ``agent_case``, ``agent_member`` or ``agent_flag``.
        case_provenance (str): The whole case's provenance, from the same transaction.

    Returns:
        Draft: The content to seal.
    """
    if kind is EvidenceKind.CASE:
        return Draft(
            {"case_id": row["case_id"], "revision_no": row["revision_no"]},
            {
                "family": row["family"],
                "severity": row["severity"],
                "amount": _minor(row["amount"]),
                "n": row["n"],
                "exposure": _minor(row["exposure"]),
                "reasons": list(row["reasons"]),
            },
            row["provenance"],
            row["restricted_class"],
        )
    if kind is EvidenceKind.MEMBER:
        payment: UUID = row["payment_id"]
        return Draft(
            {
                "payment_id": payment,
                "manifest_id": row["manifest_id"],
                "record_number": row["record_number"],
            },
            {
                "role": row["role"],
                "gross": _minor(row["gross"]),
                "payment_date": row["payment_date"],
                "source": row["source"],
                "period": row["period"],
                "record_number": row["record_number"],
                "reversal_status": row["reversal_status"],
                "reversal_source": row["reversal_source"],
                "credit_payment_id": row["credit_payment_id"],
                "supplier_name": row["supplier_name"],
            },
            row["provenance"],
            row["restricted_class"],
            # A linked credit counts toward the case (D1-A), and so does a class without one.
            (row["credit_provenance"],)
            if row["credit_payment_id"] is not None or row["credit_provenance"] is not None
            else (),
        )
    return Draft(
        {
            "case_id": row["case_id"],
            "revision_no": row["revision_no"],
            "pair_key": row["pair_key"],
        },
        {
            "pair_key": row["pair_key"],
            "rule": row["rule"],
            "disposition": row["disposition"],
            "earlier_payment_id": row["earlier_payment_id"],
            "later_payment_id": row["later_payment_id"],
            "reversal_status": row["reversal_status"],
            "credit_payment_id": row["credit_payment_id"],
            "severity": row["severity"],
        },
        case_provenance,
        row["restricted_class"],
    )
