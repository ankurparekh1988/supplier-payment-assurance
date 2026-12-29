"""A chat call through the real transport and gate, answered with a chosen model identity."""

from dataclasses import dataclass, field
from typing import Any

import httpx

from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import Attempt, ChatResult, Refusal, Ticket, Usage
from spa.app.prices import PRICE_VERSION, chat_identity
from spa.app.spend import LedgerGate, RunScope, spend_scope
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.support import World

PINNED = chat_identity(PRICE_VERSION)
CONFIG = AzureAiConfig(
    openai_endpoint="https://synthetic-aoai.openai.azure.com",
    safety_endpoint="https://synthetic-safety.cognitiveservices.azure.com",
    language_endpoint="https://synthetic-lang.cognitiveservices.azure.com",
    chat_deployment="chat",
    embedding_deployment="embed",
    openai_scope="https://ai.azure.com/.default",
    cognitive_scope="https://cognitiveservices.azure.com/.default",
)


@dataclass
class Tickets:
    """The real gate, keeping each ticket it issued (as the per-run gate does)."""

    gate: LedgerGate
    issued: list[Ticket] = field(default_factory=list)

    async def reserve(self, attempt: Attempt) -> Ticket:
        ticket = await self.gate.reserve(attempt)
        self.issued.append(ticket)
        return ticket

    async def mark_sent(self, ticket: Ticket) -> bool:
        return await self.gate.mark_sent(ticket)

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        await self.gate.settle(ticket, usage, request_id=request_id)

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        await self.gate.unknown(ticket, request_id=request_id)


async def answered(
    world: World, scope: RunScope, body: dict[str, Any]
) -> tuple[ChatResult | Refusal, Tickets]:
    """One chat call under ``scope``, answered with ``body``."""
    tickets = Tickets(world.gate())
    transport = httpx.MockTransport(lambda _: httpx.Response(200, content=fixtures.body(body)))
    async with (
        azure_clients(CONFIG, FakeCredential([]), transport=transport) as ports_for,
        spend_scope(scope),
    ):
        ports = ports_for(tickets)
        context = await fixtures.screened_context()
        result = await ports.chat.complete(fixtures.chat_request(context))
    return result, tickets
