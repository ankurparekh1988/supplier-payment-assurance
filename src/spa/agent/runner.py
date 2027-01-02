"""The bounded investigation runner (design §5).

A normal run reads the pack, screens its supplier text once and makes one strict-schema
draft call with no tools. The A5 run forces one ``member_detail`` lookup first, then
drafts from request 2 over the facts as that lookup left them. The rule run forces one
``find_rule`` lookup the same way, and request 2 shows the clauses it found, or the gap.
Each provider-calling step runs inside ``lease.external_send()``; the run's gate rechecks
authority at every send.
The draft is validated against the producing request's manifest and rendered by the
server before it becomes a candidate.
"""

import contextlib
import hashlib
import json
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Protocol

from spa.agent.citations import Check, Invalid, Valid, diagnose, pairs, validate
from spa.agent.dispatch_check import WORKER, dispatch_check
from spa.agent.gate import RunGate, RunLimits, refusal_code
from spa.agent.guard import ToolGuard, ToolRefusal, closes
from spa.agent.offer import Offer, complete, offer, offered_schema
from spa.agent.pack import ModelInputManifest, Pack, manifest, pack
from spa.agent.ports import SYNTHETIC, AgentRefusal, RunBinding, utcnow
from spa.agent.prompts import A5, RULE
from spa.agent.render import render
from spa.app.ai import (
    AiPorts,
    ChatRequest,
    ChatResult,
    Instructions,
    Refusal,
    RefusalReason,
    ScreenedContext,
    ScreeningAdmission,
    Stage,
    screen_untrusted,
    screening_plan,
)
from spa.app.case_file import Candidate, Registration, RunUsage
from spa.app.prices import PRICE_VERSION, REASONING_EFFORT, chat_identity
from spa.app.spend import Refused
from spa.domain.evidence import Evidence
from spa.domain.ledger import CLEANUP_GRACE
from spa.domain.rules import TOPICS
from spa.domain.states import InvestigationState

DRAFT_CAP: Final = 1_000
"""The draft call's output cap, before the run's remaining output."""
LOOKUP_CAP: Final = 1_000
"""A5 call 1 returns one tool call."""
EFFORT: Final = REASONING_EFFORT[PRICE_VERSION]
"""The pinned reasoning effort, sent on every chat request."""
MODEL_MALFORMED: Final = "model_malformed"
CITATION_INVALID: Final = "citation_invalid"
MODEL_MISMATCH: Final = "model_mismatch"
TOOL_FAILED: Final = AgentRefusal.TOOL_FAILED.value
LOOKUP: Final = "member_detail"
FIND_RULE: Final = "find_rule"


def response_format(o: Offer) -> dict[str, Any]:
    """The strict response format of one drafting request: the offered ``draft/3`` schema."""
    return {
        "type": "json_schema",
        "json_schema": {"name": "draft_3", "strict": True, "schema": offered_schema(o)},
    }


MEMBER_DETAIL: Final = {
    "type": "function",
    "function": {
        "name": LOOKUP,
        "description": "Read one member payment of this case again, by its ref.",
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {"payment_ref": {"type": "string"}},
            "required": ["payment_ref"],
            "additionalProperties": False,
        },
    },
}
FIND_RULE_TOOL: Final = {
    "type": "function",
    "function": {
        "name": FIND_RULE,
        "description": (
            "Find the procedure rule in force for one payment of this case, by topic. "
            "Returns rule refs, or none when no applicable rule was found; none found does not "
            "mean no rule applies."
        ),
        "strict": True,
        "parameters": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "enum": list(TOPICS)},
                "payment_ref": {"type": "string"},
            },
            "required": ["topic", "payment_ref"],
            "additionalProperties": False,
        },
    },
}
_TEXT_FIELDS = frozenset({"supplier_name"})


class SendLease(Protocol):
    """The delivery's lease: one outside call at a time (:meth:`spa.app.tasks.Lease`)."""

    def external_send(self) -> AbstractAsyncContextManager[int]:
        """Renew, then allow one outside call."""
        ...


@dataclass(frozen=True, slots=True)
class RefusedDraft:
    """A draft the validator refused on synthetic evidence, kept to show why.

    The parsed draft holds closed codes and refs only, never free text.

    Attributes:
        draft (Mapping[str, Any]): The draft as the model returned it.
        rule (str): The failing step's code (:data:`spa.agent.citations.FAILURES`).
        at (str | None): The claim id, or the item or reason, that failed.
        checks (tuple[Check, ...]): Every failing check (:func:`diagnose`), beyond the first.
    """

    draft: Mapping[str, Any]
    rule: str
    at: str | None
    checks: tuple[Check, ...] = ()


@dataclass(frozen=True, slots=True)
class RunOutput:
    """What the run decided, before the candidate step or the ledger close.

    Attributes:
        state (InvestigationState): ``DRAFTED`` with a candidate, else ``INCOMPLETE`` or
            ``FAILED``.
        code (str | None): The closing code; None for ``DRAFTED``.
        failure_codes (tuple[str, ...]): The validator's codes, if it refused the draft.
        candidate (Candidate | None): The validated, rendered draft.
        manifest (ModelInputManifest | None): The producing request's manifest.
        lookup (Evidence | None): A5: the row the forced lookup released.
        usage (RunUsage): Calls, tokens and latency, as the calls reported them.
        stop_confirmed (bool | None): After a model mismatch, whether the month's stop
            was read back; None when there was no mismatch.
        refused (RefusedDraft | None): A refused draft, on synthetic evidence only.
        rules (tuple[Evidence, ...]): The rule run: the clauses its lookup released, none
            for the gap.
    """

    state: InvestigationState
    code: str | None
    failure_codes: tuple[str, ...]
    candidate: Candidate | None
    manifest: ModelInputManifest | None
    lookup: Evidence | None
    usage: RunUsage
    stop_confirmed: bool | None
    refused: RefusedDraft | None = None
    rules: tuple[Evidence, ...] = ()


def limits_for(prompt: Instructions) -> RunLimits:
    """The run's bounds for its prompt: one model call, or two for a forced lookup.

    Args:
        prompt (Instructions): The run's prompt.

    Returns:
        RunLimits: C4, the model calls and the pack's three tool calls plus the lookup.
    """
    return RunLimits(model_calls=2 if prompt.version in (A5.version, RULE.version) else 1)


class _StoppedError(Exception):
    def __init__(
        self,
        code: str,
        *,
        failure_codes: tuple[str, ...] = (),
        refused: RefusedDraft | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.failure_codes = failure_codes
        self.refused = refused


def _state(code: str) -> InvestigationState:
    # Only a revoked requester fails the investigation; every other stop is incomplete.
    return closes(AgentRefusal(code))[0] if code in AgentRefusal else InvestigationState.INCOMPLETE


def _digest(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, sort_keys=True, default=str)
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass
class _Run:
    binding: RunBinding
    guard: ToolGuard
    ports: AiPorts
    gate: RunGate
    lease: SendLease
    limits: RunLimits
    prompt: Instructions
    caller: str
    admission: ScreeningAdmission
    clock: Callable[[], datetime]
    model_attempts: int = 0
    """Chat attempts made, sent or not: what the run's call limit counts."""
    model_calls: int = 0
    """Chat attempts the gate confirmed as sent: what the run reports."""
    tool_calls: int = 0
    tokens: list[tuple[int, int, int | None]] = field(default_factory=list)
    latency_ms: int = 0
    released: dict[str, list[int]] = field(default_factory=dict)
    stop_confirmed: bool | None = None
    lookup: Evidence | None = None
    rules: tuple[Evidence, ...] = ()
    offer: Offer = field(default_factory=lambda: Offer((), (), (), (), ()))
    """The drafting request's offer; empty until that request is built."""
    shown: ModelInputManifest | None = None

    async def _one(self, name: str, args: str) -> Evidence:
        # Each of these templates releases exactly one row; anything else is a failed read.
        found = await self._tool(name, args)
        if len(found) != 1:
            raise _StoppedError(TOOL_FAILED)
        return found[0]

    async def _tool(self, name: str, args: str) -> tuple[Evidence, ...]:
        if self.tool_calls >= self.limits.tool_calls:
            raise _StoppedError(AgentRefusal.TOOL_LIMIT.value)
        self.tool_calls += 1
        result = await self.guard.call(name, args)
        if isinstance(result, ToolRefusal):
            raise _StoppedError(result.code.value)
        for e in result.evidence:
            self.released.setdefault(e.evidence_id, []).append(self.tool_calls)
        return result.evidence

    def _check(self, evidence: Sequence[Evidence], built: Pack) -> None:
        refused = dispatch_check(
            self.binding, evidence, self.prompt, caller=self.caller, texts=built.texts
        )
        if refused is not None:
            raise _StoppedError(refused)

    async def _screen(self, built: Pack) -> ScreenedContext:
        try:
            refused = await self.gate.recheck()
        except Exception:  # fail closed, as the send-boundary recheck does
            raise _StoppedError(TOOL_FAILED) from None
        if refused is not None:
            raise _StoppedError(refused.value)
        if not self.admission.admit(screening_plan("", built.texts)):
            raise _StoppedError(AgentRefusal.UNTRUSTED_LIMIT.value)
        async with self.lease.external_send():
            screened = await screen_untrusted(
                self.ports.shield, self.ports.pii, self.binding.tenant_id, "", built.texts
            )
        if isinstance(screened, Refusal):
            raise _StoppedError(refusal_code(screened, self.gate, screening=True))
        return screened

    async def _chat(self, request: ChatRequest) -> ChatResult:
        if self.model_attempts >= self.limits.model_calls:
            raise _StoppedError("model_limit")
        self.model_attempts += 1
        started = time.monotonic()
        async with self.lease.external_send():
            result = await self.ports.chat.complete(request)
        self.latency_ms += round((time.monotonic() - started) * 1000)
        if not isinstance(result, Refusal) or result.stage is Stage.AFTER_SENT:
            self.model_calls += 1
        if isinstance(result, Refusal):
            if result.reason is RefusalReason.MODEL_MISMATCH and self.gate.chat_ticket:
                # Stop the month before anything else; no next send, draft or retry.
                until = self.binding.dispatch_deadline + CLEANUP_GRACE
                try:
                    self.stop_confirmed = await self.gate.confirm_stop(
                        self.gate.chat_ticket, until=until
                    )
                except Refused:
                    self.stop_confirmed = False  # not read back, so never reported stopped
                raise _StoppedError(MODEL_MISMATCH)
            raise _StoppedError(refusal_code(result, self.gate))
        u = result.usage
        self.tokens.append((u.prompt_tokens, u.completion_tokens, u.reasoning_tokens))
        return result

    def _draft_request(
        self,
        built: Pack,
        screened: ScreenedContext,
        manifests: Mapping[int, ModelInputManifest],
        request_no: int,
    ) -> ChatRequest:
        self.offer = offer(
            manifests[request_no], manifests=manifests, registered=self.guard.registered,
            run_id=self.binding.run_id, request_no=request_no, status=self.binding.status,
        )  # fmt: skip
        remaining = self.limits.output_tokens - self.gate.used_output
        return ChatRequest(
            self.prompt, screened, max(1, min(DRAFT_CAP, remaining)),
            response_format=response_format(self.offer), facts=built.facts,
            reasoning_effort=EFFORT,
        )  # fmt: skip

    def _lookup_args(self, result: ChatResult, tool: str, keys: set[str]) -> dict[str, str]:
        # Anything but exactly one well-formed call for an issued payment ref is malformed.
        if len(result.tool_calls) != 1 or result.tool_calls[0].name != tool:
            raise _StoppedError(MODEL_MALFORMED)
        try:
            args = json.loads(result.tool_calls[0].arguments)
        except ValueError:
            raise _StoppedError(MODEL_MALFORMED) from None
        if not isinstance(args, dict) or args.keys() != keys:
            raise _StoppedError(MODEL_MALFORMED)
        if not all(isinstance(v, str) for v in args.values()):
            raise _StoppedError(MODEL_MALFORMED)
        ref = args["payment_ref"]
        if not ref.startswith("p") or not self.guard.refs.issued(ref):
            raise _StoppedError(MODEL_MALFORMED)
        return args

    def _lookup_ref(self, result: ChatResult) -> str:
        return self._lookup_args(result, LOOKUP, {"payment_ref"})["payment_ref"]

    def _built(
        self,
        case: Evidence,
        members: Sequence[Evidence],
        flags: Sequence[Evidence],
        rules: Sequence[Evidence] = (),
        lookup: tuple[str, str] | None = None,
    ) -> Pack:
        built = pack(case, members, flags, self.guard.refs, rules, lookup)
        if isinstance(built, AgentRefusal):
            raise _StoppedError(built.value)
        return built

    async def go(self) -> Candidate:
        case = await self._one("get_case", "{}")
        members = list(await self._tool("query_payments", '{"template":"case_members"}'))
        flags = await self._tool("list_case_flags", "{}")
        built = self._built(case, members, flags)
        self._check([case, *members, *flags], built)
        screened = await self._screen(built)
        first = manifest(self.binding.run_id, 1, built, screened)
        if self.prompt.version == RULE.version:
            return await self._rule_route(case, members, flags, built, screened, first)
        if self.prompt.version != A5.version:
            self.shown = first  # kept even if the draft fails: the request it was sent
            result = await self._chat(self._draft_request(built, screened, {1: first}, 1))
            return self._validated(result, {1: first}, 1)
        call_1 = ChatRequest(
            self.prompt, screened, LOOKUP_CAP, tools=(MEMBER_DETAIL,), facts=built.facts,
            tool_choice=LOOKUP, parallel_tool_calls=False, reasoning_effort=EFFORT,
        )  # fmt: skip
        ref = self._lookup_ref(await self._chat(call_1))
        args = json.dumps({"template": LOOKUP, "payment_ref": ref})
        found = await self._one("query_payments", args)
        self.lookup = found
        payment = found.source_binding["payment_id"]
        final = [found if m.source_binding["payment_id"] == payment else m for m in members]
        built_2 = self._built(case, final, flags)
        # The whole second request, so the lookup can't change the case's class mid-run.
        self._check([case, *final, *flags], built_2)
        # The same slots need no new screening; a new one is screened and admitted first.
        screened_2 = screened if built_2.texts == built.texts else await self._screen(built_2)
        second = manifest(self.binding.run_id, 2, built_2, screened_2)
        self.shown = second  # so a failed draft still shows which payment was looked up
        manifests = {1: first, 2: second}
        result = await self._chat(self._draft_request(built_2, screened_2, manifests, 2))
        return self._validated(result, manifests, 2)

    async def _rule_route(
        self,
        case: Evidence,
        members: Sequence[Evidence],
        flags: Sequence[Evidence],
        built: Pack,
        screened: ScreenedContext,
        first: ModelInputManifest,
    ) -> Candidate:
        call_1 = ChatRequest(
            self.prompt, screened, LOOKUP_CAP, tools=(FIND_RULE_TOOL,), facts=built.facts,
            tool_choice=FIND_RULE, parallel_tool_calls=False, reasoning_effort=EFFORT,
        )  # fmt: skip
        args = self._lookup_args(await self._chat(call_1), FIND_RULE, {"topic", "payment_ref"})
        later = {pair[1] for pair in pairs(first).values()}
        if args["topic"] not in TOPICS or args["payment_ref"] not in later:
            raise _StoppedError(MODEL_MALFORMED)
        # Only a flagged pair's later payment; none found is an answer: the draft states the gap.
        self.rules = await self._tool(FIND_RULE, json.dumps(args, sort_keys=True))
        lookup = (args["topic"], args["payment_ref"])
        built_2 = self._built(case, members, flags, self.rules, lookup)
        # The clauses must share the case's one class, or nothing is sent.
        self._check([case, *members, *flags, *self.rules], built_2)
        second = manifest(self.binding.run_id, 2, built_2, screened)
        self.shown = second
        manifests = {1: first, 2: second}
        result = await self._chat(self._draft_request(built_2, screened, manifests, 2))
        return self._validated(result, manifests, 2)

    def _validated(
        self, result: ChatResult, manifests: Mapping[int, ModelInputManifest], request_no: int
    ) -> Candidate:
        self.shown = manifests[request_no]
        if not result.content or result.tool_calls:
            raise _StoppedError(MODEL_MALFORMED)
        # The server's completion from the offer; the validator still decides on the result.
        content = complete(result.content, self.offer, manifests[request_no])
        checked = validate(
            content, run_id=self.binding.run_id, request_no=request_no,
            manifests=manifests, registered=self.guard.registered, status=self.binding.status,
        )  # fmt: skip
        if isinstance(checked, Invalid):
            # Off-schema text is the model's malformed answer; anything later is a citation.
            code = MODEL_MALFORMED if checked.codes == ("schema",) else CITATION_INVALID
            refused = None
            if code == CITATION_INVALID and self._synthetic():
                # A parsed draft is closed codes and refs; synthetic data makes it safe to keep.
                checks: tuple[Check, ...] = ()
                with contextlib.suppress(Exception):  # a diagnosis never changes the outcome
                    checks = diagnose(
                        content, run_id=self.binding.run_id, request_no=request_no,
                        manifests=manifests, registered=self.guard.registered,
                        status=self.binding.status,
                    )  # fmt: skip
                refused = RefusedDraft(json.loads(content), checked.codes[0], checked.at, checks)
            raise _StoppedError(code, failure_codes=checked.codes, refused=refused)
        return self._candidate(checked, json.loads(content))

    def _synthetic(self) -> bool:
        released = self.guard.registered.values()
        return bool(released) and all(e.provenance == SYNTHETIC for e in released)

    def _candidate(self, valid: Valid, draft: dict[str, Any]) -> Candidate:
        rendered = render(valid)
        shown = _manifest_json(valid.shown)
        return Candidate(
            assessment=rendered.assessment, claims=rendered.claims,
            reasoning=rendered.reasoning, missing=rendered.missing,
            next_steps=rendered.next_steps, limitations=rendered.limitations,
            model=chat_identity(PRICE_VERSION), prompt_version=self.prompt.version,
            generated_at=self.clock(), draft=draft, manifest=shown,
            candidate_digest=_digest({"draft": draft, "manifest": shown}),
            registrations=tuple(
                _registration(e, tuple(self.released.get(e.evidence_id, ())))
                for e in valid.registered.values()
            ),
        )  # fmt: skip

    def usage(self) -> RunUsage:
        prompt = sum(t[0] for t in self.tokens) if self.tokens else None
        completion = sum(t[1] for t in self.tokens) if self.tokens else None
        reasoning = [t[2] for t in self.tokens if t[2] is not None]
        return RunUsage(
            model=chat_identity(PRICE_VERSION) if self.tokens else None,
            model_calls=self.model_calls, model_attempts=self.model_attempts,
            tool_calls=self.tool_calls,
            prompt_tokens=prompt, completion_tokens=completion,
            reasoning_tokens=sum(reasoning) if reasoning else None,
            # The ledger holds the money truth; the run doesn't copy it here.
            reserved_micro=None, settled_micro=None,
            latency_ms=self.latency_ms if self.model_attempts else None,
        )  # fmt: skip


def _manifest_json(shown: ModelInputManifest) -> dict[str, Any]:
    """The manifest as stored: text slots as digests only."""
    return {
        "run_id": str(shown.run_id),
        "request_no": shown.request_no,
        "entries": [
            {
                "ref": e.ref, "path": e.path, "evidence_id": e.evidence_id, "type": e.type,
                "unit": e.unit,
                "displayed": {"sha256": _digest(e.displayed)} if e.type == "text" else e.displayed,
            }
            for e in shown.entries
        ],
        "relations": [{"flag": r.flag, "role": r.role, "member": r.member}
                      for r in shown.relations],
    }  # fmt: skip


def _registration(e: Evidence, request_nos: tuple[int, ...]) -> Registration:
    text = {k: _digest(v) for k, v in e.fields.items() if k in _TEXT_FIELDS and v is not None}
    fields = {k: v for k, v in e.fields.items() if k not in _TEXT_FIELDS}
    return Registration(
        e.evidence_id, e.kind.value, request_nos, dict(e.source_binding), fields, text,
        e.provenance,
    )  # fmt: skip


async def run_investigation(
    binding: RunBinding,
    guard: ToolGuard,
    ports: AiPorts,
    gate: RunGate,
    lease: SendLease,
    limits: RunLimits,
    prompt: Instructions,
    *,
    caller: str = WORKER,
    admission: ScreeningAdmission | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> RunOutput:
    """Run one bounded investigation, inside the run's ``spend_scope``.

    Args:
        binding (RunBinding): The run's binding.
        guard (ToolGuard): The run's tool guard (its refs and registry are this run's).
        ports (AiPorts): The AI ports, metered through ``gate``.
        gate (RunGate): The run's gate.
        lease (SendLease): The delivery's lease.
        limits (RunLimits): The run's bounds (:func:`limits_for`).
        prompt (Instructions): One of the fixed prompts.
        caller (str): Who is dispatching; only the worker may.
        admission (ScreeningAdmission | None): The run's screening totals; a fresh one
            by default.
        clock (Callable[[], datetime]): The time a candidate is stamped with.

    Returns:
        RunOutput: ``DRAFTED`` with a candidate, or the closing state and code.
    """
    run = _Run(binding, guard, ports, gate, lease, limits, prompt, caller,
               admission or ScreeningAdmission(), clock)  # fmt: skip
    try:
        candidate = await run.go()
    except _StoppedError as stopped:
        return RunOutput(
            _state(stopped.code), stopped.code, stopped.failure_codes, None, run.shown,
            run.lookup, run.usage(), run.stop_confirmed, stopped.refused, run.rules,
        )  # fmt: skip
    return RunOutput(InvestigationState.DRAFTED, None, (), candidate, run.shown, run.lookup,
                     run.usage(), run.stop_confirmed, rules=run.rules)  # fmt: skip
