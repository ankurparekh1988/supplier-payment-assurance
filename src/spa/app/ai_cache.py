"""Contract 13 verdict caches, in process and bounded (owner decision 2026-12-17).

Prompt Shields results are keyed on the full security context and kept whole. PII
results are keyed per tenant and text, and keep positions only. Neither keeps a failure
or an ``UNCHECKED`` verdict. A hit makes no provider attempt and no reservation.
"""

import hashlib
import json
from collections import OrderedDict
from collections.abc import Hashable, Sequence
from uuid import UUID

from spa.app.ai import (
    PII_API_VERSION,
    SHIELD_API_VERSION,
    AiOperation,
    CallRecord,
    PiiDetector,
    PiiSpan,
    PromptShield,
    Refusal,
    RefusalReason,
    ShieldResult,
    Verdict,
    log_call,
)

CACHE_ENTRIES = 2_000
SHIELD_POLICY = "shield-policy-1"
"""Bumped whenever what counts as clean changes, so older verdicts stop matching."""
PII_POLICY = "pii-policy-2"
"""Bumped whenever the entity categories or labels change."""


class _Lru[K: Hashable, V]:
    def __init__(self, entries: int) -> None:
        self._items: OrderedDict[K, V] = OrderedDict()
        self._entries = entries

    def get(self, key: K) -> V | None:
        value = self._items.get(key)
        if value is not None:
            self._items.move_to_end(key)
        return value

    def put(self, key: K, value: V) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self._entries:
            self._items.popitem(last=False)

    def clear(self) -> None:
        self._items.clear()

    def __len__(self) -> int:
        return len(self._items)

    def items(self) -> list[tuple[K, V]]:
        return list(self._items.items())


def _digest(value: object) -> str:
    # ASCII JSON is canonical and encodes any str, lone surrogates included.
    canonical = json.dumps(value, ensure_ascii=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


def _hit(operation: AiOperation, documents: int) -> CallRecord:
    return CallRecord(operation, "ok", sent=False, cache_hit=True, documents=documents)


class CachedShield:
    """A :class:`PromptShield` that reuses whole verdicts for the same security context."""

    def __init__(self, inner: PromptShield, entries: int = CACHE_ENTRIES) -> None:
        """Wrap a shield.

        Args:
            inner (PromptShield): The shield called on a miss.
            entries (int): The bound; least recently used out.
        """
        self._inner = inner
        self._cache: _Lru[str, ShieldResult] = _Lru(entries)

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult | Refusal:
        """Return the cached verdict for this exact context, or screen and keep it.

        Args:
            user_prompt (str): The question.
            documents (Sequence[str]): The pieces.

        Returns:
            ShieldResult | Refusal: The whole verdict, or the inner refusal.
        """
        # The key and the delegated call use one snapshot, so a verdict can't be filed
        # under text that changed while the call was in flight.
        documents = tuple(documents)
        key = _digest(
            [SHIELD_POLICY, SHIELD_API_VERSION, user_prompt, [_digest(d) for d in documents]]
        )
        if (hit := self._cache.get(key)) is not None:
            log_call(_hit(AiOperation.SHIELD, len(documents)))
            return hit
        result = await self._inner.screen(user_prompt, documents)
        if (
            isinstance(result, ShieldResult)
            and len(result.documents) == len(documents)
            and Verdict.UNCHECKED not in (result.prompt, *result.documents)
        ):
            self._cache.put(key, result)
        return result


class CachedPii:
    """A :class:`PiiDetector` that reuses spans per tenant and text; sends only misses."""

    def __init__(self, inner: PiiDetector, entries: int = CACHE_ENTRIES) -> None:
        """Wrap a detector.

        Args:
            inner (PiiDetector): The detector called with the misses.
            entries (int): The bound; least recently used out.
        """
        self._inner = inner
        self._cache: _Lru[tuple[UUID, str, str, str], tuple[PiiSpan, ...]] = _Lru(entries)

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]] | Refusal:
        """Return spans for each text, calling the detector once for the distinct misses.

        Args:
            tenant_id (UUID): The tenant; part of every key.
            texts (Sequence[str]): The pieces.

        Returns:
            list[list[PiiSpan]] | Refusal: Spans per text, or the inner refusal.
        """
        texts = tuple(texts)  # one snapshot for keys, the call and the results
        keys = [(tenant_id, _digest(t), PII_POLICY, PII_API_VERSION) for t in texts]
        found = {key: hit for key in keys if (hit := self._cache.get(key)) is not None}
        misses = list(dict.fromkeys(t for t, k in zip(texts, keys, strict=True) if k not in found))
        if found:
            log_call(_hit(AiOperation.PII, len(found)))
        if misses:
            result = await self._inner.detect(tenant_id, misses)
            if isinstance(result, Refusal):
                return result
            if len(result) != len(misses):
                return Refusal(RefusalReason.MALFORMED)
            for text, spans in zip(misses, result, strict=True):
                key = (tenant_id, _digest(text), PII_POLICY, PII_API_VERSION)
                found[key] = tuple(spans)
                self._cache.put(key, found[key])
        return [list(found[key]) for key in keys]

    def clear(self) -> None:
        """Forget every entry; SPA-31 calls this on source deletion (architecture §18)."""
        self._cache.clear()

    def entries(self) -> list[tuple[tuple[UUID, str, str, str], tuple[PiiSpan, ...]]]:
        """Return the stored keys and spans, for inspection.

        Returns:
            list[tuple[tuple[UUID, str, str, str], tuple[PiiSpan, ...]]]: Keys and spans.
        """
        return self._cache.items()

    def __len__(self) -> int:
        """Count stored entries.

        Returns:
            int: Entries.
        """
        return len(self._cache)
