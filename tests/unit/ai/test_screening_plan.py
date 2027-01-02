"""Screening admission (design §11): the plan is counted before anything is sent.

Each test compares the plan with what counting ports actually saw: Shield calls, Content
Safety records (the task again in every call, the pieces once) and Language records.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID

import pytest

from spa.app.ai import (
    PiiSpan,
    Refusal,
    RefusalReason,
    ScreenedContext,
    ScreeningAdmission,
    ShieldResult,
    screen_untrusted,
    screening_plan,
)
from spa.app.ai_cache import CachedPii, CachedShield
from spa.app.ai_text import text_records, utf16_length
from spa.testing.ai_fake import FakePii, FakeShield

TENANT = UUID(int=1)
ASTRAL = "\U0001f600"  # two UTF-16 units, one code point


@dataclass
class Seen:
    """What the counting ports were sent."""

    calls: int = 0
    safety: int = 0
    language: int = 0
    batches: list[list[str]] = field(default_factory=list)
    pii: list[list[str]] = field(default_factory=list)

    @property
    def counts(self) -> tuple[int, int, int]:
        return self.calls, self.safety, self.language


class CountingShield(FakeShield):
    def __init__(self, seen: Seen) -> None:
        self.seen = seen

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult:
        self.seen.calls += 1
        self.seen.safety += text_records(user_prompt) + sum(text_records(d) for d in documents)
        self.seen.batches.append(list(documents))
        return await super().screen(user_prompt, documents)


class CountingPii(FakePii):
    def __init__(self, seen: Seen) -> None:
        self.seen = seen

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]]:
        self.seen.language += sum(text_records(t) for t in texts)
        self.seen.pii.append(list(texts))
        return await super().detect(tenant_id, texts)


async def _sent(task: str, items: Sequence[str]) -> Seen:
    seen = Seen()
    screened = await screen_untrusted(CountingShield(seen), CountingPii(seen), TENANT, task, items)
    assert isinstance(screened, ScreenedContext), screened
    return seen


def _fields(n: int) -> list[str]:
    return [f"field {i}" for i in range(n)]


def _counts(task: str, items: Sequence[str]) -> tuple[int, int, int]:
    plan = screening_plan(task, items)
    return plan.shield_calls, plan.safety_records, plan.language_records


@pytest.mark.parametrize(
    ("task", "items", "expected"),
    [
        ("test", _fields(14), (3, 17, 15)),
        ("test", _fields(15), (3, 18, 16)),
        ("test", _fields(16), (4, 20, 17)),
        ("test", _fields(21), (5, 26, 22)),
        ("", _fields(15), (3, 18, 15)),
        ("", ["a" * 500, "b" * 499 + ASTRAL, "c" * 500], (1, 4, 3)),
        ("", [], (0, 0, 0)),
        ("", [""], (0, 0, 0)),
        ("q", [], (1, 1, 1)),
        ("", ["name"], (1, 2, 1)),
        ("q", ["name"], (1, 2, 2)),
    ],
    ids=[
        "14-fields",
        "15-fields",
        "16-fields",
        "21-fields",
        "empty-task",
        "three-names",
        "nothing",
        "empty-item",
        "question-only",
        "document-only",
        "mixed",
    ],
)
async def test_plan_equals_counted_calls_and_records(
    task: str, items: list[str], expected: tuple[int, int, int]
) -> None:
    assert _counts(task, items) == expected
    assert (await _sent(task, items)).counts == expected
    assert screening_plan(task, items).utf16 == sum(utf16_length(t) for t in (task, *items))


@pytest.mark.parametrize(
    ("item", "expected"),
    [
        ("x" * 9_500, (1, 11, 11)),
        ("x" * 9_501, (2, 13, 11)),  # the Shield split adds a call and two records
        ("x" * 4_800, (1, 6, 5)),
        ("x" * 4_801, (1, 6, 6)),  # the PII split adds a record
        (ASTRAL * 4_750, (1, 11, 10)),  # 9,500 UTF-16 units in one piece
        (ASTRAL * 4_751, (2, 13, 10)),  # split by UTF-16 units, never inside a character
    ],
    ids=["9500", "9501", "4800", "4801", "astral-9500", "astral-9502"],
)
async def test_split_boundaries_9500_9501_and_4800_4801(
    item: str, expected: tuple[int, int, int]
) -> None:
    assert _counts("", [item]) == expected
    assert (await _sent("", [item])).counts == expected


def test_cumulative_admission_across_turns_refuses_the_crossing_turn() -> None:
    admission = ScreeningAdmission()
    first = screening_plan("", ["a" * 200, "b" * 200, "c" * 200])  # the first pack
    assert admission.admit(first)
    second = screening_plan("", _fields(10))
    assert admission.admit(second)
    before = admission.totals
    assert before[:3] == (3, 16, 13)
    crossing = screening_plan("", _fields(3))
    assert not admission.fits(crossing) and admission.totals == before  # a check adds nothing
    assert admission.fits(screening_plan("q", [])) is False  # a question alone is a fourth call
    assert admission.fits(screening_plan("", []))  # nothing to screen sends nothing
    assert not admission.admit(crossing)  # a fourth call
    assert admission.totals == before  # a refused turn adds nothing
    fresh = ScreeningAdmission()
    assert not fresh.admit(screening_plan("", ["x" * 10_001]))  # untrusted text over 10,000
    assert fresh.admit(screening_plan("", ["x" * 1_000]))


async def test_cold_admission_ignores_cache_hits() -> None:
    seen = Seen()
    shield, pii = CachedShield(CountingShield(seen)), CachedPii(CountingPii(seen))
    items = _fields(5)
    await screen_untrusted(shield, pii, TENANT, "", items)
    cold = seen.counts
    await screen_untrusted(shield, pii, TENANT, "", items)  # answered by the caches
    assert seen.counts == cold
    plan = screening_plan("", items)
    assert _counts("", items) == cold  # the plan assumes no cache hit
    admission = ScreeningAdmission()
    assert admission.admit(plan) and admission.admit(plan)
    assert admission.totals[:3] == tuple(2 * n for n in cold)  # the warm turn counts in full


async def test_screen_untrusted_sends_exactly_the_plan() -> None:
    # A repeated item, both splits, and a task repeated in every Shield batch.
    items = ["same", "same", "x" * 9_501, "y" * 4_801, *_fields(4)]
    plan = screening_plan("test", items)
    seen = await _sent("test", items)
    assert seen.batches == [list(b) for b in plan.batches]
    assert seen.pii == [list(c) for c in plan.pii_calls]
    assert seen.counts == _counts("test", items)


@pytest.mark.parametrize("items", [[], [""]], ids=["no-items", "empty-item"])
async def test_nothing_to_screen_plans_no_batch_and_sends_nothing(items: list[str]) -> None:
    plan = screening_plan("", items)
    assert (plan.batches, plan.pii_jobs) == ((), ())
    seen = await _sent("", items)
    assert (seen.batches, seen.pii) == ([], [])


async def test_a_refused_check_still_refuses_a_question_alone() -> None:
    class Refusing:
        async def screen(self, user_prompt: str, documents: Sequence[str]) -> Refusal:
            return Refusal(RefusalReason.REJECTED)

    result = await screen_untrusted(Refusing(), FakePii(), TENANT, "q", [])
    assert isinstance(result, Refusal)
