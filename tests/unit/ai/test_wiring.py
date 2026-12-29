"""AC2, AC4, AC6 through the real ``azure_clients`` factory, with the recording gate."""

from typing import Any

import httpx

from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import (
    Refusal,
    RefusalReason,
    ScreenedContext,
    Stage,
    screen_untrusted,
)
from spa.app.ai_cache import CachedShield
from spa.app.ai_text import shield_pieces, text_records
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential, RecordingGate

OPENAI_SCOPE = "https://ai.azure.com/.default"
COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"
CONFIG = AzureAiConfig(
    openai_endpoint="https://synthetic-aoai.openai.azure.com",
    safety_endpoint="https://synthetic-safety.cognitiveservices.azure.com",
    language_endpoint="https://synthetic-lang.cognitiveservices.azure.com",
    chat_deployment="chat",
    embedding_deployment="embed",
    openai_scope=OPENAI_SCOPE,
    cognitive_scope=COGNITIVE_SCOPE,
)


def shield_clean(request: httpx.Request) -> httpx.Response:
    import json

    documents = json.loads(request.content)["documents"]
    body = fixtures.shield_body(False, [False] * len(documents))
    return httpx.Response(200, content=fixtures.body(body))


async def test_the_real_client_follows_no_redirect() -> None:
    journal: list[tuple[Any, ...]] = []
    requests: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://elsewhere.example/"})

    gate = RecordingGate(journal)
    credential = FakeCredential(journal)
    async with azure_clients(
        CONFIG, credential, transport=httpx.MockTransport(redirect)
    ) as ports_for:
        p = ports_for(gate)
        assert await p.embedder.embed(["x"]) == Refusal(RefusalReason.REJECTED, Stage.AFTER_SENT)
    assert len(requests) == 1
    assert credential.closed


async def test_each_adapter_asks_for_its_own_service_scope() -> None:
    journal: list[tuple[Any, ...]] = []
    hosts: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(500)

    gate = RecordingGate(journal)
    credential = FakeCredential(journal)
    async with azure_clients(
        CONFIG, credential, transport=httpx.MockTransport(answer)
    ) as ports_for:
        p = ports_for(gate)
        await p.shield.screen("q", [])
        await p.pii.detect(fixtures.TENANT, ["x"])
        await p.embedder.embed(["x"])
        context = await fixtures.screened_context()
        await p.chat.complete(fixtures.chat_request(context))
    assert hosts == [
        "synthetic-safety.cognitiveservices.azure.com",
        "synthetic-lang.cognitiveservices.azure.com",
        "synthetic-aoai.openai.azure.com",
        "synthetic-aoai.openai.azure.com",
    ]
    # Tokens are reused per scope: one request for each of the two scopes, in order.
    assert [s for s in journal if s[0] == "token"] == [
        ("token", COGNITIVE_SCOPE),
        ("token", OPENAI_SCOPE),
    ]


async def test_a_cache_hit_makes_no_reservation() -> None:
    journal: list[tuple[Any, ...]] = []
    gate = RecordingGate(journal)
    transport = httpx.MockTransport(shield_clean)
    async with azure_clients(CONFIG, FakeCredential(journal), transport=transport) as ports_for:
        p = ports_for(gate)
        shield = CachedShield(p.shield)
        await shield.screen("q", ["d"])
        await shield.screen("q", ["d"])
    assert [s[0] for s in journal].count("reserve") == 1


async def test_text_records_count_the_repeated_task_and_the_overlap() -> None:
    journal: list[tuple[Any, ...]] = []
    gate = RecordingGate(journal)
    task = "t" * 1_500
    item = "".join(chr(0x61 + i % 26) for i in range(60_000))
    transport = httpx.MockTransport(shield_clean)

    class NoPii:
        async def detect(self, tenant_id: Any, texts: Any) -> list[list[Any]]:
            return [[] for _ in texts]

    async with azure_clients(CONFIG, FakeCredential(journal), transport=transport) as ports_for:
        p = ports_for(gate)
        context = await screen_untrusted(p.shield, NoPii(), fixtures.TENANT, task, [item])
    assert isinstance(context, ScreenedContext)
    pieces = shield_pieces(item)
    calls = len(gate.attempts)
    assert calls > 1
    expected = calls * text_records(task) + sum(text_records(piece) for piece in pieces)
    assert sum(a.text_records or 0 for a in gate.attempts) == expected
    assert sum(len(piece) for piece in pieces) > len(item)  # the overlap is billed too
