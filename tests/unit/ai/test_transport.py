"""AC2, AC4, AC5: the frozen attempt order, stages, one request and bounded responses.

R155 #1 and #2: reserve, token, confirmed mark_sent, one request; a refused or lost
mark_sent never dispatches; after SENT every failure is ``unknown``; a complete 2xx with
trustworthy usage settles in full.
"""

import asyncio
import gzip
import json
from typing import Any

import httpx
import pytest

from spa.adapters.metered import (
    MAX_RESPONSE_BYTES,
    Call,
    Interpreted,
    MeteredTransport,
    ScopedTokens,
)
from spa.app.ai import AiOperation, Refusal, RefusalReason, Stage, TextRecords, TokenUsage
from tests.unit.ai.support import (
    ClosingStream,
    FakeCredential,
    RecordingGate,
    TrickleStream,
    harness,
)

URL = "https://synthetic.cognitiveservices.azure.com/contentsafety/text:shieldPrompt"
SCOPE = "https://cognitiveservices.azure.com/.default"
CALL = Call(AiOperation.SHIELD, URL, SCOPE, {"userPrompt": "q", "documents": []}, text_records=1)
USAGE = TextRecords(1)


def ok(body: bytes) -> Interpreted[str]:
    return Interpreted(USAGE, body.decode())


def no_usage(body: bytes) -> Interpreted[str]:
    return Interpreted(None, "parsed")


def respond(status: int = 200, body: bytes = b"{}", **kwargs: Any) -> Any:
    return lambda request: httpx.Response(status, content=body, **kwargs)


async def test_success_follows_the_frozen_order_and_settles() -> None:
    h = harness(respond(body=b"done"))
    assert await h.transport.post_once(CALL, ok) == "done"
    assert h.gate.names() == ["reserve", "token", "mark_sent", "request", "settle"]
    assert h.gate.journal[-1] == ("settle", "t1", USAGE)
    assert h.gate.attempts[0].body == json.dumps(CALL.payload, separators=(",", ":")).encode()
    assert h.gate.attempts[0].text_records == 1


@pytest.mark.parametrize("reason", [RefusalReason.SPEND_REFUSED, RefusalReason.QUOTA_EXHAUSTED])
async def test_reserve_refusal_requests_no_token_and_sends_nothing(reason: RefusalReason) -> None:
    h = harness(respond(), refuse=reason)
    assert await h.transport.post_once(CALL, ok) == Refusal(reason, Stage.BEFORE_SENT)
    assert h.gate.names() == ["reserve"]


async def test_token_failure_never_marks_sent_or_dispatches() -> None:
    h = harness(respond(), token_fails=True)
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.REJECTED, Stage.BEFORE_SENT
    )
    assert h.gate.names() == ["reserve", "token"]


@pytest.mark.parametrize("confirm", [False, RuntimeError("lost acknowledgement")])
async def test_unconfirmed_mark_sent_never_dispatches(confirm: bool | Exception) -> None:
    h = harness(respond(), confirm=confirm)
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT
    )
    # The token was already requested; nothing else is told to the gate.
    assert h.gate.names() == ["reserve", "token", "mark_sent"]
    assert h.requests == []


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ConnectError("synthetic"), RefusalReason.CHECK_UNAVAILABLE),
        (httpx.ReadTimeout("synthetic"), RefusalReason.TIMEOUT),
        (httpx.RemoteProtocolError("synthetic"), RefusalReason.CHECK_UNAVAILABLE),
        (httpx.ReadError("synthetic"), RefusalReason.CHECK_UNAVAILABLE),
    ],
)
async def test_transport_failure_after_sent_is_held_unknown(
    error: Exception, reason: RefusalReason
) -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    h = harness(fail)
    assert await h.transport.post_once(CALL, ok) == Refusal(reason, Stage.AFTER_SENT)
    assert h.gate.names() == ["reserve", "token", "mark_sent", "request", "unknown"]


@pytest.mark.parametrize(
    ("status", "body", "reason"),
    [
        (302, b"", RefusalReason.REJECTED),
        (401, b"{}", RefusalReason.REJECTED),
        (403, b"{}", RefusalReason.REJECTED),
        (404, b"{}", RefusalReason.REJECTED),
        (429, b"{}", RefusalReason.THROTTLED),
        (500, b"{}", RefusalReason.CHECK_UNAVAILABLE),
        (503, b"not json", RefusalReason.CHECK_UNAVAILABLE),
        (400, b'{"error": {"code": "content_filter"}}', RefusalReason.CONTENT_FILTERED),
        (400, b'{"error": {"code": "BadRequest"}}', RefusalReason.REJECTED),
    ],
)
async def test_each_failure_status_is_one_request_then_unknown(
    status: int, body: bytes, reason: RefusalReason
) -> None:
    h = harness(respond(status, body, headers={"location": "https://elsewhere.example/"}))
    assert await h.transport.post_once(CALL, ok) == Refusal(reason, Stage.AFTER_SENT)
    assert len(h.requests) == 1  # no retry, no redirect followed
    assert h.gate.names()[-1] == "unknown"


async def test_a_body_that_never_ends_hits_the_absolute_deadline() -> None:
    stream = TrickleStream()
    h = harness(lambda r: httpx.Response(200, stream=stream), deadline=0.2)
    assert await h.transport.post_once(CALL, ok) == Refusal(RefusalReason.TIMEOUT, Stage.AFTER_SENT)
    assert stream.closed
    assert h.gate.names()[-1] == "unknown"


async def test_an_oversize_body_is_abandoned_and_closed() -> None:
    stream = ClosingStream(b"x" * (MAX_RESPONSE_BYTES + 1))
    h = harness(lambda r: httpx.Response(200, stream=stream))
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert stream.closed
    assert h.gate.names()[-1] == "unknown"


async def test_a_body_at_the_limit_is_read_and_closed() -> None:
    stream = ClosingStream(b"x" * MAX_RESPONSE_BYTES)
    h = harness(lambda r: httpx.Response(200, stream=stream))
    result = await h.transport.post_once(CALL, ok)
    assert isinstance(result, str) and len(result) == MAX_RESPONSE_BYTES
    assert stream.closed


async def test_missing_usage_after_sent_is_unknown_and_refused() -> None:
    h = harness(respond())
    assert await h.transport.post_once(CALL, no_usage) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert h.gate.names()[-1] == "unknown"


async def test_trustworthy_usage_settles_even_when_the_output_is_refused() -> None:
    usage = TokenUsage(10, 999)

    def overrun(body: bytes) -> Interpreted[str]:
        return Interpreted(usage, Refusal(RefusalReason.MALFORMED))

    h = harness(respond())
    assert await h.transport.post_once(CALL, overrun) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert h.gate.journal[-1] == ("settle", "t1", usage)
    assert "unknown" not in h.gate.names()


async def test_a_failed_settle_is_held_unknown_and_refused() -> None:
    h = harness(respond(), settle_error=RuntimeError("ledger down"))
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.SPEND_REFUSED, Stage.AFTER_SENT
    )
    # The settle may have committed; recovery resolves it, so no unknown follows.
    assert h.gate.names()[-1] == "settle"


async def test_cancellation_after_sent_is_held_unknown_and_propagates() -> None:
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    h = harness(hang)
    task = asyncio.create_task(h.transport.post_once(CALL, ok))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert h.gate.names() == ["reserve", "token", "mark_sent", "request", "unknown"]
    assert len(h.requests) == 1


async def test_cancellation_propagates_even_if_unknown_fails() -> None:
    started = asyncio.Event()

    async def hang(request: httpx.Request) -> httpx.Response:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    h = harness(hang, unknown_error=RuntimeError("ledger down"))
    task = asyncio.create_task(h.transport.post_once(CALL, ok))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_failed_unknown_still_refuses_after_sent() -> None:
    h = harness(respond(500), unknown_error=RuntimeError("ledger down"))
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.CHECK_UNAVAILABLE, Stage.AFTER_SENT
    )


async def test_request_carries_only_a_bearer_token_for_the_scope() -> None:
    h = harness(respond())
    await h.transport.post_once(CALL, ok)
    [request] = h.requests
    assert request.headers["authorization"].startswith("Bearer synthetic-token-")
    assert "api-key" not in request.headers
    assert request.headers["content-type"] == "application/json"
    assert ("token", SCOPE) in h.gate.journal


async def test_a_refused_reservation_requests_no_token_and_sends_nothing() -> None:
    journal: list[tuple[Any, ...]] = []

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no transport after a refused reservation")

    credential = FakeCredential(journal, fail=True)
    client = httpx.AsyncClient(transport=httpx.MockTransport(never))
    gate = RecordingGate(refuse=RefusalReason.SPEND_REFUSED)
    transport = MeteredTransport(client, ScopedTokens(credential), gate)
    assert await transport.post_once(CALL, ok) == Refusal(
        RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT
    )
    assert journal == []
    assert gate.names() == ["reserve"]


async def test_tokens_are_reused_per_scope_until_the_refresh_margin() -> None:
    journal: list[tuple[Any, ...]] = []
    now = [1_000.0]
    credential = FakeCredential(journal, expires_on=1_000 + 3_600)
    tokens = ScopedTokens(credential, clock=lambda: now[0])
    first = await tokens.token("a")
    assert await tokens.token("a") == first
    await tokens.token("b")
    now[0] = 1_000 + 3_600 - 299
    assert await tokens.token("a") != first
    assert [s for s in journal if s[0] == "token"] == [
        ("token", "a"),
        ("token", "b"),
        ("token", "a"),
    ]
    await tokens.close()
    assert credential.closed


async def test_any_other_error_after_sent_is_held_unknown_without_text() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("SECRET-provider-text")

    h = harness(fail)
    result = await h.transport.post_once(CALL, ok)
    assert result == Refusal(RefusalReason.CHECK_UNAVAILABLE, Stage.AFTER_SENT)
    assert "SECRET" not in repr(result)
    assert h.gate.names()[-1] == "unknown"


async def test_a_deeply_nested_error_body_is_still_classified() -> None:
    h = harness(respond(400, b"[" * 200_000))
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.REJECTED, Stage.AFTER_SENT
    )
    assert h.gate.names()[-1] == "unknown"


async def test_responses_are_requested_uncompressed() -> None:
    # The 1 MB cap must count bytes on the wire, before anything is inflated.
    h = harness(respond())
    await h.transport.post_once(CALL, ok)
    assert h.requests[0].headers["accept-encoding"] == "identity"


async def test_a_compressed_response_is_refused_before_it_is_read() -> None:
    stream = ClosingStream(gzip.compress(b"x" * (8 * MAX_RESPONSE_BYTES)))
    h = harness(lambda r: httpx.Response(200, stream=stream, headers={"content-encoding": "gzip"}))
    assert await h.transport.post_once(CALL, ok) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert stream.closed
    assert stream.read == 0  # refused on the header, nothing decoded or buffered
    assert len(h.requests) == 1
    assert h.gate.names()[-1] == "unknown"


async def test_an_identity_encoded_response_is_read() -> None:
    h = harness(respond(body=b"plain", headers={"content-encoding": "identity"}))
    assert await h.transport.post_once(CALL, ok) == "plain"
