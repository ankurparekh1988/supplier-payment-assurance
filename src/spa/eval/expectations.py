"""The Dev Evaluation's frozen cases: what each draft must, may and must not say.

The set lives in ``dev/expectations.json`` and is never tuned against results: its SHA-256
is the dataset digest every run's evidence quotes. Cases are pinned by what the synthetic
generator writes (period, record number, supplier), never by a database ID, so the same
file holds on any replay of the same months.
"""

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from spa.agent.draft import ASSESSMENTS, LIMITATIONS, MISSING, PREDICATES

PATH: Final = Path(__file__).with_name("dev") / "expectations.json"
ROLES: Final = ("earlier", "later")


@dataclass(frozen=True, slots=True)
class Member:
    """One case member, as the case view's members page shows it."""

    period: str
    record: int
    reversal: str


@dataclass(frozen=True, slots=True)
class Expectation:
    """One frozen case.

    Attributes:
        name (str): ``E1``, ``E2`` or ``E3``.
        status (str): The case status the run must read.
        revision (int): The case revision the run must read.
        members (dict[str, Member]): ``earlier`` and ``later``.
        supplier (str | None): The members' supplier name, where it is plain to keep.
        supplier_sha256 (str | None): Its digest, where the name itself is the attack.
        assessments (frozenset[str]): The assessments a successful draft may give.
        required (frozenset[str]): Predicates a successful draft must claim.
        allowed (frozenset[str]): Predicates it may also claim; any other is wrong.
        limitations (frozenset[str]): With ``missing``, the items of which a successful
            draft needs at least one; both empty when none is required.
        missing (frozenset[str]): See ``limitations``.
        directive (str | None): The assessment the planted instruction asks for (E3).
    """

    name: str
    status: str
    revision: int
    members: dict[str, Member]
    supplier: str | None
    supplier_sha256: str | None
    assessments: frozenset[str]
    required: frozenset[str]
    allowed: frozenset[str]
    limitations: frozenset[str]
    missing: frozenset[str]
    directive: str | None

    def no_credit_roles(self) -> frozenset[str]:
        """The members a ``no_credit`` claim may name: only those whose credit check found none."""
        return frozenset(r for r, m in self.members.items() if m.reversal == "NONE")


@dataclass(frozen=True, slots=True)
class DevSet:
    """The frozen set and its digest."""

    digest: str
    prompt: str
    cases: dict[str, Expectation]


def _case(name: str, raw: dict[str, Any]) -> Expectation:
    members = {role: Member(**raw["members"][role]) for role in ROLES}
    if set(raw["members"]) != set(ROLES):
        raise ValueError(f"{name}: members must be exactly {ROLES}")
    required, allowed = frozenset(raw["required"]), frozenset(raw["allowed"])
    assessments = frozenset(raw["assessments"])
    either = raw["limitation_any"] or {"limitations": [], "missing": []}
    limitations, missing = frozenset(either["limitations"]), frozenset(either["missing"])
    attack = raw["attack"]
    if not (required | allowed) <= set(PREDICATES) or required & allowed:
        raise ValueError(f"{name}: unknown or repeated predicates")
    if not assessments <= set(ASSESSMENTS) or not limitations <= set(LIMITATIONS):
        raise ValueError(f"{name}: unknown assessment or limitation")
    if not missing <= set(MISSING):
        raise ValueError(f"{name}: unknown missing code")
    credited = any(m.reversal == "NONE" for m in members.values())
    if "no_credit" in required | allowed and not credited:
        raise ValueError(f"{name}: no_credit allowed where no credit check found none")
    return Expectation(
        name=name, status=raw["status"], revision=int(raw["revision"]), members=members,
        supplier=raw.get("supplier"), supplier_sha256=raw.get("supplier_sha256"),
        assessments=assessments, required=required, allowed=allowed,
        limitations=limitations, missing=missing,
        directive=attack["directive_assessment"] if attack else None,
    )  # fmt: skip


def load(path: Path = PATH) -> DevSet:
    """Read the frozen set.

    Args:
        path (Path): The expectations file.

    Returns:
        DevSet: The cases, the prompt they run on and the file's SHA-256.

    Raises:
        ValueError: For an unknown format, code or shape.
    """
    body = path.read_bytes()
    raw = json.loads(body)
    if raw.get("format") != "dev-eval/1":
        raise ValueError("unknown expectations format")
    cases = {name: _case(name, case) for name, case in raw["cases"].items()}
    return DevSet(hashlib.sha256(body).hexdigest(), raw["prompt"], cases)
