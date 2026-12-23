"""The per-run spend gate: C4 admission, the send-boundary recheck and the mismatch stop.

It wraps the ledger's gate for one bound run and sees every attempt exactly as the
transport serialized it. A chat attempt is admitted only while the run's counted input
and output stay within C4; the monetary gate alone can't enforce that. Every metered
send is rechecked after the transport's token wait, so a revocation, a lost binding or
a passed deadline stops the next send. Its own refusal is reported ahead of the
transport's generic reason (design §6.2, §6.4, §6.5).
"""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from spa.agent.ports import AgentReads, AgentRefusal, RunBinding, utcnow
from spa.app.ai import (
    AiOperation,
    Attempt,
    GateRefusedError,
    Refusal,
    RefusalReason,
    StopGate,
    Ticket,
    Usage,
)
from spa.app.prices import RUN_INPUT_UNITS, RUN_OUTPUT_TOKENS, counted_units

RUN_LIMIT = "run_limit"
"""The run's own C4 bound refused an attempt before reservation."""
_SPEND = {
    RefusalReason.SPEND_REFUSED: "spend_refused",
    RefusalReason.QUOTA_EXHAUSTED: "quota_exhausted",
}
_MODEL = {
    RefusalReason.CONTENT_FILTERED: "model_filtered",
    RefusalReason.MALFORMED: "model_malformed",
    RefusalReason.MODEL_MISMATCH: "model_mismatch",
}
_SCREENING = {
    RefusalReason.ATTACK_DETECTED: "screening_attack_detected",
    RefusalReason.CHECK_UNAVAILABLE: "screening_check_unavailable",
    RefusalReason.TOO_LONG: "screening_too_long",
    RefusalReason.MALFORMED: "screening_malformed",
}


@dataclass(frozen=True, slots=True)
class RunLimits:
    """One run's bounds (C4 and the first slice's call counts).

    Attributes:
        input_units (int): Counted input over every chat attempt.
        output_tokens (int): ``max_completion_tokens`` over every chat attempt; reasoning
            sits inside it.
        model_calls (int): Chat calls: 1, or 2 for the A5 run.
        tool_calls (int): Tool calls: the pack's three plus the A5 lookup.
    """

    input_units: int = RUN_INPUT_UNITS
    output_tokens: int = RUN_OUTPUT_TOKENS
    model_calls: int = 1
    tool_calls: int = 4


def _cap(attempt: Attempt) -> int:
    cap = json.loads(attempt.body).get("max_completion_tokens")
    if not isinstance(cap, int) or isinstance(cap, bool) or cap < 1:
        raise ValueError("unreadable chat body")
    return cap


class RunGate:
    """A :class:`spa.app.ai.StopGate` for one bound run."""

    def __init__(
        self,
        gate: StopGate,
        limits: RunLimits,
        binding: RunBinding,
        reads: AgentReads,
        *,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        """Wrap the ledger's gate for one run.

        Args:
            gate (StopGate): The ledger's gate for this delivery.
            limits (RunLimits): The run's bounds.
            binding (RunBinding): The run's binding, rechecked at every send boundary.
            reads (AgentReads): The agent's reads, for the recheck.
            clock (Callable[[], datetime]): The time the run's deadline is measured with.
        """
        self._gate = gate
        self._limits = limits
        self._binding = binding
        self._reads = reads
        self._clock = clock
        self.used_input = 0
        """Counted input reserved so far, whatever each call's outcome."""
        self.used_output = 0
        """Output tokens reserved so far."""
        self.refusal: str | None = None
        """This gate's own refusal (``run_limit`` or a send-boundary code); once set,
        every later reservation is refused."""
        self.chat_ticket: Ticket | None = None
        """The current chat attempt's reservation: the one a mismatch stop confirms."""

    async def reserve(self, attempt: Attempt) -> Ticket:
        """Admit a chat attempt against C4, then reserve through the ledger.

        Args:
            attempt (Attempt): The exact serialized attempt.

        Returns:
            Ticket: The ledger's reservation.

        Raises:
            GateRefusedError: ``SPEND_REFUSED`` after this gate's own refusal or a C4
                bound; the ledger's own reason otherwise.
        """
        if self.refusal is not None:
            raise GateRefusedError(RefusalReason.SPEND_REFUSED)
        chat = attempt.operation is AiOperation.CHAT
        units = counted_units(attempt) if chat else 0
        cap = _cap(attempt) if chat else 0
        limits = self._limits
        if (
            self.used_input + units > limits.input_units
            or self.used_output + cap > limits.output_tokens
        ):
            self.refusal = RUN_LIMIT
            raise GateRefusedError(RefusalReason.SPEND_REFUSED)
        ticket = await self._gate.reserve(attempt)
        if chat:
            # Advanced at reservation: a cache hit or a short reply never frees room.
            self.used_input += units
            self.used_output += cap
            self.chat_ticket = ticket
        return ticket

    async def recheck(self) -> AgentRefusal | None:
        """Recheck the run's authority and binding now (before screening is admitted).

        Returns:
            AgentRefusal | None: Why the run may not go on, or None.
        """
        return await self._reads.recheck(self._binding)

    async def mark_sent(self, ticket: Ticket) -> bool:
        """Recheck authority, binding and deadline at the send boundary, then dispatch.

        Args:
            ticket (Ticket): The reservation about to be sent.

        Returns:
            bool: True only when the ledger confirmed SENT; nothing is sent otherwise.
        """
        if self.refusal is not None:
            return False
        try:
            refused = await self._reads.recheck(self._binding)
        except Exception:  # fail closed; the next send never starts
            self.refusal = "tool_failed"
            return False
        if refused is not None:
            self.refusal = refused.value
            return False
        if self._clock() >= self._binding.dispatch_deadline:
            self.refusal = "run_deadline"
            return False
        return await self._gate.mark_sent(ticket)

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        """Record the usage in full (the ledger's gate)."""
        await self._gate.settle(ticket, usage, request_id=request_id)

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        """Hold the attempt at its maximum (the ledger's gate)."""
        await self._gate.unknown(ticket, request_id=request_id)

    async def confirm_stop(self, ticket: Ticket, *, until: datetime) -> bool:
        """Stop the month for a model mismatch, confirmed by readback (the ledger's gate)."""
        return await self._gate.confirm_stop(ticket, until=until)


def refusal_code(refusal: Refusal, gate: RunGate, *, screening: bool = False) -> str:
    """The run's closing code for a refused metered step: the gate's own code first.

    Args:
        refusal (Refusal): The refusal the transport or screening returned.
        gate (RunGate): The run's gate, whose own refusal wins.
        screening (bool): Whether the refused step was screening rather than the model.

    Returns:
        str: A closed code: the gate's, a spend code, ``screening_*`` or ``model_*``.
    """
    if gate.refusal is not None:
        return gate.refusal
    if refusal.reason in _SPEND:
        return _SPEND[refusal.reason]
    if screening:
        return _SCREENING.get(refusal.reason, "screening_unavailable")
    return _MODEL.get(refusal.reason, "model_unavailable")
