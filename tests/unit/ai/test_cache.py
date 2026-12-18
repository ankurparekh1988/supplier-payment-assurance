"""Contract 13 caches: whole verdicts, tenant-scoped spans, no failures, no entity text."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

from spa.app.ai import PiiCategory, PiiSpan, Refusal, RefusalReason, ShieldResult, Stage, Verdict
from spa.app.ai_cache import CACHE_ENTRIES, CachedPii, CachedShield
from spa.testing.ai_fake import PLANTED_INJECTION, FakeShield

A, B = UUID(int=1), UUID(int=2)


@dataclass
class CountingShield:
    results: list[ShieldResult | Refusal]
    calls: int = 0

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult | Refusal:
        self.calls += 1
        return self.results.pop(0)


@dataclass
class CountingPii:
    answer: list[list[PiiSpan]] | Refusal | None = None
    calls: list[list[str]] = field(default_factory=list)

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]] | Refusal:
        self.calls.append(list(texts))
        if self.answer is not None:
            return self.answer
        return [[PiiSpan(PiiCategory.EMAIL, 0, len(t), 0.9)] for t in texts]


async def test_shield_cache_returns_the_whole_verdict_for_the_same_context() -> None:
    verdict = ShieldResult(Verdict.CLEAN, (Verdict.CLEAN, Verdict.CLEAN))
    inner = CountingShield([verdict])
    cache = CachedShield(inner)
    assert await cache.screen("task", ["a", "b"]) == verdict
    assert await cache.screen("task", ["a", "b"]) == verdict
    assert inner.calls == 1


async def test_shield_cache_keys_on_the_full_context() -> None:
    clean = ShieldResult(Verdict.CLEAN, (Verdict.CLEAN,))
    inner = CountingShield([clean, clean, clean])
    cache = CachedShield(inner)
    await cache.screen("task", ["a"])
    await cache.screen("other task", ["a"])
    await cache.screen("task", ["b"])
    assert inner.calls == 3


async def test_shield_cache_never_keeps_a_failure_or_unchecked() -> None:
    unchecked = ShieldResult(Verdict.UNCHECKED, ())
    failure = Refusal(RefusalReason.TIMEOUT, Stage.AFTER_SENT)
    clean = ShieldResult(Verdict.CLEAN, ())
    inner = CountingShield([unchecked, failure, clean])
    cache = CachedShield(inner)
    assert await cache.screen("t", []) == unchecked
    assert await cache.screen("t", []) == failure
    assert await cache.screen("t", []) == clean
    assert inner.calls == 3


async def test_shield_cache_is_bounded_least_recently_used() -> None:
    clean = ShieldResult(Verdict.CLEAN, ())
    inner = CountingShield([clean] * (CACHE_ENTRIES + 2))
    cache = CachedShield(inner)
    for i in range(CACHE_ENTRIES):
        await cache.screen(str(i), [])
    await cache.screen("0", [])  # refresh the oldest
    await cache.screen("new", [])  # evicts "1"
    calls = inner.calls
    await cache.screen("0", [])
    assert inner.calls == calls
    await cache.screen("1", [])
    assert inner.calls == calls + 1


async def test_pii_cache_is_tenant_scoped_and_sends_only_misses() -> None:
    inner = CountingPii()
    cache = CachedPii(inner)
    first = await cache.detect(A, ["x@example.com", "y@example.com"])
    assert await cache.detect(A, ["y@example.com", "z@example.com"]) == [
        first[1] if isinstance(first, list) else [],
        [PiiSpan(PiiCategory.EMAIL, 0, 13, 0.9)],
    ]
    await cache.detect(B, ["x@example.com"])
    assert inner.calls == [["x@example.com", "y@example.com"], ["z@example.com"], ["x@example.com"]]
    assert len(cache) == 4


async def test_pii_cache_keeps_spans_only_and_clears() -> None:
    cache = CachedPii(CountingPii())
    await cache.detect(A, ["secret@example.com"])
    stored = repr(cache.entries())
    assert "secret" not in stored and "example" not in stored
    cache.clear()
    assert len(cache) == 0


async def test_pii_cache_never_keeps_a_failure() -> None:
    inner = CountingPii(Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT))
    cache = CachedPii(inner)
    assert isinstance(await cache.detect(A, ["t"]), Refusal)
    assert len(cache) == 0


async def test_all_hits_make_no_call() -> None:
    inner = CountingPii()
    cache = CachedPii(inner)
    await cache.detect(A, ["t"])
    await cache.detect(A, ["t"])
    assert len(inner.calls) == 1


async def test_shield_cache_keys_and_screens_the_same_snapshot() -> None:
    docs = [PLANTED_INJECTION]
    release = asyncio.Event()

    class SlowShield:
        async def screen(
            self, user_prompt: str, documents: Sequence[str]
        ) -> ShieldResult | Refusal:
            await release.wait()
            return await FakeShield().screen(user_prompt, documents)

    cache = CachedShield(SlowShield())
    task = asyncio.create_task(cache.screen("q", docs))
    await asyncio.sleep(0)
    docs[0] = "harmless"  # changed while the call is suspended
    release.set()
    assert await task == ShieldResult(Verdict.CLEAN, (Verdict.ATTACK,))
    # The verdict kept for the attack text must still be the attack.
    assert await cache.screen("q", [PLANTED_INJECTION]) == ShieldResult(
        Verdict.CLEAN, (Verdict.ATTACK,)
    )
