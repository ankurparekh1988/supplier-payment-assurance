"""The live agent's composition: one approved, bounded, metered run per consume execution.

``spa.jobs`` composes this only in azure mode with the ledger configured and an approval
set (design §9.3 and §9.4). It sits outside ``spa.agent`` because it wires the database reads,
the case-file steps and the metered adapters together.
"""

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Final, Literal
from uuid import UUID

from spa.agent.gate import RunGate
from spa.agent.guard import ToolGuard, ToolLimits
from spa.agent.ports import AgentReads, AgentRefusal, RunAuthority, RunBinding, utcnow
from spa.agent.prompts import A5
from spa.agent.runner import RefusedDraft, RunOutput, limits_for, run_investigation
from spa.app.ai import (
    AiOperation,
    AiPorts,
    CallTrace,
    Instructions,
    SpendGate,
    call_trail,
    run_ref,
)
from spa.app.case_file import CaseFileSteps, RunRecord, StepOutcome
from spa.app.investigations import RUN, RunRequest, RunResult
from spa.app.spend import RunScope, spend_scope
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import Lease, StepRefusedError, Task

logger = logging.getLogger("spa.agent")

APPROVAL_KIND: Final = "spa24.live-approval/1"
AGENT_START_CUTOFF: Final = timedelta(seconds=90)
"""The 300 s execution less a 90 s run, 90 s of cleanup and a 30 s margin (design §9.3)."""


def approval_digest(request: RunRequest, prompt: str) -> str:
    """One request's own digest: its start step stores it, once per tenant (ADR 0019).

    Args:
        request (RunRequest): The started run's request: tenant, case, run number and
            requester.
        prompt (str): The prompt version the run will use.

    Returns:
        str: SHA-256 hex over the compact, key-sorted canonical JSON.
    """
    canonical = json.dumps(
        {
            "kind": APPROVAL_KIND,
            "tenant": str(request.tenant_id),
            "case": str(request.case_id),
            "run_no": request.run_no,
            "requester_directory": str(request.requester_directory),
            "requester_oid": str(request.requester_oid),
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ExecutionBound:
    """One agent run per consume execution, started only before the cut-off (design §9.3)."""

    def __init__(
        self,
        stop: asyncio.Event,
        *,
        started: float | None = None,
        cutoff: timedelta = AGENT_START_CUTOFF,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """Keep the execution's start.

        Args:
            stop (asyncio.Event): The consume loop's stop; set once a run enters.
            started (float | None): When the process started, on ``clock``; now if None.
            cutoff (timedelta): After this, no run delivery is acquired.
            clock (Callable[[], float]): Monotonic seconds.
        """
        self._stop = stop
        self._cutoff = cutoff.total_seconds()
        self._clock = clock
        self._started = clock() if started is None else started
        self._entered = False
        self.stop_unverified = False
        """Set when a run's mismatch stop wasn't read back; the process then exits non-zero."""

    def admits(self, task: Task) -> bool:
        """Whether the consumer may acquire this task now.

        Args:
            task (Task): The task about to be acquired.

        Returns:
            bool: False once a run has entered; for a run task, also after the cut-off.
        """
        if self._entered:
            return False
        if task.envelope.event_type != RUN:
            return True
        return self._clock() - self._started < self._cutoff

    def enter(self) -> None:
        """A run delivery entered the runner: receive nothing more in this execution."""
        self._entered = True
        self._stop.set()


def consume_exit(bound: ExecutionBound | None) -> int:
    """The consume process's exit status: non-zero whenever a stop wasn't read back.

    Args:
        bound (ExecutionBound | None): The execution's bound; None in fake mode.

    Returns:
        int: 1 after an unverified stop, even if the run's close then failed; else 0.
    """
    return 1 if bound is not None and bound.stop_unverified else 0


REFUSALS: Final = frozenset(r.value for r in AgentRefusal)
"""The guard's refusal codes: an A5 run closed by one had its lookup refused."""
LookupMember = Literal["flag_later", "flag_earlier", "other", "ambiguous", "none"]


def lookup_member(out: RunOutput) -> LookupMember:
    """Which member the A5 lookup released, judged against the one flag's pair.

    Args:
        out (RunOutput): The run's output, with its producing manifest and lookup.

    Returns:
        LookupMember: ``ambiguous`` unless the manifest holds exactly one flag;
        ``none`` without a lookup.
    """
    if out.lookup is None or out.manifest is None:
        return "none"
    flags = {r.flag for r in out.manifest.relations}
    if len(flags) != 1:
        return "ambiguous"
    ends = {r.role: r.member for r in out.manifest.relations}
    evidence = {e.ref: e.evidence_id for e in out.manifest.entries}
    for role, label in (("later", "flag_later"), ("earlier", "flag_earlier")):
        if role in ends and evidence.get(ends[role]) == out.lookup.evidence_id:
            return label  # type: ignore[return-value]
    return "other"


def _binds_lookup(out: RunOutput) -> bool:
    if out.lookup is None or out.manifest is None or out.manifest.request_no != 2:
        return False
    return any(e.evidence_id == out.lookup.evidence_id for e in out.manifest.entries)


def _rules(out: RunOutput) -> str:
    # Topic codes and counts only: the payment ref a lookup names stays out of the log.
    lookups = out.manifest.lookups if out.manifest is not None else ()
    return ",".join(f"{lookup.topic}:{lookup.found}" for lookup in lookups) or "none"


def _texts(out: RunOutput) -> str:
    # How many distinct supplier texts were screened and shown: 0 for a published case.
    if out.manifest is None:
        return "none"
    return str(len({e.ref for e in out.manifest.entries if e.ref.startswith("t")}))


def _calls(trail: Sequence[CallTrace]) -> str:
    made, chats = [], 0
    for trace in trail:
        if trace.operation is AiOperation.CHAT:
            chats += 1
            made.append(f"{chats}:chat:{trace.call_ref}")
        else:
            made.append(f"s:{trace.operation.value}:{trace.call_ref}")
    return ",".join(made) or "none"


def run_summary(
    rid: UUID, prompt: str, out: RunOutput, trail: Sequence[CallTrace], registered: bool
) -> str:
    """The run's one evidence line: codes, counts and masked references only.

    Args:
        rid (UUID): The ledger run id (masked here).
        prompt (str): The prompt version.
        out (RunOutput): The run's output.
        trail (Sequence[CallTrace]): Every attempt it reserved, in order.
        registered (bool): Whether the candidate step committed its registrations.

    Returns:
        str: ``agent.run_summary`` and its fields.
    """
    if out.lookup is not None:
        lookup = "released"
    elif prompt == A5.version and out.usage.model_calls:
        lookup = "refused" if out.code in REFUSALS else "not_released"
    else:
        lookup = "none"
    fields = (
        ("run_ref", run_ref(rid)), ("prompt", prompt), ("outcome", out.state.value),
        ("code", out.code or "none"), ("failures", ",".join(out.failure_codes) or "none"),
        ("lookup", lookup), ("lookup_member", lookup_member(out)),
        ("registered", "committed" if registered else "none"),
        ("request2_binds_lookup", str(_binds_lookup(out)).lower()), ("rules", _rules(out)),
        ("texts", _texts(out)), ("calls", _calls(trail)),
    )  # fmt: skip
    return "agent.run_summary " + " ".join(f"{k}={v}" for k, v in fields)


def refused_line(rid: UUID, prompt: str, refused: RefusedDraft) -> str:
    """A refused synthetic draft's own line, beside the run's evidence line.

    Args:
        rid (UUID): The ledger run id (masked here).
        prompt (str): The prompt version.
        refused (RefusedDraft): The draft, its failing rule and where it failed.

    Returns:
        str: ``agent.refused_draft``, its fields, every failing check and the draft as
        compact JSON, last.
    """
    draft = json.dumps(refused.draft, separators=(",", ":"), sort_keys=True)
    checks = ",".join(f"{code}:{at or 'none'}" for code, at in refused.checks) or "none"
    return (
        f"agent.refused_draft run_ref={run_ref(rid)} prompt={prompt} rule={refused.rule} "
        f"at={refused.at or 'none'} checks={checks} draft={draft}"
    )


def run_trail(rid: UUID, prompt: str, trail: Sequence[CallTrace]) -> str:
    """The evidence line of a run that ended before its output: its run and calls only.

    Args:
        rid (UUID): The ledger run id (masked here).
        prompt (str): The prompt version.
        trail (Sequence[CallTrace]): Every attempt it reserved, in order.

    Returns:
        str: ``agent.run_trail`` with ``run_ref``, ``prompt`` and ``calls``.
    """
    return f"agent.run_trail run_ref={run_ref(rid)} prompt={prompt} calls={_calls(trail)}"


ReadsFor = Callable[[RunAuthority], AgentReads]
PortsFor = Callable[[SpendGate], AiPorts]


class LiveRunner:
    """Runs one approved investigation over this delivery's ledger, through fenced steps."""

    def __init__(
        self,
        reads_for: ReadsFor,
        ports_for: PortsFor,
        prompt: Instructions,
        bound: ExecutionBound,
        steps: CaseFileSteps,
        *,
        deployment: str,
        clock: Callable[[], datetime] = utcnow,
        label: str | None = None,
    ) -> None:
        """Wire the runner.

        Args:
            reads_for (ReadsFor): The agent's reads over a run authority.
            ports_for (PortsFor): Metered ports over a run's gate.
            prompt (Instructions): The prompt every run uses.
            bound (ExecutionBound): The execution's one-run bound and exit signal.
            steps (CaseFileSteps): The fenced case-file steps.
            deployment (str): The chat deployment the run records.
            clock (Callable[[], datetime]): The run's clock.
            label (str | None): Tests only: the model name recorded instead of the real one.
        """
        self._reads_for = reads_for
        self._ports_for = ports_for
        self._prompt = prompt
        self._bound = bound
        self._steps = steps
        self._deployment = deployment
        self._clock = clock
        self._label = label

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        """Run a started run, once per request.

        Returns:
            RunResult: ``DRAFTED`` once its candidate is written, else the closing code.
        """
        self._bound.enter()
        prompt = self._prompt
        digest = approval_digest(request, prompt.version)
        reads = self._reads_for(runs)
        binding = await reads.bind_run(task, rid, lease.gen, takeover)
        if not isinstance(binding, RunBinding):
            return RunResult("INCOMPLETE", binding.value)
        record = _record(binding, digest, prompt.version, self._deployment)
        started = await lease.fenced_step(lambda s: self._steps.start(task, s, record))
        if started is not StepOutcome.STARTED:
            return RunResult("INCOMPLETE", started.value)
        limits = limits_for(prompt)
        gate = RunGate(runs.gate(), limits, binding, reads, clock=self._clock)
        guard = ToolGuard(binding, reads, ToolLimits(), clock=self._clock)
        scope = RunScope(binding.tenant_id, rid, binding.outbox_id, lease.gen,
                         takeover.generation, lease.renew)  # fmt: skip
        with call_trail() as trail:
            try:
                async with spend_scope(scope):
                    out = await run_investigation(
                        binding, guard, self._ports_for(gate), gate, lease, limits, prompt,
                        clock=self._clock,
                    )  # fmt: skip
            except BaseException:
                # The calls already reserved must still be matched to this run.
                logger.info(run_trail(rid, prompt.version, trail))
                raise
        unverified = out.stop_confirmed is False
        if unverified:
            # Before any step that could fail: the exit and the error must survive them.
            self._bound.stop_unverified = True
            logger.error("agent.stop_unverified run_ref=%s", run_ref(rid))
        registered = False
        try:
            result = await self._finish(task, rid, lease, out)
            registered = result.outcome == "DRAFTED"
            return replace(result, stop_unverified=True) if unverified else result
        finally:
            logger.info(run_summary(rid, prompt.version, out, trail, registered))
            if out.refused is not None:
                logger.info(refused_line(rid, prompt.version, out.refused))

    async def _finish(self, task: Task, rid: UUID, lease: Lease, out: RunOutput) -> RunResult:
        model = self._label
        if out.candidate is None:
            usage = out.usage if model is None else replace(
                out.usage, model=model if out.usage.model else None
            )  # fmt: skip
            try:
                closed = await lease.fenced_step(
                    lambda s: self._steps.close(
                        task, s, rid, out.state, out.code or "", usage, out.failure_codes
                    )
                )
            except StepRefusedError:
                # Authority went: nothing is written, the ledger still closes, and the
                # consumer's own check finishes the run as revoked.
                return RunResult("INCOMPLETE", "actor_revoked")
            if closed is StepOutcome.NOT_OWNED:
                return RunResult("INCOMPLETE", closed.value)
            return RunResult(out.state.value, out.code)
        drafted = out.candidate if model is None else replace(out.candidate, model=model)
        usage = out.usage if model is None else replace(out.usage, model=model)
        done = await lease.fenced_step(
            lambda s: self._steps.candidate(task, s, rid, drafted, usage)
        )
        if done is StepOutcome.DRAFTED:
            return RunResult("DRAFTED", None)
        return RunResult("INCOMPLETE", done.value)


def _record(b: RunBinding, digest: str, prompt: str, deployment: str) -> RunRecord:
    return RunRecord(
        tenant_id=b.tenant_id, investigation_id=b.investigation_id, run_no=b.run_no,
        attempt=b.attempt, run_id=b.run_id, case_id=b.case_id, revision_no=b.revision_no,
        requester_directory=b.requester_directory, requester_oid=b.requester_oid,
        case_status=b.status, case_version=b.case_version, build_id=b.build_id,
        build_generation=b.build_generation, ledger_generation=b.ledger_generation,
        approval_digest=digest, prompt_version=prompt, deployment=deployment,
        restricted_class=b.restricted_class,
    )  # fmt: skip
