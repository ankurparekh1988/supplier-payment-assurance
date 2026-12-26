"""A memory ``AgentReads`` and view-shaped rows for the worked example's case."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from spa.agent.ports import SYNTHETIC, AgentRefusal, Rows, RunBinding, Scope
from spa.agent.seal import SEAL
from tests.unit.agent.example import CASE, MANIFEST, P_A, P_B, REVISION, RUN, TENANT


def binding(seconds: float = 60, **changes: Any) -> RunBinding:
    """A binding to the worked example's case, ``seconds`` from its deadline."""
    values: dict[str, Any] = {
        "tenant_id": TENANT, "requester_directory": UUID(int=7), "requester_oid": UUID(int=8),
        "investigation_id": UUID(int=9), "run_no": 1, "attempt": 1, "run_id": RUN,
        "outbox_id": UUID(int=10), "lease_gen": 1, "ledger_generation": 1,
        "dispatch_deadline": datetime.now(UTC) + timedelta(seconds=seconds), "case_id": CASE,
        "status": "REVIEW_REQUIRED", "case_version": 1, "revision_no": REVISION,
        "build_id": UUID(int=11),
        "build_generation": 1, "restricted_class": "STANDARD", "perm_screening": False,
    }  # fmt: skip
    values.update(changes)
    return RunBinding(**values, seal=SEAL)


def case_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "tenant_id": TENANT, "case_id": CASE, "family": "SAME_SUPPLIER",
        "revision_no": REVISION, "severity": "HIGH", "amount": Decimal("1250.00"), "n": 2,
        "m": 0, "exposure": Decimal("1250.00"), "reasons": [], "restricted_class": "STANDARD",
        "provenance": SYNTHETIC,
    }  # fmt: skip
    row.update(changes)
    return row


def member_row(payment: UUID, record: int, **changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "tenant_id": TENANT, "case_id": CASE, "revision_no": REVISION, "payment_id": payment,
        "role": "ORIGINAL" if payment == P_A else "COPY", "gross": Decimal("1250.00"),
        "reversal_status": "NONE", "reversal_source": "ROW", "credit_payment_id": None,
        "payment_date": date(2026, 11, 3), "period": date(2026, 11, 1),
        "record_number": record, "source": "leeds-spending", "manifest_id": MANIFEST,
        "supplier_name": "Avery Quillon Joinery", "provenance": SYNTHETIC,
        "credit_provenance": None, "restricted_class": "STANDARD",
    }  # fmt: skip
    row.update(changes)
    return row


def flag_row(**changes: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "tenant_id": TENANT, "case_id": CASE, "revision_no": REVISION, "pair_key": "ab" * 32,
        "rule": "SAME_SUPPLIER_REFERENCE", "disposition": "CANDIDATE",
        "earlier_payment_id": P_A, "later_payment_id": P_B, "reversal_status": "NONE",
        "credit_payment_id": None, "severity": "HIGH", "restricted_class": "STANDARD",
    }  # fmt: skip
    row.update(changes)
    return row


def example_rows() -> dict[str, list[dict[str, Any]]]:
    members = [member_row(P_A, 118), member_row(P_B, 342, payment_date=date(2026, 11, 10))]
    return {
        "get_case": [case_row()],
        "case_members": members,
        "member_detail": members,
        "list_case_flags": [flag_row()],
    }


@dataclass
class MemoryReads:
    """Reads answered from memory; records every template it was asked to run."""

    rows: dict[str, list[dict[str, Any]]] = field(default_factory=example_rows)
    refusal: AgentRefusal | None = None
    delay: float = 0.0
    status: str = "REVIEW_REQUIRED"
    provenance: str = SYNTHETIC
    lookup_provenance: str | None = None
    """The case class ``member_detail`` reports, if not ``provenance``."""
    reads: list[tuple[str | None, dict[str, Any]]] = field(default_factory=list)
    at_once: int = 0
    most_at_once: int = 0
    rechecks: int = 0

    async def bind_run(self, *_: Any) -> RunBinding | AgentRefusal:
        raise NotImplementedError

    async def recheck(self, scope: RunBinding) -> AgentRefusal | None:
        self.rechecks += 1
        return self.refusal

    async def read(
        self, scope: Scope, template: str | None, args: Mapping[str, Any], cap: int
    ) -> Rows | AgentRefusal:
        self.reads.append((template, dict(args)))
        self.at_once += 1
        self.most_at_once = max(self.most_at_once, self.at_once)
        try:
            await asyncio.sleep(self.delay)
        finally:
            self.at_once -= 1
        if self.refusal is not None:
            return self.refusal
        found = self.rows.get(template or "", [])
        provenance = self.provenance
        if template == "member_detail":
            found = [r for r in found if r["payment_id"] == args["payment_id"]]
            provenance = self.lookup_provenance or provenance
        return Rows(rows=tuple(found), status=self.status, provenance=provenance)

    def with_rows(self, template: str, rows: list[dict[str, Any]]) -> "MemoryReads":
        return replace(self, rows={**self.rows, template: rows})
