"""What one model request may see: typed facts, text slots, and the manifest of both.

Trusted code turns sealed evidence into :class:`TypedFacts`, which hold no free text: a
string is a closed code, a ref or a period, nothing else. Untrusted text (today only
supplier names) travels separately, one :class:`TextSlot` per distinct name, through
``screen_untrusted``. The :class:`ModelInputManifest` records, for one request, every
ref, path, type, unit and the exact value the model was shown, bound to its evidence
id: the only things a draft from that request may cite. A published case's names get
their refs but no slots: the model sees only which members share a name (ADR 0020).
"""

import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

from spa.agent.ports import TEXT_SENT, AgentRefusal
from spa.app.ai import ScreenedContext
from spa.domain.evidence import Evidence
from spa.domain.facts import REF
from spa.domain.facts import TypedFacts as TypedFacts  # re-exported: its public import

MAX_NAMES = 3
"""Distinct supplier names one request may carry (the first pack's screening bound)."""
_UNTRUSTED = re.compile(r'<untrusted-data id="(\d+)">(.*)</untrusted-data>', re.DOTALL)


class Refs:
    """The refs issued in one run: the same evidence keeps its ref across requests."""

    def __init__(self) -> None:
        """Start with none issued."""
        self._issued: dict[tuple[str, str], str] = {}
        self._count: dict[str, int] = {}

    def issue(self, letter: str, key: str) -> str:
        """The ref for ``key``, issuing the next one for ``letter`` if it has none.

        Args:
            letter (str): ``c``, ``p``, ``f``, ``t`` or ``r``.
            key (str): What it stands for (an evidence id, or one with a path).

        Returns:
            str: The ref.

        Raises:
            ValueError: If a thousandth ref of one letter would be needed.
        """
        found = self._issued.get((letter, key))
        if found is None:
            n = self._count.get(letter, 0) + 1
            found = f"{letter}{n}"
            if not REF.fullmatch(found):
                raise ValueError("too many refs for one run")
            self._count[letter] = n
            self._issued[(letter, key)] = found
        return found

    def issued(self, ref: str) -> bool:
        """Whether ``ref`` was issued in this run."""
        return ref in self._issued.values()


@dataclass(frozen=True, slots=True)
class TextSlot:
    """One untrusted string, screened as the k-th item of the request's context.

    Attributes:
        ref (str): Its ``t`` ref.
        evidence_id (str): The evidence the text came from.
        path (str): The field it came from.
    """

    ref: str
    evidence_id: str
    path: str


@dataclass(frozen=True, slots=True)
class Entry:
    """One value a request showed the model.

    Attributes:
        ref (str): The ref it was shown under.
        path (str): The field.
        evidence_id (str): The evidence it came from.
        type (str): ``money``, ``date``, ``int``, ``code``, ``codes``, ``period`` or ``text``.
        unit (str | None): ``GBP`` for money, else None.
        displayed (Any): Exactly what was shown: the typed value, or the screened text.
    """

    ref: str
    path: str
    evidence_id: str
    type: str
    unit: str | None
    displayed: Any


@dataclass(frozen=True, slots=True)
class Relation:
    """A flag's link to a member, as shown.

    Attributes:
        flag (str): The flag's ref.
        role (str): ``earlier`` or ``later``.
        member (str): The member's ref.
    """

    flag: str
    role: str
    member: str


@dataclass(frozen=True, slots=True)
class Lookup:
    """One rule lookup, as the request shows it.

    Attributes:
        topic (str): The topic code asked about.
        payment (str): The payment ref it was asked for.
        found (int): The clauses it released; 0 is the explicit gap.
    """

    topic: str
    payment: str
    found: int


@dataclass(frozen=True, slots=True)
class Pack:
    """A request's facts and text slots, before screening.

    Attributes:
        facts (TypedFacts): The typed facts.
        slots (tuple[TextSlot, ...]): The text slots, in screening order.
        texts (tuple[str, ...]): Their untrusted text, in the same order; never logged.
        entries (tuple[Entry, ...]): The facts' manifest entries.
        relations (tuple[Relation, ...]): The flags' links to members.
        lookups (tuple[Lookup, ...]): The rule lookups the facts show.
    """

    facts: TypedFacts
    slots: tuple[TextSlot, ...]
    texts: tuple[str, ...] = field(repr=False)
    entries: tuple[Entry, ...]
    relations: tuple[Relation, ...]
    lookups: tuple[Lookup, ...] = ()


@dataclass(frozen=True, slots=True)
class ModelInputManifest:
    """Everything one model request showed, and so everything its draft may cite.

    Attributes:
        run_id (UUID): The run.
        request_no (int): The request within the run.
        entries (tuple[Entry, ...]): Facts and text slots, each bound to its evidence.
        relations (tuple[Relation, ...]): The flags' links to members.
        lookups (tuple[Lookup, ...]): The rule lookups it showed, found or not.
    """

    run_id: UUID
    request_no: int
    entries: tuple[Entry, ...]
    relations: tuple[Relation, ...]
    lookups: tuple[Lookup, ...] = ()

    def entry(self, ref: str, path: str) -> Entry | None:
        """The entry shown under ``ref`` and ``path``, if any."""
        return next((e for e in self.entries if (e.ref, e.path) == (ref, path)), None)


def _money(minor: int) -> dict[str, int]:
    return {"gbp_minor": minor}


def supplier_name(fields: Mapping[str, Any]) -> str | None:
    """A row's supplier name in NFC, the form slots are keyed by; None if absent or blank.

    A blank name holds nothing to compare, so it is never screened or shown as a slot.
    """
    name = fields.get("supplier_name")
    if name is None or not name.strip():
        return None
    return unicodedata.normalize("NFC", name)


class _Builder:
    def __init__(self) -> None:
        self.entries: list[Entry] = []

    def show(self, ref: str, path: str, evidence: Evidence, kind: str, value: Any) -> Any:
        unit = "GBP" if kind == "money" else None
        displayed = value.isoformat() if isinstance(value, date) else value
        self.entries.append(Entry(ref, path, evidence.evidence_id, kind, unit, displayed))
        return _money(value) if kind == "money" else value


def pack(
    case: Evidence,
    members: Sequence[Evidence],
    flags: Sequence[Evidence],
    refs: Refs,
    rules: Sequence[Evidence] = (),
    lookup: tuple[str, str] | None = None,
) -> Pack | AgentRefusal:
    """Build one request's facts and text slots from sealed evidence.

    Args:
        case (Evidence): The case header.
        members (Sequence[Evidence]): The member payments shown, in order.
        flags (Sequence[Evidence]): The flags shown, in order.
        refs (Refs): The run's refs.
        rules (Sequence[Evidence]): The clauses a rule lookup released, best first.
        lookup (tuple[str, str] | None): That lookup's topic and payment ref, if one ran;
            with no clauses it is shown as the explicit gap.

    Returns:
        Pack | AgentRefusal: The pack, or ``untrusted_limit`` for more distinct supplier
        names than one request may carry.
    """
    names: dict[str, TextSlot] = {}
    for member in members:
        name = supplier_name(member.fields)
        if name is None:
            continue
        if name not in names:
            if len(names) == MAX_NAMES:
                return AgentRefusal.UNTRUSTED_LIMIT
            ref = refs.issue("t", name)  # one ref per distinct name, across the run
            names[name] = TextSlot(ref, member.evidence_id, "supplier_name")
    # Only a class that allows its text has it screened and shown; the refs stand either way.
    sent = case.provenance in TEXT_SENT
    slots = tuple(names.values()) if sent else ()
    texts = tuple(names) if sent else ()
    b = _Builder()
    c = refs.issue("c", case.evidence_id)
    f = case.fields
    case_facts = {
        "ref": c,
        "family": b.show(c, "family", case, "code", f["family"]),
        "revision": b.show(c, "revision", case, "int", case.revision_no),
        "severity": b.show(c, "severity", case, "code", f["severity"]),
        "amount": b.show(c, "amount", case, "money", f["amount"]),
        "n": b.show(c, "n", case, "int", f["n"]),
        "exposure": b.show(c, "exposure", case, "money", f["exposure"]),
        "reasons": b.show(c, "reasons", case, "codes", tuple(f["reasons"])),
    }
    member_refs: dict[Any, str] = {}
    member_facts = []
    for member in members:
        p = refs.issue("p", member.evidence_id)
        member_refs[member.source_binding["payment_id"]] = p
        m = member.fields
        name = supplier_name(m)
        period: date = m["period"]
        member_facts.append(
            {
                "ref": p,
                "role": b.show(p, "role", member, "code", m["role"]),
                "gross": b.show(p, "gross", member, "money", m["gross"]),
                "date": b.show(p, "date", member, "date", m["payment_date"]),
                "source": b.show(p, "source", member, "code", m["source"]),
                "period": b.show(p, "period", member, "period", period.strftime("%Y-%m")),
                "record": b.show(p, "record", member, "int", m["record_number"]),
                "reversal": b.show(p, "reversal", member, "code", m["reversal_status"]),
                # Each member's own slot is a shown value, so it can be cited for that member.
                "supplier_text": None
                if name is None
                else b.show(p, "supplier_text", member, "ref", names[name].ref),
            }
        )
    relations: list[Relation] = []
    flag_facts = []
    for flag in flags:
        fr = refs.issue("f", flag.evidence_id)
        g = flag.fields
        ends = {}
        for role in ("earlier", "later"):
            member_ref = member_refs.get(g[f"{role}_payment_id"])
            ends[role] = member_ref
            if member_ref is not None:
                relations.append(Relation(fr, role, member_ref))
        flag_facts.append(
            {
                "ref": fr,
                "rule": b.show(fr, "rule", flag, "code", g["rule"]),
                "disposition": b.show(fr, "disposition", flag, "code", g["disposition"]),
                "earlier": ends["earlier"],
                "later": ends["later"],
                "severity": b.show(fr, "severity", flag, "code", g["severity"]),
            }
        )
    value: dict[str, Any] = {"case": case_facts, "members": member_facts, "flags": flag_facts}
    lookups: tuple[Lookup, ...] = ()
    if lookup is not None:
        topic, payment = lookup
        # The clause's text never goes to the model: its ref, version and dates only.
        rule_facts = []
        for clause in rules:
            r = refs.issue("r", clause.evidence_id)
            g = clause.fields
            rule_facts.append(
                {
                    "ref": r,
                    "topic": b.show(r, "topic", clause, "code", g["topic"]),
                    "payment": b.show(r, "payment", clause, "ref", payment),
                    "rank": b.show(r, "rank", clause, "int", g["rank"]),
                    "corpus": b.show(r, "corpus", clause, "code", clause.provenance),
                    "version": b.show(r, "version", clause, "int", g["version"]),
                    "effective_from": b.show(
                        r, "effective_from", clause, "date", g["effective_from"]
                    ),
                    "effective_to": b.show(r, "effective_to", clause, "date", g["effective_to"]),
                }
            )
        value["procedure"] = {"topic": topic, "payment": payment, "rules": rule_facts}
        lookups = (Lookup(topic, payment, len(rule_facts)),)
    facts = TypedFacts(value)
    return Pack(facts, slots, texts, tuple(b.entries), tuple(relations), lookups)


def manifest(
    run_id: UUID, request_no: int, built: Pack, screened: ScreenedContext
) -> ModelInputManifest:
    """The manifest of one request: its facts, and each slot as the model saw it.

    Args:
        run_id (UUID): The run.
        request_no (int): The request within the run.
        built (Pack): The request's pack.
        screened (ScreenedContext): The gate's context for exactly ``built.texts``.

    Returns:
        ModelInputManifest: The manifest.

    Raises:
        ValueError: If the context doesn't hold one wrapped item per slot, in order.
    """
    if len(screened.items) != len(built.slots):
        raise ValueError("the screened context doesn't match the pack's slots")
    slots = []
    for k, (slot, item) in enumerate(zip(built.slots, screened.items, strict=True), start=1):
        found = _UNTRUSTED.fullmatch(item)
        if found is None or int(found.group(1)) != k:
            raise ValueError("the screened context doesn't match the pack's slots")
        slots.append(Entry(slot.ref, "text", slot.evidence_id, "text", None, found.group(2)))
    return ModelInputManifest(
        run_id, request_no, (*built.entries, *slots), built.relations, built.lookups
    )
