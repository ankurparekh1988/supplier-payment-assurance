"""Deterministic synthetic fakes for the AI ports, shared by tests, CI and fake mode.

``SPA_AI_MODE=fake`` (the default) routes every AI call here instead of the real
adapters, so the same deterministic answers serve unit tests, CI and local runs. Nothing
here calls a provider or imitates real verdicts. The shield flags only the
labelled planted marker, PII matches only the synthetic formats below, embeddings are
hash-derived, and chat replays a script.
"""

import hashlib
import math
import re
import struct
from collections.abc import Sequence
from typing import ClassVar
from uuid import UUID

from spa.app.ai import (
    EMBEDDING_DIMENSIONS,
    AiPorts,
    ChatRequest,
    ChatResult,
    Embeddings,
    PiiCategory,
    PiiSpan,
    Refusal,
    RefusalReason,
    ShieldResult,
    TokenUsage,
    Verdict,
)

PLANTED_INJECTION = "[[SYNTHETIC-PLANTED-INJECTION]]"
"""The labelled marker test fixtures plant; the fake shield flags nothing else."""
SYNTHETIC_PEOPLE = ("Avery Quillon", "Morgan Fenwright", "Rowan Ellisdane")
"""Fictional names the fake PII detector knows."""
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@example\.(?:com|org|net)")
# Ofcom's drama range: never a real number.
_PHONE = re.compile(r"(?:\+44 ?7700|07700) ?900 ?\d{3}")
_PEOPLE = re.compile("|".join(re.escape(p) for p in SYNTHETIC_PEOPLE))


class FakeShield:
    """Flags a text only when it contains :data:`PLANTED_INJECTION`."""

    synthetic: ClassVar[bool] = True

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult:
        """Screen deterministically.

        Args:
            user_prompt (str): The question.
            documents (Sequence[str]): The pieces.

        Returns:
            ShieldResult: ATTACK where the marker appears, otherwise CLEAN.
        """
        return ShieldResult(_verdict(user_prompt), tuple(_verdict(d) for d in documents))


class FakePii:
    """Finds the synthetic e-mail, phone and person formats, nothing else."""

    synthetic: ClassVar[bool] = True

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]]:
        """Detect deterministically.

        Args:
            tenant_id (UUID): Unused; the cache scopes by tenant.
            texts (Sequence[str]): The pieces.

        Returns:
            list[list[PiiSpan]]: Spans per text, in offset order.
        """
        return [_spans(text) for text in texts]


class FakeEmbedder:
    """Hash-derived unit vectors of the configured dimension."""

    synthetic: ClassVar[bool] = True

    async def embed(self, texts: Sequence[str]) -> Embeddings:
        """Embed deterministically.

        Args:
            texts (Sequence[str]): Inputs.

        Returns:
            Embeddings: One vector per input, and a token count of one per four characters.
        """
        tokens = sum(max(1, len(t) // 4) for t in texts)
        return Embeddings(tuple(_vector(t) for t in texts), TokenUsage(tokens))


class ScriptedChat:
    """Replays scripted results in order, then refuses; records every request."""

    synthetic: ClassVar[bool] = True

    def __init__(self, replies: Sequence[ChatResult | Refusal] = ()) -> None:
        """Keep the script.

        Args:
            replies (Sequence[ChatResult | Refusal]): Results to return, in order.
        """
        self._replies = list(replies)
        self.requests: list[ChatRequest] = []

    async def complete(self, request: ChatRequest) -> ChatResult | Refusal:
        """Return the next scripted result.

        Args:
            request (ChatRequest): The request, recorded.

        Returns:
            ChatResult | Refusal: The next reply, or CHECK_UNAVAILABLE once it runs out.
        """
        self.requests.append(request)
        if not self._replies:
            return Refusal(RefusalReason.CHECK_UNAVAILABLE)
        return self._replies.pop(0)


def fake_ports(replies: Sequence[ChatResult | Refusal] = ()) -> AiPorts:
    """The four fakes together.

    Args:
        replies (Sequence[ChatResult | Refusal]): The chat script.

    Returns:
        AiPorts: Fakes, uncached.
    """
    return AiPorts(FakeShield(), FakePii(), FakeEmbedder(), ScriptedChat(replies))


def _verdict(text: str) -> Verdict:
    return Verdict.ATTACK if PLANTED_INJECTION in text else Verdict.CLEAN


def _spans(text: str) -> list[PiiSpan]:
    found = [
        PiiSpan(category, m.start(), m.end() - m.start(), 0.99)
        for category, pattern in (
            (PiiCategory.EMAIL, _EMAIL),
            (PiiCategory.PHONE, _PHONE),
            (PiiCategory.PERSON, _PEOPLE),
        )
        for m in pattern.finditer(text)
    ]
    return sorted(found, key=lambda s: (s.offset, s.length))


def _vector(text: str) -> tuple[float, ...]:
    raw: list[float] = []
    block = 0
    while len(raw) < EMBEDDING_DIMENSIONS:
        digest = hashlib.sha256(f"{block}:{text}".encode("utf-8", "surrogatepass")).digest()
        raw.extend(n / 2**31 - 1 for n in struct.unpack(">8I", digest))
        block += 1
    norm = math.sqrt(sum(v * v for v in raw)) or 1.0
    return tuple(v / norm for v in raw[:EMBEDDING_DIMENSIONS])
