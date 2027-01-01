"""The server's sentences for a checked draft: fixed templates, manifest values only.

Nothing the model wrote is shown. Each claim's sentence is filled from the values the
producing request displayed, and members are named by their API payment identity.
Supplier text is never rendered: a reader's own case response shows the names, and the
claim links to both payments. Source sentences say "source and period", never a file.
A rule claim shows its clause from the sealed row, labelled synthetic or published, with
its version's dates and, for published text, the licence and attribution.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from spa.agent.citations import Valid, pairs
from spa.agent.draft import LIMITATIONS, MISSING, NEXT_STEPS, REASONS, STANCE, Claim, Item
from spa.agent.ports import SYNTHETIC

LABEL = "AI-generated draft. Not a decision."


@dataclass(frozen=True, slots=True)
class Rendered:
    """A draft as the reader will see it.

    Attributes:
        assessment (str): The assessment code.
        claims (list[dict[str, Any]]): Each claim's id, predicate, stance, sentence,
            payments and target: the ``case`` header, the ``flag``, the ``members`` or a
            ``rule``, which also carries the clause (:func:`_rule`).
        reasoning (list[dict[str, Any]]): Each item's code, sentence and claim ids.
        missing (list[dict[str, Any]]): Each code, label, payment (a payment subject's)
            and payments (the payments its subject stands for: a flag's pair).
        next_steps (list[dict[str, Any]]): As ``missing``.
        limitations (list[dict[str, Any]]): Each code and label.
    """

    assessment: str
    claims: list[dict[str, Any]]
    reasoning: list[dict[str, Any]]
    missing: list[dict[str, Any]]
    next_steps: list[dict[str, Any]]
    limitations: list[dict[str, Any]]

    def as_json(self) -> dict[str, Any]:
        """The projection, as stored."""
        return {
            "assessment": self.assessment, "claims": self.claims, "reasoning": self.reasoning,
            "missing": self.missing, "next_steps": self.next_steps,
            "limitations": self.limitations,
        }  # fmt: skip


def _money(value: Any) -> str:
    return f"£{value // 100:,}.{value % 100:02d}"


def _label(code: str) -> str:
    return code.replace("_", " ").lower()


class _Context:
    def __init__(self, valid: Valid) -> None:
        self.shown = valid.shown
        self.registered = valid.registered
        self.status = valid.status

    def value(self, ref: str, path: str) -> Any:
        entry = self.shown.entry(ref, path)
        return None if entry is None else entry.displayed

    def payment(self, ref: str) -> str | None:
        entry = next((e for e in self.shown.entries if e.ref == ref), None)
        if entry is None or not ref.startswith("p"):
            return None
        return str(self.registered[entry.evidence_id].source_binding["payment_id"])

    def name(self, ref: str) -> str:
        return f"payment {self.payment(ref)}"

    def clause(self, ref: str) -> dict[str, Any]:
        entry = next(e for e in self.shown.entries if e.ref == ref)
        row = self.registered[entry.evidence_id]
        return {**row.fields, "provenance": row.provenance}


def _rule(g: dict[str, Any]) -> dict[str, Any]:
    """The clause as a reader sees it: its own text and where it comes from."""
    synthetic = g["provenance"] == SYNTHETIC
    return {
        "corpus": "synthetic" if synthetic else "published",
        "label": "Synthetic rule for testing. Not any council's policy." if synthetic
        else "Published council rule.",
        "publisher": g["publisher"], "title": g["title"], "clause_id": g["clause_id"],
        "heading": g["heading"], "text": g["body"], "version_label": g["version_label"],
        "effective_from": str(g["effective_from"]),
        "effective_to": None if g["effective_to"] is None else str(g["effective_to"]),
        "licence": g["licence"], "licence_url": g["licence_url"], "attribution": g["attribution"],
    }  # fmt: skip


def _pair_sentence(c: Claim, x: _Context) -> str:
    assert c.object is not None  # noqa: S101 - the validator required it
    s, o = x.name(c.subject), x.name(c.object)
    if c.predicate == "same_gross":
        amount = _money(x.value(c.subject, "gross"))
        return f"{s.capitalize()} and {o} have the same gross amount, {amount}."
    if c.predicate == "different_gross":
        return (f"{s.capitalize()} has a gross amount of {_money(x.value(c.subject, 'gross'))}; "
                f"{o} has {_money(x.value(c.object, 'gross'))}.")  # fmt: skip
    if c.predicate == "same_supplier_text":
        return f"{s.capitalize()} and {o} have the same published supplier name."
    if c.predicate == "different_supplier_text":
        return f"{s.capitalize()} and {o} have different published supplier names."
    if c.predicate == "same_source_period":
        source, period = x.value(c.subject, "source"), x.value(c.subject, "period")
        return f"{s.capitalize()} and {o} have the same source and period ({source}, {period})."
    if c.predicate == "different_source_period":
        left = f"{x.value(c.subject, 'source')} {x.value(c.subject, 'period')}"
        right = f"{x.value(c.object, 'source')} {x.value(c.object, 'period')}"
        return f"{s.capitalize()} and {o} come from different sources or periods ({left}; {right})."
    first, second = x.value(c.subject, "date"), x.value(c.object, "date")
    days = (date.fromisoformat(second) - date.fromisoformat(first)).days
    when = "after" if days >= 0 else "before"
    return f"{o.capitalize()} ({second}) is {abs(days)} days {when} {s} ({first})."


def _claim(c: Claim, x: _Context) -> dict[str, Any]:
    payments: list[str] = []
    if c.predicate == "flagged_pair":
        earlier, later = pairs(x.shown)[c.subject]
        matched = _label(x.value(c.subject, "rule"))
        sentence = f"The duplicate rule ({matched}) flagged {x.name(earlier)} and {x.name(later)}."
        payments = [str(x.payment(earlier)), str(x.payment(later))]
    elif c.object is not None:
        sentence = _pair_sentence(c, x)
        payments = [str(x.payment(c.subject)), str(x.payment(c.object))]
    elif c.predicate == "credit_matched":
        sentence = f"A matched credit offsets {x.name(c.subject)}."
        payments = [str(x.payment(c.subject))]
    elif c.predicate == "no_credit":
        sentence = f"No matching credit was found for {x.name(c.subject)}."
        payments = [str(x.payment(c.subject))]
    elif c.predicate == "case_status":
        sentence = f"The case status is {_label(x.status)}."
    elif c.predicate == "case_severity":
        sentence = f"The case severity is {_label(x.value(c.subject, 'severity'))}."
    elif c.predicate == "rule_in_force":
        rule = _rule(x.clause(c.subject))
        paid = x.value(c.subject, "payment")
        kind = "synthetic rule" if rule["corpus"] == "synthetic" else "rule"
        until = f" to {rule['effective_to']}" if rule["effective_to"] else ""
        sentence = (
            f"The {kind} in force for {x.name(paid)} is {rule['clause_id']} "
            f"({rule['heading']}) of {rule['title']}, {rule['version_label']}, in force "
            f"from {rule['effective_from']}{until}."
        )
        return {
            "id": c.id, "predicate": c.predicate, "stance": STANCE[c.predicate],
            "target": "rule", "sentence": sentence, "payments": [str(x.payment(paid))],
            "rule": rule,
        }  # fmt: skip
    else:
        sentence = f"The case exposure is {_money(x.value(c.subject, 'exposure'))}."
    target = "flag" if c.predicate == "flagged_pair" else "members" if payments else "case"
    return {
        "id": c.id, "predicate": c.predicate, "stance": STANCE[c.predicate], "target": target,
        "sentence": sentence, "payments": payments,
    }  # fmt: skip


def _about(subject: str, x: _Context) -> list[str]:
    # A flag stands for its pair, so two lines about two flags never read the same.
    refs = pairs(x.shown).get(subject, ()) if subject.startswith("f") else (subject,)
    return [p for p in (x.payment(r) for r in refs if r is not None) if p is not None]


def _items(items: Sequence[Item], labels: Mapping[str, str], x: _Context) -> list[dict[str, Any]]:
    return [
        {"code": i.code, "label": labels[i.code], "payment": x.payment(i.subject),
         "payments": _about(i.subject, x)}
        for i in items
    ]  # fmt: skip


def render(valid: Valid) -> Rendered:
    """Render a checked draft with the server's sentences only.

    Args:
        valid (Valid): A draft that passed :func:`spa.agent.citations.validate`.

    Returns:
        Rendered: The reader's projection.
    """
    x = _Context(valid)
    d = valid.draft
    return Rendered(
        assessment=d.assessment,
        claims=[_claim(c, x) for c in d.claims],
        reasoning=[
            {"code": r.code, "sentence": REASONS[r.code][1], "claims": list(r.claims)}
            for r in d.reasoning
        ],
        missing=_items(d.missing, MISSING, x),
        next_steps=_items(d.next_steps, NEXT_STEPS, x),
        limitations=[{"code": code, "label": LIMITATIONS[code]} for code in d.limitations],
    )
