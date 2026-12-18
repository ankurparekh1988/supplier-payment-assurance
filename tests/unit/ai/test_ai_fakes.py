"""AC7: the fakes are deterministic and labelled synthetic."""

from uuid import UUID

from spa.adapters.ai_fake import (
    PLANTED_INJECTION,
    SYNTHETIC_PEOPLE,
    FakeEmbedder,
    FakePii,
    FakeShield,
    ScriptedChat,
    fake_ports,
)
from spa.app.ai import (
    EMBEDDING_DIMENSIONS,
    ChatResult,
    Embeddings,
    PiiCategory,
    Refusal,
    RefusalReason,
    ShieldResult,
    TokenUsage,
    Verdict,
)
from tests.unit.ai import fixtures

TENANT = UUID(int=1)


async def test_fake_shield_flags_only_the_planted_marker() -> None:
    shield = FakeShield()
    result = await shield.screen("question", ["clean", f"x {PLANTED_INJECTION} y"])
    assert result == ShieldResult(Verdict.CLEAN, (Verdict.CLEAN, Verdict.ATTACK))
    assert await shield.screen(PLANTED_INJECTION, []) == ShieldResult(Verdict.ATTACK, ())


async def test_fake_pii_finds_the_synthetic_formats() -> None:
    person = SYNTHETIC_PEOPLE[0]
    text = f"{person} <avery.q@example.com> +44 7700 900123"
    [spans] = await FakePii().detect(TENANT, [text])
    found = {(s.category, text[s.offset : s.offset + s.length]) for s in spans}
    assert found == {
        (PiiCategory.PERSON, person),
        (PiiCategory.EMAIL, "avery.q@example.com"),
        (PiiCategory.PHONE, "+44 7700 900123"),
    }


async def test_fakes_are_deterministic() -> None:
    texts = ["alpha", "beta", ""]
    first, second = await FakeEmbedder().embed(texts), await FakeEmbedder().embed(texts)
    assert isinstance(first, Embeddings)
    assert first == second
    assert all(len(v) == EMBEDDING_DIMENSIONS for v in first.vectors)
    assert first.vectors[0] != first.vectors[1]
    shield_runs = [await FakeShield().screen("q", ["a", PLANTED_INJECTION]) for _ in range(3)]
    assert len(set(shield_runs)) == 1


async def test_scripted_chat_replays_in_order_then_refuses() -> None:
    reply = ChatResult("synthetic answer", (), TokenUsage(3, 2))
    chat = ScriptedChat([reply])
    assert chat.requests == []
    context = await fixtures.screened_context()
    assert await chat.complete(fixtures.chat_request(context)) == reply
    assert await chat.complete(fixtures.chat_request(context)) == Refusal(
        RefusalReason.CHECK_UNAVAILABLE, None
    )
    assert len(chat.requests) == 2


def test_fakes_and_fixtures_are_labelled_synthetic() -> None:
    ports = fake_ports()
    assert all(
        getattr(p, "synthetic", False)
        for p in (ports.shield, ports.pii, ports.embedder, ports.chat)
    )
    doc = fixtures.__doc__ or ""
    assert "Synthetic" in doc and "not a provider recording" in doc
