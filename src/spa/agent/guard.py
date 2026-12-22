"""The tool guard (design §9): every tool call checked in order, then released whole or refused.

The order is the contract: the attempt bound, the deadline, the allow-list, the schema and
the scope are all checked before anything is read; the locked read follows; then rows,
bytes, class, provenance and untrusted-text admission, before anything is sealed,
registered or released. A refused call releases nothing and registers nothing.
"""

import asyncio
import logging
import time
import unicodedata
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from types import MappingProxyType
from uuid import UUID

from spa.agent.pack import MAX_NAMES, Refs, TextSlot
from spa.agent.ports import AgentReads, AgentRefusal, RunBinding
from spa.agent.tools import TOOLS, Draft, draft, parse, scoped_args
from spa.app.ai import ScreeningAdmission, screening_plan
from spa.domain.evidence import Evidence, EvidenceKind, canonical_json, sealed
from spa.domain.states import InvestigationState

logger = logging.getLogger("spa.agent")

SYNTHETIC = "SYNTHETIC"
_LETTERS = {EvidenceKind.CASE: "c", EvidenceKind.MEMBER: "p", EvidenceKind.FLAG: "f"}


def _utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class ToolLimits:
    """A run's tool bounds.

    Attributes:
        calls (int): Tool calls per run, refused ones included.
        result_bytes (int): Canonical JSON bytes per result.
        run_bytes (int): Canonical JSON bytes released per run.
    """

    calls: int = 12
    result_bytes: int = 32 * 1024
    run_bytes: int = 128 * 1024


@dataclass(frozen=True, slots=True)
class ToolResult:
    """What one call released.

    Attributes:
        evidence (tuple[Evidence, ...]): Sealed and registered, in template order.
        slots (tuple[TextSlot, ...]): The text slot of each distinct supplier name in it.
        bytes (int): Its canonical JSON size.
    """

    evidence: tuple[Evidence, ...]
    slots: tuple[TextSlot, ...]
    bytes: int


def closes(code: AgentRefusal) -> tuple[InvestigationState, str]:
    """How the runner closes an investigation refused with ``code``.

    Args:
        code (AgentRefusal): The refusal.

    Returns:
        tuple[InvestigationState, str]: ``FAILED(actor_revoked)``, else ``INCOMPLETE(code)``.
    """
    if code is AgentRefusal.ACTOR_REVOKED:
        return InvestigationState.FAILED, code.value
    return InvestigationState.INCOMPLETE, code.value


@dataclass(frozen=True, slots=True)
class ToolRefusal:
    """A refused call.

    Attributes:
        code (AgentRefusal): Why.
    """

    code: AgentRefusal

    @property
    def closes(self) -> tuple[InvestigationState, str]:
        """The investigation's close for this refusal (:func:`closes`)."""
        return closes(self.code)


@dataclass
class _Decision:
    outcome: ToolResult | ToolRefusal
    rows: int = 0
    bytes: int = 0
    planned: int = 0


def _names(drafts: list[Draft]) -> list[str]:
    seen = (d.fields.get("supplier_name") for d in drafts)
    return list(dict.fromkeys(unicodedata.normalize("NFC", n) for n in seen if n is not None))


class ToolGuard:
    """One run's tool calls: the run's refs, registered evidence, bytes and screening."""

    def __init__(
        self,
        binding: RunBinding,
        reads: AgentReads,
        limits: ToolLimits,
        *,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        """Guard a bound run's tools.

        Args:
            binding (RunBinding): The run's binding; a qualification scope is refused.
            reads (AgentReads): The agent's reads.
            limits (ToolLimits): The run's bounds.
            clock (Callable[[], datetime]): The time the deadline is measured with.

        Raises:
            TypeError: For anything but a :class:`RunBinding`.
        """
        if not isinstance(binding, RunBinding):
            raise TypeError("the guard serves a bound run only")
        self._binding = binding
        self._reads = reads
        self._limits = limits
        self._clock = clock
        self.refs = Refs()
        """The run's refs, shared with the pack."""
        self._serial = asyncio.Lock()
        self._registered: dict[str, Evidence] = {}
        self._payments: dict[str, UUID] = {}
        self._slots: dict[str, TextSlot] = {}
        self._calls = 0
        self._bytes = 0

    @property
    def registered(self) -> Mapping[str, Evidence]:
        """Every evidence row released in this run, by evidence id."""
        return MappingProxyType(self._registered)

    async def call(self, name: str, raw_args: str) -> ToolResult | ToolRefusal:
        """Check, read and release one tool call, or refuse it.

        Args:
            name (str): The tool the model named.
            raw_args (str): Its arguments, as sent.

        Returns:
            ToolResult | ToolRefusal: The released evidence, or why nothing was.
        """
        started = time.monotonic()
        async with self._serial:  # one connection per worker: a run's calls take turns
            decision = await self._decide(name, raw_args)
        outcome = decision.outcome
        # Counts and codes only: never arguments, refs, values or text.
        logger.info(
            "agent.tool run_id=%s tool=%s code=%s rows=%d bytes=%d untrusted_records=%d "
            "latency_ms=%d",
            self._binding.run_id,
            name if name in TOOLS else "unknown",
            outcome.code.value if isinstance(outcome, ToolRefusal) else "released",
            decision.rows,
            decision.bytes,
            decision.planned,
            round((time.monotonic() - started) * 1000),
        )
        return outcome

    async def _decide(self, name: str, raw_args: str) -> _Decision:
        self._calls += 1
        if self._calls > self._limits.calls:
            return _Decision(ToolRefusal(AgentRefusal.TOOL_LIMIT))
        remaining = (self._binding.dispatch_deadline - self._clock()).total_seconds()
        if remaining <= 0:
            return _Decision(ToolRefusal(AgentRefusal.RUN_DEADLINE))
        try:
            async with asyncio.timeout(remaining):
                return await self._checked(name, raw_args)
        except TimeoutError:
            return _Decision(ToolRefusal(AgentRefusal.RUN_DEADLINE))
        except Exception as error:  # fail closed; the type name carries no data
            logger.warning(
                "agent.tool_error run_id=%s error=%s", self._binding.run_id, type(error).__name__
            )
            return _Decision(ToolRefusal(AgentRefusal.TOOL_FAILED))

    async def _checked(self, name: str, raw_args: str) -> _Decision:
        if name not in TOOLS:
            return _Decision(ToolRefusal(AgentRefusal.TOOL_UNKNOWN))
        request = parse(name, raw_args)
        if request is None:
            return _Decision(ToolRefusal(AgentRefusal.ARGS_INVALID))
        args = scoped_args(request, self._payments)
        if isinstance(args, AgentRefusal):
            return _Decision(ToolRefusal(args))
        template = request.template
        read = await self._reads.read(self._binding, template.name, args, template.cap)
        if isinstance(read, AgentRefusal):
            return _Decision(ToolRefusal(read))
        decided = _Decision(ToolRefusal(AgentRefusal.CASE_CHANGED), rows=len(read.rows))
        if read.status != self._binding.status:
            return decided
        if len(read.rows) > template.cap:
            decided.outcome = ToolRefusal(AgentRefusal.ROW_LIMIT)
            return decided
        drafts = [draft(template.kind, row, read.provenance) for row in read.rows]
        decided.bytes = len(canonical_json([_content(d) for d in drafts]).encode("utf-8"))
        refusal = self._private_checks(drafts, read.provenance, decided)
        if refusal is not None:
            decided.outcome = ToolRefusal(refusal)
            return decided
        decided.outcome = self._release(template.kind, drafts, decided.bytes)
        return decided

    def _private_checks(
        self, drafts: list[Draft], case_provenance: str, decided: _Decision
    ) -> AgentRefusal | None:
        limits = self._limits
        if decided.bytes > limits.result_bytes or self._bytes + decided.bytes > limits.run_bytes:
            return AgentRefusal.BYTE_LIMIT
        if any(d.restricted_class != self._binding.restricted_class for d in drafts):
            return AgentRefusal.CLASS_MISMATCH
        classes = [case_provenance, *(c for d in drafts for c in (d.provenance, *d.extra))]
        if any(c != SYNTHETIC for c in classes):
            return AgentRefusal.PROVENANCE
        new = [n for n in _names(drafts) if n not in self._slots]
        if len(self._slots) + len(new) > MAX_NAMES:
            return AgentRefusal.UNTRUSTED_LIMIT
        # Checked, never admitted: each request screens its slots again, and the runner
        # admits each of those sends. Here, all the run's names must fit one fresh run.
        plan = screening_plan("", [*self._slots, *new])
        decided.planned = plan.safety_records + plan.language_records
        if new and not ScreeningAdmission().fits(plan):
            return AgentRefusal.UNTRUSTED_LIMIT
        return None

    def _release(self, kind: EvidenceKind, drafts: list[Draft], size: int) -> ToolResult:
        b = self._binding
        evidence = tuple(
            sealed(
                kind,
                b.tenant_id,
                b.case_id,
                b.revision_no,
                d.source_binding,
                d.fields,
                d.provenance,
                d.restricted_class,
            )
            for d in drafts
        )
        for e in evidence:
            self._registered[e.evidence_id] = e
            ref = self.refs.issue(_LETTERS[kind], e.evidence_id)
            if kind is EvidenceKind.MEMBER:
                self._payments[ref] = e.source_binding["payment_id"]
            name = e.fields.get("supplier_name")
            if name is not None:
                name = unicodedata.normalize("NFC", name)
                if name not in self._slots:
                    slot = TextSlot(self.refs.issue("t", name), e.evidence_id, "supplier_name")
                    self._slots[name] = slot
        self._bytes += size
        return ToolResult(evidence, tuple(self._slots[n] for n in _names(drafts)), size)


def _content(d: Draft) -> dict[str, object]:
    return {
        "source_binding": d.source_binding,
        "fields": d.fields,
        "provenance": d.provenance,
        "restricted_class": d.restricted_class,
    }
