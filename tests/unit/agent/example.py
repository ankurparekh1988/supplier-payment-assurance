"""Design §10.3's worked example as sealed evidence (synthetic throughout)."""

from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID

from spa.domain.evidence import Evidence, EvidenceKind, sealed

TENANT = UUID("00000000-0000-4000-8000-00000000a001")
CASE = UUID("00000000-0000-4000-8000-00000000c001")
RUN = UUID("00000000-0000-4000-8000-00000000e001")
MANIFEST = UUID("00000000-0000-4000-8000-00000000f001")
P_A, P_B, P_C = (UUID(f"00000000-0000-4000-8000-00000000b00{n}") for n in (1, 2, 3))
NAME = "Avery Quillon Joinery"
"""A synthetic person's business name the fake detector recognises."""
REVISION = 2


def case(n: int = 2) -> Evidence:
    """Case C at revision 2."""
    fields = {"family": "SAME_SUPPLIER", "severity": "HIGH", "amount": 125000, "n": n, "m": 0,
              "exposure": 125000 * (n - 1), "reasons": []}  # fmt: skip
    binding = {"case_id": CASE, "revision_no": REVISION}
    return sealed(EvidenceKind.CASE, TENANT, CASE, REVISION, binding, fields, "SYNTHETIC",
                  "STANDARD")  # fmt: skip


def member(
    payment: UUID, role: str, day: date, record: int, name: str | None = NAME, **changes: Any
) -> Evidence:
    """One member payment of case C."""
    fields: dict[str, Any] = {
        "role": role, "gross": 125000, "payment_date": day, "source": "leeds-spending",
        "period": date(2026, 11, 1), "record_number": record, "reversal_status": "NONE",
        "reversal_source": "ROW", "credit_payment_id": None, "supplier_name": name,
    }  # fmt: skip
    fields.update(changes)
    binding = {"payment_id": payment, "manifest_id": MANIFEST, "record_number": record}
    return sealed(EvidenceKind.MEMBER, TENANT, CASE, REVISION, binding, fields, "SYNTHETIC",
                  "STANDARD")  # fmt: skip


def flag(earlier: UUID = P_A, later: UUID = P_B) -> Evidence:
    """The flag between two members."""
    fields = {"pair_key": "ab" * 32, "rule": "SAME_SUPPLIER_REFERENCE", "disposition": "CANDIDATE",
              "earlier_payment_id": earlier, "later_payment_id": later,
              "reversal_status": "NONE", "credit_payment_id": None, "severity": "HIGH"}  # fmt: skip
    binding = {"case_id": CASE, "revision_no": REVISION, "pair_key": "ab" * 32}
    return sealed(EvidenceKind.FLAG, TENANT, CASE, REVISION, binding, fields, "SYNTHETIC",
                  "STANDARD")  # fmt: skip


@dataclass(frozen=True)
class World:
    """The worked example's evidence."""

    case: Evidence
    a: Evidence
    b: Evidence
    flag: Evidence

    @property
    def registered(self) -> dict[str, Evidence]:
        return {e.evidence_id: e for e in (self.case, self.a, self.b, self.flag)}


def world() -> World:
    """Case C, P-a (original), P-b (copy) and the flag between them."""
    return World(
        case(),
        member(P_A, "ORIGINAL", date(2026, 11, 3), 118),
        member(P_B, "COPY", date(2026, 11, 10), 342),
        flag(),
    )
