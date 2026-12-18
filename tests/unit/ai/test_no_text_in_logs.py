"""AC3: no raw text in AI log records, refusals or exceptions, on every path."""

import asyncio
import logging
from typing import Any

import httpx
import pytest

from spa.adapters.ai_fake import PLANTED_INJECTION, FakePii, FakeShield
from spa.adapters.metered import AzureChat, AzureEmbedder, AzurePii, AzureShield
from spa.app.ai import Refusal, screen_untrusted
from spa.app.ai_cache import CachedPii, CachedShield
from tests.unit.ai import fixtures
from tests.unit.ai.support import harness

CANARY = "CANARY-7f3a-synthetic"
COG = "https://synthetic.cognitiveservices.azure.com"
AOAI = "https://synthetic.openai.azure.com"
SCOPE = "https://cognitiveservices.azure.com/.default"
BAD_ID = f"{CANARY} <id>"


def body_with_canary(status: int) -> Any:
    raw = f'{{"error": {{"code": "{CANARY}", "message": "{CANARY}"}}, "x": "{CANARY}"}}'
    return lambda r: httpx.Response(
        status, content=raw.encode(), headers={"apim-request-id": BAD_ID}
    )


def raising(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"cannot reach {CANARY}")


HANDLERS = [
    body_with_canary(200),
    body_with_canary(400),
    body_with_canary(429),
    body_with_canary(500),
    lambda r: httpx.Response(200, content=f"<html>{CANARY}".encode()),
    lambda r: httpx.Response(
        200,
        content=fixtures.body(fixtures.chat_body(content=CANARY, refusal=CANARY)),
        headers={"x-request-id": BAD_ID},
    ),
    lambda r: httpx.Response(
        200,
        content=fixtures.body(
            fixtures.pii_body([("1", [fixtures.entity(CANARY, 0, 3, text=CANARY)])])
        ),
    ),
    raising,
]


def leaked(caplog: pytest.LogCaptureFixture) -> list[str]:
    found = []
    for record in caplog.records:
        text = record.getMessage() + repr(record.args) + repr(record.exc_info)
        if CANARY in text:
            found.append(record.name)
    return found


@pytest.mark.parametrize("handler", HANDLERS)
async def test_adapters_never_log_or_return_text(
    caplog: pytest.LogCaptureFixture, handler: Any
) -> None:
    caplog.set_level(logging.DEBUG)
    context = await fixtures.screened_context(f"Ask about {CANARY}")
    results: list[object] = []
    for build in (
        lambda h: AzureShield(h.transport, COG, SCOPE).screen(CANARY, [CANARY]),
        lambda h: AzurePii(h.transport, COG, SCOPE).detect(fixtures.TENANT, [CANARY]),
        lambda h: AzureEmbedder(h.transport, AOAI, SCOPE, "e").embed([CANARY]),
        lambda h: AzureChat(h.transport, AOAI, SCOPE, "c").complete(
            fixtures.chat_request(context, limit=50)
        ),
    ):
        h = harness(handler)
        results.append(await build(h))
    assert leaked(caplog) == []
    assert sum(r.name == "spa.ai" for r in caplog.records) >= 4
    for result in results:
        if isinstance(result, Refusal):
            assert CANARY not in repr(result)


async def test_gate_and_caches_never_log_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    shield, pii = CachedShield(FakeShield()), CachedPii(FakePii())
    for _ in range(2):  # the second pass is all cache hits
        context = await screen_untrusted(shield, pii, fixtures.TENANT, CANARY, [CANARY])
        assert CANARY not in repr(context)
    refusal = await screen_untrusted(
        shield, pii, fixtures.TENANT, CANARY, [f"{CANARY}{PLANTED_INJECTION}"]
    )
    assert isinstance(refusal, Refusal) and CANARY not in repr(refusal)
    assert leaked(caplog) == []
    assert any("cache_hit=True" in r.getMessage() for r in caplog.records)


async def test_cancellation_carries_no_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    h = harness(hang)
    task = asyncio.create_task(AzureShield(h.transport, COG, SCOPE).screen(CANARY, [CANARY]))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError) as caught:
        await task
    chain: BaseException | None = caught.value
    while chain is not None:
        assert CANARY not in str(chain)
        chain = chain.__cause__ or chain.__context__
    assert leaked(caplog) == []


def test_precondition_errors_carry_no_text() -> None:
    h = harness(lambda r: httpx.Response(200))
    with pytest.raises(ValueError) as caught:
        AzureShield(h.transport, COG, SCOPE)._payload(CANARY, [CANARY] * 6)
    assert CANARY not in str(caught.value)
