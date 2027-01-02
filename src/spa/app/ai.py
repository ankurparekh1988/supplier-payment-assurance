"""The AI boundary: ports, value types and the untrusted-text gate (FR-13, FR-17).

A model may read untrusted text only through a :class:`ScreenedContext`, which only
:func:`screen_untrusted` builds: Prompt Shields passed every piece and the question,
personal data was redacted, and the text was escaped and wrapped as data. Any doubt is a
:class:`Refusal` (architecture section 13.3); nothing is withheld and sent anyway.

Every real provider call goes through a :class:`SpendGate` in the frozen order reserve,
token, confirmed ``mark_sent``, one request, then ``settle`` or ``unknown``.
"""

import hashlib
import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Final, Literal, Protocol
from uuid import UUID

from spa.app.ai_text import (
    PII_DOCS_PER_CALL,
    PiiCategory,
    Span,
    escape,
    merge_spans,
    pii_pieces,
    redact,
    shield_batches,
    shield_pieces,
    text_records,
    utf16_length,
)
from spa.domain.facts import TypedFacts

__all__ = [
    "EMBEDDING_DIMENSIONS",
    "PII_API_VERSION",
    "SHIELD_API_VERSION",
    "TASK_LIMIT",
    "AiOperation",
    "AiPorts",
    "Attempt",
    "CallRecord",
    "ChatModel",
    "ChatRequest",
    "ChatResult",
    "Embedder",
    "Embeddings",
    "GateRefusedError",
    "Instructions",
    "PiiCategory",
    "PiiDetector",
    "PiiSpan",
    "PromptShield",
    "Refusal",
    "RefusalReason",
    "ScreenedContext",
    "ScreeningAdmission",
    "ScreeningPlan",
    "ShieldResult",
    "SpendGate",
    "Stage",
    "StopGate",
    "TextRecords",
    "Ticket",
    "TokenUsage",
    "ToolCall",
    "Usage",
    "Verdict",
    "log_call",
    "screen_untrusted",
    "screening_plan",
]

logger = logging.getLogger("spa.ai")

EMBEDDING_DIMENSIONS = 1024
"""Requested explicitly: ``text-embedding-3-large`` would otherwise return 3,072."""
TASK_LIMIT = 10_000
"""The longest question Prompt Shields accepts as a user prompt (UTF-16 units)."""
SHIELD_API_VERSION = "2024-09-01"
PII_API_VERSION = "2024-11-01"
"""The reviewed GA Language version; confirmed at the first authorized call."""
_REQUEST_ID = re.compile(r"[A-Za-z0-9-]{1,64}")


class RefusalReason(StrEnum):
    """Closed reasons a request is refused; SPA-24 maps each to ``INCOMPLETE``."""

    ATTACK_DETECTED = "ATTACK_DETECTED"
    CHECK_UNAVAILABLE = "CHECK_UNAVAILABLE"
    TOO_LONG = "TOO_LONG"
    SPEND_REFUSED = "SPEND_REFUSED"
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"
    REJECTED = "REJECTED"
    TIMEOUT = "TIMEOUT"
    THROTTLED = "THROTTLED"
    CONTENT_FILTERED = "CONTENT_FILTERED"
    MALFORMED = "MALFORMED"
    MODEL_MISMATCH = "MODEL_MISMATCH"
    """The response named another model, or none: the month must stop (no settlement)."""


class Stage(StrEnum):
    """Whether the spend gate had confirmed ``mark_sent`` when the attempt failed."""

    BEFORE_SENT = "before_sent"
    AFTER_SENT = "after_sent"


@dataclass(frozen=True)
class Refusal:
    """A closed refusal. It never carries text.

    Attributes:
        reason (RefusalReason): Why.
        stage (Stage | None): The attempt's stage, or None when no attempt was made.
    """

    reason: RefusalReason
    stage: Stage | None = None


class AiOperation(StrEnum):
    """The four metered operations."""

    CHAT = "chat"
    EMBEDDINGS = "embeddings"
    SHIELD = "shield"
    PII = "pii"


@dataclass(frozen=True)
class TokenUsage:
    """Provider-reported tokens (chat and embeddings).

    Attributes:
        prompt_tokens (int): Input tokens.
        completion_tokens (int): Output tokens; 0 for embeddings.
        reasoning_tokens (int | None): Chat only: the part of ``completion_tokens`` spent
            reasoning, when reported. Stored, never priced on its own.
    """

    prompt_tokens: int
    completion_tokens: int = 0
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class TextRecords:
    """Billing text records for a safety call, counted from what was submitted.

    Attributes:
        records (int): One per started 1,000 characters, per document and user prompt.
    """

    records: int


Usage = TokenUsage | TextRecords


@dataclass(frozen=True)
class Attempt:
    """The exact bounded request the gate reserves for.

    Attributes:
        operation (AiOperation): Which service.
        body (bytes): The exact JSON body that will be sent.
        text_records (int | None): Safety calls only: the records it will bill.
    """

    operation: AiOperation
    body: bytes = field(repr=False)
    text_records: int | None = None


@dataclass(frozen=True)
class Ticket:
    """An opaque reservation the gate issued."""

    value: str


class GateRefusedError(Exception):
    """The spend gate refused to reserve; carries a reason code only."""

    def __init__(self, reason: RefusalReason) -> None:
        """Keep the reason.

        Args:
            reason (RefusalReason): ``SPEND_REFUSED`` or ``QUOTA_EXHAUSTED``.
        """
        super().__init__(reason.value)
        self.reason = reason


class SpendGate(Protocol):
    """The seam SPA-39's ledger implements. There is no release: that is its recovery's."""

    async def reserve(self, attempt: Attempt) -> Ticket:
        """Reserve the attempt's maximum, or raise :class:`GateRefusedError`."""
        ...

    async def mark_sent(self, ticket: Ticket) -> bool:
        """Durably record SENT; True only when confirmed. Nothing is sent otherwise."""
        ...

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        """Record the provider-reported usage in full, overrun included.

        ``request_id`` is the reply's provider request id, when it had one.
        """
        ...

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        """Hold the attempt at its maximum: the outcome after SENT isn't known."""
        ...


class StopGate(SpendGate, Protocol):
    """A spend gate that can also stop the month after a model-identity mismatch."""

    async def confirm_stop(self, ticket: Ticket, *, until: datetime) -> bool:
        """Hold the attempt UNKNOWN and disable its month, confirmed by readback.

        Args:
            ticket (Ticket): The mismatched attempt's reservation.
            until (datetime): No retry starts at or after this time.

        Returns:
            bool: True only when the reservation reads UNKNOWN and the month reads disabled.
        """
        ...


class Verdict(StrEnum):
    """One Prompt Shields verdict."""

    CLEAN = "clean"
    ATTACK = "attack"
    UNCHECKED = "unchecked"


@dataclass(frozen=True)
class ShieldResult:
    """One call's verdicts: the user prompt's and one per document, in order.

    Attributes:
        prompt (Verdict): The user prompt's verdict.
        documents (tuple[Verdict, ...]): One per submitted document.
    """

    prompt: Verdict
    documents: tuple[Verdict, ...]


@dataclass(frozen=True)
class PiiSpan:
    """One detected entity, as positions only; entity text is never kept.

    Attributes:
        category (PiiCategory): From the fixed set.
        offset (int): Code-point offset in the submitted text.
        length (int): Code points.
        confidence (float): The provider's score.
    """

    category: PiiCategory
    offset: int
    length: int
    confidence: float


@dataclass(frozen=True)
class Embeddings:
    """One vector per input, in input order.

    Attributes:
        vectors (tuple[tuple[float, ...], ...]): 1,024 finite numbers each.
        usage (TokenUsage): Reported tokens.
    """

    vectors: tuple[tuple[float, ...], ...] = field(repr=False)
    usage: TokenUsage


@dataclass(frozen=True)
class Instructions:
    """Trusted application text: a versioned prompt from the repository.

    Attributes:
        version (str): The prompt's version.
        text (str): The prompt.
    """

    version: str
    text: str = field(repr=False)


@dataclass(frozen=True)
class ToolCall:
    """One tool call the model asked for; SPA-24 authorizes and validates it.

    Attributes:
        id (str): The call id.
        name (str): The tool.
        arguments (str): JSON arguments, unvalidated.
    """

    id: str
    name: str
    arguments: str = field(repr=False)


@dataclass(frozen=True)
class ChatResult:
    """An accepted completion.

    Attributes:
        content (str | None): The answer text, if any.
        tool_calls (tuple[ToolCall, ...]): Requested tool calls, if tools were offered.
        usage (TokenUsage): Reported tokens.
    """

    content: str | None = field(repr=False)
    tool_calls: tuple[ToolCall, ...]
    usage: TokenUsage


_SEAL = object()


class ScreenedContext:
    """Untrusted text that passed the gate, wrapped as data. Only the gate builds one.

    Not a dataclass, so ``dataclasses.replace`` can't copy the seal onto new text, and
    read-only once built.

    Attributes:
        question (str): The wrapped, redacted question.
        items (tuple[str, ...]): Each wrapped, redacted evidence item.
    """

    __slots__ = ("_items", "_question")
    _question: str
    _items: tuple[str, ...]

    def __init__(self, question: str, items: tuple[str, ...], seal: object) -> None:
        """Refuse construction anywhere but the gate.

        Args:
            question (str): The wrapped question.
            items (tuple[str, ...]): The wrapped items.
            seal (object): The gate's private seal.

        Raises:
            TypeError: If not built by :func:`screen_untrusted`.
        """
        if seal is not _SEAL:
            raise TypeError("a ScreenedContext is built only by screen_untrusted")
        object.__setattr__(self, "_question", question)
        object.__setattr__(self, "_items", tuple(items))

    def __setattr__(self, name: str, value: object) -> None:
        """Refuse every change.

        Raises:
            AttributeError: Always.
        """
        raise AttributeError("a ScreenedContext is read-only")

    def __repr__(self) -> str:
        """Never show the text.

        Returns:
            str: Counts only.
        """
        return f"ScreenedContext(<{len(self._items)} items>)"

    @property
    def question(self) -> str:
        """The wrapped, redacted question."""
        return self._question

    @property
    def items(self) -> tuple[str, ...]:
        """Each wrapped, redacted evidence item."""
        return self._items

    def render(self) -> str:
        """Join the blocks for the model's user message.

        Returns:
            str: The question block, then each item block, one per line.
        """
        return "\n".join((self._question, *self._items))


@dataclass(frozen=True)
class ChatRequest:
    """Trusted instructions plus one screened context: untrusted text has no other field.

    Attributes:
        instructions (Instructions): The versioned system prompt.
        context (ScreenedContext): Everything untrusted.
        max_completion_tokens (int): Output cap, 1 to 16,384.
        tools (tuple[Mapping[str, Any], ...]): Tool definitions, if any.
        response_format (Mapping[str, Any] | None): A structured-output format.
        facts (TypedFacts | None): Trusted typed facts, sent before the screened blocks.
        tool_choice (str | None): A tool the model must call; sent only with tools.
        parallel_tool_calls (bool | None): Whether several calls may come back at once;
            sent only with tools.
        reasoning_effort (str | None): The pinned reasoning effort, sent when set.
    """

    instructions: Instructions
    context: ScreenedContext
    max_completion_tokens: int
    tools: tuple[Mapping[str, Any], ...] = ()
    response_format: Mapping[str, Any] | None = None
    facts: TypedFacts | None = None
    tool_choice: str | None = None
    parallel_tool_calls: bool | None = None
    reasoning_effort: str | None = None

    def __post_init__(self) -> None:
        """Check the types that keep trusted and untrusted text apart.

        Raises:
            TypeError: If a field has the wrong type.
            ValueError: If the output cap is out of range.
        """
        if not isinstance(self.instructions, Instructions) or not isinstance(
            self.context, ScreenedContext
        ):
            raise TypeError("ChatRequest takes Instructions and a ScreenedContext")
        if self.facts is not None and not isinstance(self.facts, TypedFacts):
            raise TypeError("ChatRequest facts must be TypedFacts")
        if self.reasoning_effort is not None and not isinstance(self.reasoning_effort, str):
            raise TypeError("ChatRequest reasoning_effort must be a string")
        if not 1 <= self.max_completion_tokens <= 16_384:
            raise ValueError("max_completion_tokens must be 1 to 16384")


class PromptShield(Protocol):
    """Prompt Shields: one call, one provider attempt."""

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult | Refusal:
        """Screen a user prompt and at most 5 documents."""
        ...


class PiiDetector(Protocol):
    """PII detection: one call, one provider attempt."""

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]] | Refusal:
        """Detect entities in at most 5 texts of at most 4,800 code points."""
        ...


class Embedder(Protocol):
    """Embeddings: one call, one provider attempt."""

    async def embed(self, texts: Sequence[str]) -> Embeddings | Refusal:
        """Embed approved, minimized texts."""
        ...


class ChatModel(Protocol):
    """Chat completions: one call, one provider attempt."""

    async def complete(self, request: ChatRequest) -> ChatResult | Refusal:
        """Complete one request."""
        ...


@dataclass(frozen=True)
class AiPorts:
    """The four ports, as composed for this process.

    Attributes:
        shield (PromptShield): Prompt Shields.
        pii (PiiDetector): PII detection.
        embedder (Embedder): Embeddings.
        chat (ChatModel): Chat completions.
    """

    shield: PromptShield
    pii: PiiDetector
    embedder: Embedder
    chat: ChatModel


Outcome = RefusalReason | Verdict | Literal["ok"]


@dataclass(frozen=True)
class CallRecord:
    """The fixed fields of one ``spa.ai`` log record; none of them can hold text.

    Attributes:
        operation (AiOperation): Which service.
        outcome (Outcome): ``ok``, a verdict or a refusal reason.
        sent (bool): Whether ``mark_sent`` was confirmed.
        cache_hit (bool): Served from a verdict cache.
        documents (int): Documents or inputs submitted.
        characters (int): UTF-16 units submitted.
        text_records (int): Safety calls: billed records.
        prompt_tokens (int | None): Reported input tokens.
        completion_tokens (int | None): Reported output tokens.
        latency_ms (int | None): Wall time of the attempt.
        stage (Stage | None): The failed attempt's stage.
        request_id (str | None): The provider's request id, kept only if well formed.
        pii_counts (Mapping[PiiCategory, int] | None): Entities found per category.
        call_ref (str | None): The masked reference of the attempt's reservation.
        reasoning_tokens (int | None): Reported reasoning tokens; None when not reported.
        finish (str | None): The chat finish code (:data:`FINISH_CODES`), if any.
        shield (str | None): Prompt Shields: the reply's shape in closed codes, if read.
    """

    operation: AiOperation
    outcome: Outcome
    sent: bool
    cache_hit: bool = False
    documents: int = 0
    characters: int = 0
    text_records: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    latency_ms: int | None = None
    stage: Stage | None = None
    request_id: str | None = None
    pii_counts: Mapping[PiiCategory, int] | None = None
    call_ref: str | None = None
    reasoning_tokens: int | None = None
    finish: str | None = None
    shield: str | None = None


def log_call(record: CallRecord) -> None:
    """Write one ``spa.ai`` record: counts, codes and timings, never text.

    Args:
        record (CallRecord): The call's fields.
    """
    request_id = record.request_id
    if request_id is not None and not _REQUEST_ID.fullmatch(request_id):
        request_id = None
    counts = ",".join(
        f"{category.value}:{count}" for category, count in sorted((record.pii_counts or {}).items())
    )
    logger.info(
        "ai.call operation=%s outcome=%s sent=%s cache_hit=%s documents=%d characters=%d "
        "text_records=%d prompt_tokens=%s completion_tokens=%s latency_ms=%s stage=%s "
        "request_id=%s pii=%s call_ref=%s reasoning_tokens=%s finish=%s shield=%s",
        record.operation.value, str(record.outcome), record.sent, record.cache_hit,
        record.documents, record.characters, record.text_records, record.prompt_tokens,
        record.completion_tokens, record.latency_ms,
        record.stage.value if record.stage else None, request_id, counts or None,
        record.call_ref, record.reasoning_tokens, record.finish, record.shield,
    )  # fmt: skip


FINISH_CODES: Final = frozenset({"stop", "tool_calls", "length", "content_filter"})
"""Chat finish reasons kept as they are; any other value is logged as ``other``."""


@dataclass(frozen=True, slots=True)
class CallTrace:
    """One reserved attempt, as the run that made it saw it: never its raw reservation id.

    Attributes:
        call_ref (str): :func:`call_ref` of the reservation.
        operation (AiOperation): Which service.
    """

    call_ref: str
    operation: AiOperation


_TRAIL: ContextVar[list[CallTrace] | None] = ContextVar("spa_call_trail", default=None)


def call_ref(reservation_id: str) -> str:
    """A reservation's masked reference: reproducible from the ledger snapshot, privately.

    Args:
        reservation_id (str): The reservation (the ticket's value).

    Returns:
        str: 16 hex characters of a SHA-256 over a fixed prefix and the id.
    """
    return hashlib.sha256(f"spa.call/1:{reservation_id}".encode()).hexdigest()[:16]


def run_ref(run_id: UUID) -> str:
    """A run's masked reference, as the evidence lines carry it.

    Args:
        run_id (UUID): The ledger run id.

    Returns:
        str: 16 hex characters of a SHA-256 over a fixed prefix and the id.
    """
    return hashlib.sha256(f"spa.run/1:{run_id}".encode()).hexdigest()[:16]


@contextmanager
def call_trail() -> Iterator[list[CallTrace]]:
    """Collect a trace of every attempt reserved in this context, in reservation order.

    Yields:
        list[CallTrace]: Filled as attempts are reserved.
    """
    trail: list[CallTrace] = []
    token = _TRAIL.set(trail)
    try:
        yield trail
    finally:
        _TRAIL.reset(token)


def trace_call(trace: CallTrace) -> None:
    """Add a reserved attempt to the current trail, if one is being collected.

    Args:
        trace (CallTrace): The attempt.
    """
    trail = _TRAIL.get()
    if trail is not None:
        trail.append(trace)


@dataclass(frozen=True, slots=True)
class ScreeningPlan:
    """Exactly what screening some text will send, counted before anything is sent.

    Attributes:
        shield_calls (int): Prompt Shields calls; each carries the task again.
        safety_records (int): Content Safety text records over all those calls.
        language_records (int): Language text records over every PII piece.
        utf16 (int): UTF-16 units of untrusted text, the task included.
        batches (tuple[tuple[str, ...], ...]): The Shield documents of each call.
        pii_jobs (tuple[tuple[int, int, str], ...]): Each PII piece: which text, its
            offset, the piece; sent five to a call.
    """

    shield_calls: int
    safety_records: int
    language_records: int
    utf16: int
    batches: tuple[tuple[str, ...], ...] = field(repr=False)
    pii_jobs: tuple[tuple[int, int, str], ...] = field(repr=False)

    @property
    def pii_calls(self) -> tuple[tuple[str, ...], ...]:
        """The PII pieces of each call, in order."""
        jobs = self.pii_jobs
        return tuple(
            tuple(piece for _, _, piece in jobs[i : i + PII_DOCS_PER_CALL])
            for i in range(0, len(jobs), PII_DOCS_PER_CALL)
        )


def screening_plan(task: str, items: Sequence[str]) -> ScreeningPlan:
    """Plan screening as :func:`screen_untrusted` sends it, assuming no cache hit.

    Args:
        task (str): The untrusted question; may be empty (sent with any text to screen).
        items (Sequence[str]): Untrusted evidence texts.

    Returns:
        ScreeningPlan: The calls, the records they bill and the pieces they carry.
    """
    # Each distinct piece once; a task-only request still makes one call, and with no task
    # and no text there is nothing to screen, so none is sent.
    pieces = list(dict.fromkeys(p for item in items for p in shield_pieces(item)))
    batches = tuple(tuple(b) for b in shield_batches(pieces) or ([[]] if task else []))
    texts = (task, *items)
    jobs = tuple(
        (i, start, piece) for i, text in enumerate(texts) for start, piece in pii_pieces(text)
    )
    return ScreeningPlan(
        shield_calls=len(batches),
        safety_records=sum(text_records(task) + sum(map(text_records, b)) for b in batches),
        language_records=sum(text_records(piece) for _, _, piece in jobs),
        utf16=sum(utf16_length(t) for t in texts),
        batches=batches,
        pii_jobs=jobs,
    )


SCREENING_BOUNDS: Final = (3, 25, 15, 10_000)
"""Per run: Shield calls, Content Safety records, Language records, UTF-16 units."""


class ScreeningAdmission:
    """A run's screening totals: each turn's plan is admitted whole, or not at all.

    The runner admits exactly once per :func:`screen_untrusted` call, before it sends:
    every model request screens its own slots again, so nothing else admits for it.
    """

    def __init__(self) -> None:
        """Start a run with nothing screened."""
        self._totals = (0, 0, 0, 0)

    @property
    def totals(self) -> tuple[int, int, int, int]:
        """Calls, Safety records, Language records and UTF-16 units admitted so far."""
        return self._totals

    def _after(self, plan: ScreeningPlan) -> tuple[int, int, int, int]:
        calls, safety, language, utf16 = self._totals
        return (
            calls + plan.shield_calls,
            safety + plan.safety_records,
            language + plan.language_records,
            utf16 + plan.utf16,
        )

    def fits(self, plan: ScreeningPlan) -> bool:
        """Whether ``plan`` would be admitted now; changes nothing.

        Args:
            plan (ScreeningPlan): A plan, counted cold.

        Returns:
            bool: True if every bound would still hold after it.
        """
        return all(n <= bound for n, bound in zip(self._after(plan), SCREENING_BOUNDS, strict=True))

    def admit(self, plan: ScreeningPlan) -> bool:
        """Add a turn's plan to the run's totals if every bound still holds.

        Args:
            plan (ScreeningPlan): The turn's plan, counted cold.

        Returns:
            bool: Whether it was admitted; a refused plan adds nothing.
        """
        if not self.fits(plan):
            return False
        self._totals = self._after(plan)
        return True


async def screen_untrusted(
    shield: PromptShield,
    pii: PiiDetector,
    tenant_id: UUID,
    task: str,
    items: Sequence[str],
) -> ScreenedContext | Refusal:
    """Pass untrusted text through Prompt Shields, PII redaction and wrapping.

    Called by an already-authorized use case. The question is the user prompt; each
    item is evidence.

    Args:
        shield (PromptShield): Prompt Shields, usually behind its cache.
        pii (PiiDetector): PII detection, usually behind its cache.
        tenant_id (UUID): The tenant the text belongs to (scopes the PII cache).
        task (str): The untrusted question; may be empty.
        items (Sequence[str]): Untrusted evidence texts.

    Returns:
        ScreenedContext | Refusal: The wrapped context, or why nothing may be sent.
    """
    # One immutable snapshot before the first await: what is screened is what is sealed.
    evidence = tuple(items)
    if utf16_length(task) > TASK_LIMIT:
        return Refusal(RefusalReason.TOO_LONG)
    plan = screening_plan(task, evidence)
    refusal = await _shield_all(shield, task, plan)
    if refusal is not None:
        return refusal
    redacted = await _redact_all(pii, tenant_id, [task, *evidence], plan)
    if isinstance(redacted, Refusal):
        return redacted
    question, *wrapped = (escape(text) for text in redacted)
    return ScreenedContext(
        f"<untrusted-question>{question}</untrusted-question>",
        tuple(
            f'<untrusted-data id="{n}">{text}</untrusted-data>'
            for n, text in enumerate(wrapped, start=1)
        ),
        _SEAL,
    )


async def _shield_all(shield: PromptShield, task: str, plan: ScreeningPlan) -> Refusal | None:
    for batch in plan.batches:
        result = await shield.screen(task, list(batch))
        if isinstance(result, Refusal):
            return result
        verdicts = (result.prompt, *result.documents)
        if Verdict.ATTACK in verdicts:
            return Refusal(RefusalReason.ATTACK_DETECTED)
        # Any doubt already refuses the request, so the remaining batches aren't sent.
        if len(result.documents) != len(batch) or any(v is not Verdict.CLEAN for v in verdicts):
            return Refusal(RefusalReason.CHECK_UNAVAILABLE)
    return None


async def _redact_all(
    pii: PiiDetector, tenant_id: UUID, texts: Sequence[str], plan: ScreeningPlan
) -> list[str] | Refusal:
    jobs = plan.pii_jobs
    found: list[list[Span]] = [[] for _ in texts]
    for first in range(0, len(jobs), PII_DOCS_PER_CALL):
        chunk = jobs[first : first + PII_DOCS_PER_CALL]
        result = await pii.detect(tenant_id, [piece for _, _, piece in chunk])
        if isinstance(result, Refusal):
            return result
        if len(result) != len(chunk):
            return Refusal(RefusalReason.MALFORMED)
        for (i, start, piece), spans in zip(chunk, result, strict=True):
            for span in spans:
                if span.offset < 0 or span.length <= 0 or span.offset + span.length > len(piece):
                    return Refusal(RefusalReason.MALFORMED)
                found[i].append(
                    Span(start + span.offset, start + span.offset + span.length, span.category)
                )
    return [redact(text, merge_spans(spans)) for text, spans in zip(texts, found, strict=True)]
