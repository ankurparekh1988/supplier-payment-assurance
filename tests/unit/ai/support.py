"""Test-only spend gate and credential that record the frozen order of every attempt."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from azure.core.credentials import AccessToken

from spa.adapters.metered import MeteredTransport, ScopedTokens
from spa.app.ai import Attempt, GateRefusedError, RefusalReason, Ticket, Usage

Step = tuple[Any, ...]


@dataclass
class RecordingGate:
    """Records reserve, mark_sent, settle and unknown into a shared journal."""

    journal: list[Step] = field(default_factory=list)
    refuse: RefusalReason | None = None
    confirm: bool | Exception = True
    settle_error: Exception | None = None
    unknown_error: BaseException | None = None
    attempts: list[Attempt] = field(default_factory=list)

    async def reserve(self, attempt: Attempt) -> Ticket:
        self.journal.append(("reserve", attempt.operation))
        self.attempts.append(attempt)
        if self.refuse is not None:
            raise GateRefusedError(self.refuse)
        return Ticket(f"t{len(self.attempts)}")

    async def mark_sent(self, ticket: Ticket) -> bool:
        self.journal.append(("mark_sent", ticket.value))
        if isinstance(self.confirm, Exception):
            raise self.confirm
        return self.confirm

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        self.journal.append(("settle", ticket.value, usage))
        if self.settle_error is not None:
            raise self.settle_error

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        self.journal.append(("unknown", ticket.value))
        if self.unknown_error is not None:
            raise self.unknown_error

    def names(self) -> list[str]:
        return [str(step[0]) for step in self.journal]


@dataclass
class FakeCredential:
    """An AsyncTokenCredential that journals each request; it never reaches Entra."""

    journal: list[Step]
    fail: bool = False
    expires_on: int = 4_000_000_000
    closed: bool = False

    async def get_token(self, *scopes: str, **_: Any) -> AccessToken:
        self.journal.append(("token", *scopes))
        if self.fail:
            raise RuntimeError("synthetic credential failure")
        return AccessToken(f"synthetic-token-{len(self.journal)}", self.expires_on)

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeCredential":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()


class TrickleStream(httpx.AsyncByteStream):
    """A body that never finishes: one byte at a time, forever."""

    def __init__(self) -> None:
        self.closed = False

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            await asyncio.sleep(0.01)
            yield b" "

    async def aclose(self) -> None:
        self.closed = True


class ClosingStream(httpx.AsyncByteStream):
    """A fixed body that records being closed."""

    def __init__(self, body: bytes, chunk: int = 65_536) -> None:
        self.body, self.chunk, self.closed, self.read = body, chunk, False, 0

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for i in range(0, len(self.body), self.chunk):
            self.read += 1
            yield self.body[i : i + self.chunk]

    async def aclose(self) -> None:
        self.closed = True


Handler = Callable[[httpx.Request], Any]


@dataclass
class Harness:
    """One transport wired to a recording gate, a fake credential and a mock handler."""

    gate: RecordingGate
    credential: FakeCredential
    requests: list[httpx.Request]
    transport: MeteredTransport
    client: httpx.AsyncClient


def harness(
    handler: Handler,
    *,
    token_fails: bool = False,
    deadline: float | None = None,
    **gate_options: Any,
) -> Harness:
    journal: list[Step] = []
    requests: list[httpx.Request] = []
    gate = RecordingGate(journal, **gate_options)
    credential = FakeCredential(journal, fail=token_fails)

    async def record(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        journal.append(("request", request.url.path))
        result = handler(request)
        if asyncio.iscoroutine(result):
            result = await result
        assert isinstance(result, httpx.Response)
        return result

    client = httpx.AsyncClient(transport=httpx.MockTransport(record), follow_redirects=False)
    tokens = ScopedTokens(credential)
    transport = MeteredTransport(client, tokens, gate, deadline=deadline)
    return Harness(gate, credential, requests, transport, client)
