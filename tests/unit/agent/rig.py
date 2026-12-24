"""One run's runner, wired for real: the memory ledger, ``LedgerGate``, ``RunGate``, the
SPA-23 guard over memory reads, and the real metered adapters over ``httpx.MockTransport``.

Shield and PII answer clean; chat replays a script of response bodies.
"""

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

from spa.adapters.metered import (
    CHAT_PATH,
    PII_PATH,
    SHIELD_PATH,
    AzureChat,
    AzurePii,
    AzureShield,
    MeteredTransport,
    ScopedTokens,
)
from spa.agent.gate import RunGate, RunLimits
from spa.agent.guard import ToolGuard, ToolLimits
from spa.agent.ports import RunBinding
from spa.agent.runner import RunOutput, limits_for, run_investigation
from spa.app.ai import AiPorts, Attempt, Instructions, ScreeningAdmission, Ticket, Usage
from spa.app.spend import LedgerGate, RunScope, spend_scope
from spa.testing.ai_fake import FakeEmbedder
from tests.unit.agent.memory import MemoryReads, binding
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.support import World, opened, running

ENDPOINT = "https://synthetic.cognitiveservices.azure.com"
SCOPE = "https://cognitiveservices.azure.com/.default"


def tool_call(
    name: str = "member_detail", arguments: str = '{"payment_ref":"p2"}'
) -> dict[str, Any]:
    return {"id": f"call_{name}", "type": "function",
            "function": {"name": name, "arguments": arguments}}  # fmt: skip


def calls(*made: dict[str, Any]) -> dict[str, Any]:
    """A chat body asking for tool calls."""
    return fixtures.chat_body(content=None, finish="tool_calls", tool_calls=list(made))


def answer(draft: dict[str, Any] | str) -> dict[str, Any]:
    """A chat body answering with a draft."""
    return fixtures.chat_body(content=draft if isinstance(draft, str) else json.dumps(draft))


@dataclass
class Recorder:
    """The ledger's gate, recording each attempt it was asked to reserve."""

    gate: LedgerGate
    attempts: list[Attempt] = field(default_factory=list)

    async def reserve(self, attempt: Attempt) -> Ticket:
        self.attempts.append(attempt)
        return await self.gate.reserve(attempt)

    async def mark_sent(self, ticket: Ticket) -> bool:
        return await self.gate.mark_sent(ticket)

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        await self.gate.settle(ticket, usage, request_id=request_id)

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        await self.gate.unknown(ticket, request_id=request_id)

    async def confirm_stop(self, ticket: Ticket, *, until: Any) -> bool:
        return await self.gate.confirm_stop(ticket, until=until)


@dataclass
class TokenHook(FakeCredential):
    """A credential that runs ``hook`` while each token is requested (the token wait)."""

    hook: Callable[[], None] | None = None

    async def get_token(self, *scopes: str, **kw: Any) -> Any:
        if self.hook is not None:
            self.hook()
        return await super().get_token(*scopes, **kw)


@dataclass
class SendLease:
    """A lease that allows one outside call at a time and journals each."""

    journal: list[str]
    sending: bool = False

    @asynccontextmanager
    async def external_send(self) -> AsyncIterator[int]:
        if self.sending:
            raise RuntimeError("an external attempt is already in flight on this lease")
        self.sending = True
        self.journal.append("external_send")
        try:
            yield 1
        finally:
            self.sending = False


@dataclass
class Rig:
    """Everything one runner test drives and inspects."""

    world: World
    scope: RunScope
    reads: MemoryReads
    script: list[dict[str, Any]]
    binding: RunBinding = field(default_factory=binding)
    journal: list[str] = field(default_factory=list)
    requests: list[httpx.Request] = field(default_factory=list)
    on_send: Callable[[httpx.Request], None] | None = None
    on_token: Callable[[], None] | None = None
    """Runs during each token wait: after reservation, before the send-boundary recheck."""
    recorder: Recorder = field(init=False)
    lease: SendLease = field(init=False)

    def __post_init__(self) -> None:
        self.recorder = Recorder(self.world.gate())
        self.lease = SendLease(self.journal)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.lstrip("/")
        self.journal.append(f"send:{path}")
        assert self.lease.sending, "sent outside external_send"
        if self.on_send is not None:
            self.on_send(request)
        payload = json.loads(request.content)
        if path == SHIELD_PATH:
            body: Any = fixtures.shield_body(False, [False] * len(payload["documents"]))
        elif path == PII_PATH:
            docs = payload["analysisInput"]["documents"]
            body = fixtures.pii_body([(d["id"], []) for d in docs])
        else:
            assert path == CHAT_PATH
            body = self.script.pop(0)
        return httpx.Response(200, content=fixtures.body(body))

    def _token_wait(self) -> None:
        if self.on_token is not None:
            self.on_token()

    def ports(self, gate: RunGate) -> AiPorts:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self._respond))
        # Expired at once, so every attempt waits for its own token.
        tokens = ScopedTokens(TokenHook([], expires_on=0, hook=self._token_wait))
        metered = MeteredTransport(client, tokens, gate)
        return AiPorts(
            AzureShield(metered, ENDPOINT, SCOPE),
            AzurePii(metered, ENDPOINT, SCOPE),
            FakeEmbedder(),
            AzureChat(metered, ENDPOINT, SCOPE, "synthetic-chat"),
        )

    def sent(self, path: str) -> list[dict[str, Any]]:
        """The JSON bodies sent to ``path``."""
        return [json.loads(r.content) for r in self.requests if r.url.path.lstrip("/") == path]

    def reservations(self) -> list[dict[str, Any]]:
        return [dict(d) for k, d in self.world.docs().items() if k.startswith("res:")]

    async def run(
        self,
        prompt: Instructions,
        *,
        caller: str = "worker",
        admission: ScreeningAdmission | None = None,
        limits: RunLimits | None = None,
    ) -> RunOutput:
        limits = limits or limits_for(prompt)
        gate = RunGate(self.recorder, limits, self.binding, self.reads, clock=self.world.clock)
        self.gate = gate
        guard = ToolGuard(self.binding, self.reads, ToolLimits())
        async with spend_scope(self.scope):
            return await run_investigation(
                self.binding, guard, self.ports(gate), gate, self.lease, limits, prompt,
                caller=caller, admission=admission, clock=self.world.clock,
            )  # fmt: skip


async def rig(*script: dict[str, Any], reads: MemoryReads | None = None) -> Rig:
    """A run claimed and started on an enabled month, with the chat script given."""
    world = await opened()
    return Rig(world, await running(world), reads or MemoryReads(), list(script))
