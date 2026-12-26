"""The only module that calls metered AI services (architecture section 13).

Plain ``httpx`` for all four services: one code path owns the deadline, the single
attempt and failure handling, and there are no SDK retries to disable. Every attempt
follows the frozen order reserve, token, confirmed ``mark_sent``, one request, then
``settle`` or ``unknown``. Until SPA-39 supplies its gate, :class:`NoLedger` refuses
every attempt before a token is requested or a transport is touched.
"""

import asyncio
import json
import math
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from typing import Any
from uuid import UUID

import httpx

from spa.adapters.azure_identity import REFRESH_MARGIN_SECONDS, AsyncTokenCredential
from spa.app.ai import (
    EMBEDDING_DIMENSIONS,
    FINISH_CODES,
    PII_API_VERSION,
    SHIELD_API_VERSION,
    TASK_LIMIT,
    AiOperation,
    AiPorts,
    Attempt,
    CallRecord,
    CallTrace,
    ChatRequest,
    ChatResult,
    Embeddings,
    GateRefusedError,
    PiiCategory,
    PiiSpan,
    Refusal,
    RefusalReason,
    ShieldResult,
    SpendGate,
    Stage,
    TextRecords,
    Ticket,
    TokenUsage,
    ToolCall,
    Usage,
    Verdict,
    call_ref,
    log_call,
    trace_call,
)
from spa.app.ai_text import (
    PII_DOCS_PER_CALL,
    SHIELD_CHARS_PER_CALL,
    SHIELD_DOCS_PER_CALL,
    text_records,
    utf16_length,
)
from spa.app.prices import PRICE_VERSION, chat_identity

MAX_RESPONSE_BYTES = 1_048_576
"""A response is abandoned past this many bytes, before it is parsed."""
DEADLINES: Mapping[AiOperation, float] = {
    AiOperation.SHIELD: 10.0,
    AiOperation.PII: 10.0,
    AiOperation.EMBEDDINGS: 20.0,
    AiOperation.CHAT: 60.0,
}
"""Absolute wall-clock seconds per attempt, all inside the frozen 90 s ceiling."""
_PHASE_TIMEOUT = httpx.Timeout(10.0, read=60.0)


class NoLedger:
    """The spend gate until SPA-39: refuses every reservation, so nothing is ever sent."""

    async def reserve(self, attempt: Attempt) -> Ticket:
        """Refuse.

        Args:
            attempt (Attempt): Unused.

        Raises:
            GateRefusedError: Always, with ``SPEND_REFUSED``.
        """
        raise GateRefusedError(RefusalReason.SPEND_REFUSED)

    async def mark_sent(self, ticket: Ticket) -> bool:
        """Never confirm (unreachable: nothing is reserved).

        Args:
            ticket (Ticket): Unused.

        Returns:
            bool: False.
        """
        return False

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        """Unreachable: nothing is sent."""

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        """Unreachable: nothing is sent."""


class ScopedTokens:
    """Entra tokens per scope, reused until five minutes before expiry (as ``TokenPassword``)."""

    def __init__(
        self, credential: AsyncTokenCredential, *, clock: Callable[[], float] = time.time
    ) -> None:
        """Keep the credential; nothing is requested until the first call.

        Args:
            credential (AsyncTokenCredential): The process's managed or workflow identity.
            clock (Callable[[], float]): Seconds since the epoch; tests inject one.
        """
        self._credential = credential
        self._clock = clock
        self._tokens: dict[str, tuple[str, float]] = {}
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        """Never show a token.

        Returns:
            str: A redacted form.
        """
        return "ScopedTokens(<redacted>)"

    async def token(self, scope: str) -> str:
        """Return a token for ``scope`` valid for at least five more minutes.

        Args:
            scope (str): The service's ``.default`` scope.

        Returns:
            str: The access token.
        """
        async with self._lock:
            cached = self._tokens.get(scope)
            if cached is None or self._clock() >= cached[1] - REFRESH_MARGIN_SECONDS:
                issued = await self._credential.get_token(scope)
                cached = (issued.token, float(issued.expires_on))
                self._tokens[scope] = cached
            return cached[0]

    async def close(self) -> None:
        """Close the credential this helper owns."""
        await self._credential.close()


@dataclass(frozen=True)
class Call:
    """One metered request, before it is reserved.

    Attributes:
        operation (AiOperation): Which service.
        url (str): Built from a validated setting and a fixed path, never from input.
        scope (str): The service's token scope.
        payload (Mapping[str, Any]): The JSON body.
        text_records (int | None): Safety calls: records the request bills.
        documents (int): Documents or inputs, for the log record.
        characters (int): UTF-16 units submitted, for the log record.
    """

    operation: AiOperation
    url: str
    scope: str
    payload: Mapping[str, Any]
    text_records: int | None = None
    documents: int = 0
    characters: int = 0


@dataclass(frozen=True)
class Interpreted[T]:
    """An adapter's reading of a complete 2xx body.

    Attributes:
        usage (Usage | None): Trustworthy usage to settle, or None when it is missing or
            invalid (the attempt is then held ``unknown``).
        outcome (T | Refusal): The result, or why the output is refused.
    """

    usage: Usage | None
    outcome: T | Refusal
    pii_counts: Mapping[PiiCategory, int] | None = None
    finish: str | None = None
    """Chat only: the bounded finish code (:data:`spa.app.ai.FINISH_CODES` or ``other``)."""
    shield: str | None = None
    """Prompt Shields only: the reply's shape, in closed codes (:func:`_shield_shape`)."""


class _AttemptFailedError(Exception):
    def __init__(self, reason: RefusalReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True)
class _Reply:
    body: bytes
    request_id: str | None


class MeteredTransport:
    """Sends one metered request through the spend gate; never retries."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        tokens: ScopedTokens,
        gate: SpendGate,
        *,
        deadline: float | None = None,
    ) -> None:
        """Wire the transport.

        Args:
            client (httpx.AsyncClient): No redirects, no transport retries.
            tokens (ScopedTokens): Bearer tokens per scope.
            gate (SpendGate): The spend gate every attempt goes through.
            deadline (float | None): Tests only: one deadline for every operation.
        """
        self._client = client
        self._tokens = tokens
        self._gate = gate
        self._deadline = deadline

    async def post_once[T](
        self, call: Call, interpret: Callable[[bytes], Interpreted[T]]
    ) -> T | Refusal:
        """Make exactly one attempt and tell the gate how it ended.

        Args:
            call (Call): The request.
            interpret (Callable[[bytes], Interpreted[T]]): Reads a complete 2xx body.

        Returns:
            T | Refusal: The result, or a refusal with the attempt's stage.

        Raises:
            asyncio.CancelledError: Propagated after the attempt is held ``unknown``.
        """
        body = json.dumps(call.payload, separators=(",", ":")).encode()
        record = CallRecord(
            call.operation,
            "ok",
            sent=False,
            documents=call.documents,
            characters=call.characters,
            text_records=call.text_records or 0,
        )
        try:
            ticket = await self._gate.reserve(Attempt(call.operation, body, call.text_records))
        except GateRefusedError as exc:
            return _refused(record, exc.reason, Stage.BEFORE_SENT)
        except Exception:
            return _refused(record, RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT)
        ref = call_ref(ticket.value)
        trace_call(CallTrace(ref, call.operation))
        record = replace(record, call_ref=ref)
        try:
            token = await self._tokens.token(call.scope)
        except Exception:
            # Nothing was sent; releasing the reservation is SPA-39's never-sent recovery.
            return _refused(record, RefusalReason.REJECTED, Stage.BEFORE_SENT)
        try:
            confirmed = await self._gate.mark_sent(ticket)
        except Exception:
            confirmed = False
        if confirmed is not True:
            # A lost acknowledgement never permits dispatch.
            return _refused(record, RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT)
        record = replace(record, sent=True)
        started = time.monotonic()
        try:
            reply = await self._send(call, token, body)
        except asyncio.CancelledError:
            await self._unknown(ticket)
            log_call(_timed(record, started, RefusalReason.CHECK_UNAVAILABLE))
            raise
        except _AttemptFailedError as failure:
            await self._unknown(ticket)
            return _refused(_timed(record, started, None), failure.reason, Stage.AFTER_SENT)
        record = replace(_timed(record, started, None), request_id=reply.request_id)
        try:
            interpreted = interpret(reply.body)
        except Exception:
            interpreted = Interpreted(None, Refusal(RefusalReason.MALFORMED))
        record = replace(record, finish=interpreted.finish, shield=interpreted.shield)
        if interpreted.usage is None:
            await self._unknown(ticket, reply.request_id)
            reason = (
                interpreted.outcome.reason
                if isinstance(interpreted.outcome, Refusal)
                else RefusalReason.MALFORMED
            )
            return _refused(record, reason, Stage.AFTER_SENT)
        record = replace(_with_usage(record, interpreted.usage), pii_counts=interpreted.pii_counts)
        try:
            await self._gate.settle(ticket, interpreted.usage, request_id=reply.request_id)
        except Exception:
            # The settle may have committed; the SENT liability stays for recovery.
            return _refused(record, RefusalReason.SPEND_REFUSED, Stage.AFTER_SENT)
        if isinstance(interpreted.outcome, Refusal):
            return _refused(record, interpreted.outcome.reason, Stage.AFTER_SENT)
        log_call(record)
        return interpreted.outcome

    async def _send(self, call: Call, token: str, body: bytes) -> _Reply:
        deadline = self._deadline if self._deadline is not None else DEADLINES[call.operation]
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            # Uncompressed, so the size cap counts bytes before anything is inflated.
            "Accept-Encoding": "identity",
        }
        try:
            # httpx timeouts apply per phase or chunk; this bounds the whole attempt.
            async with (
                asyncio.timeout(deadline),
                self._client.stream("POST", call.url, content=body, headers=headers) as response,
            ):
                # Identity was asked for; anything else is refused before a byte is read,
                # so nothing is ever inflated.
                encoding = response.headers.get("content-encoding", "identity")
                if encoding.strip().lower() not in ("", "identity"):
                    raise _AttemptFailedError(RefusalReason.MALFORMED)
                data = bytearray()
                async for chunk in response.aiter_bytes():  # identity: nothing is decoded
                    if len(data) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise _AttemptFailedError(RefusalReason.MALFORMED)
                    data.extend(chunk)
                status = response.status_code
                request_id = response.headers.get("apim-request-id") or response.headers.get(
                    "x-request-id"
                )
        except _AttemptFailedError:
            raise
        except (TimeoutError, httpx.TimeoutException):
            raise _AttemptFailedError(RefusalReason.TIMEOUT) from None
        except Exception:
            # Any other failure is still after SENT; its text is never kept.
            raise _AttemptFailedError(RefusalReason.CHECK_UNAVAILABLE) from None
        if 200 <= status < 300:
            return _Reply(bytes(data), request_id)
        raise _AttemptFailedError(_status_reason(status, bytes(data)))

    async def _unknown(self, ticket: Ticket, request_id: str | None = None) -> None:
        try:
            await self._gate.unknown(ticket, request_id=request_id)
        except Exception:
            # The confirmed SENT liability stays for SPA-39's recovery.
            return


def _status_reason(status: int, body: bytes) -> RefusalReason:
    if status == 429:
        return RefusalReason.THROTTLED
    if status >= 500:
        return RefusalReason.CHECK_UNAVAILABLE
    if status == 400 and _error_code(body) == "content_filter":
        return RefusalReason.CONTENT_FILTERED
    return RefusalReason.REJECTED


def _error_code(body: bytes) -> str | None:
    # Only the code is read; the message is never kept.
    try:
        error = json.loads(body).get("error")
        code = error.get("code") if isinstance(error, dict) else None
    except Exception:  # malformed, or nested deep enough to exhaust the parser
        return None
    return code if isinstance(code, str) else None


def _timed(record: CallRecord, started: float, outcome: RefusalReason | None) -> CallRecord:
    timed = replace(record, latency_ms=int((time.monotonic() - started) * 1000))
    return timed if outcome is None else replace(timed, outcome=outcome, stage=Stage.AFTER_SENT)


def _with_usage(record: CallRecord, usage: Usage) -> CallRecord:
    if isinstance(usage, TokenUsage):
        return replace(
            record, prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens,
            reasoning_tokens=usage.reasoning_tokens,
        )  # fmt: skip
    return replace(record, text_records=usage.records)


def _refused(record: CallRecord, reason: RefusalReason, stage: Stage) -> Refusal:
    log_call(replace(record, outcome=reason, stage=stage))
    return Refusal(reason, stage)


SHIELD_PATH = "contentsafety/text:shieldPrompt"
PII_PATH = "language/:analyze-text"
EMBEDDINGS_PATH = "openai/v1/embeddings"
CHAT_PATH = "openai/v1/chat/completions"
_MAX_COUNT = 2**31
# The PII entity policy (owner, 2026-12-17): the personal data that can appear in UK
# council supplier-payment evidence. Organisations, dates and amounts are the evidence
# itself, so they aren't requested. Only GA category names are sent; sort codes and
# domestic account numbers have preview categories only. Any other returned category
# becomes OTHER. Exact names are confirmed at the first authorized call.
PII_CATEGORIES: Mapping[str, PiiCategory] = {
    "Person": PiiCategory.PERSON,
    "Email": PiiCategory.EMAIL,
    "PhoneNumber": PiiCategory.PHONE,
    "Address": PiiCategory.ADDRESS,
    "InternationalBankingAccountNumber": PiiCategory.BANK_ACCOUNT,
    "SWIFTCode": PiiCategory.BANK_ACCOUNT,
    "CreditCardNumber": PiiCategory.BANK_ACCOUNT,
    "UKNationalInsuranceNumber": PiiCategory.ID_NUMBER,
    "UKNationalHealthNumber": PiiCategory.ID_NUMBER,
    "UKUniqueTaxpayerNumber": PiiCategory.ID_NUMBER,
    "UKDriversLicenseNumber": PiiCategory.ID_NUMBER,
    "UKElectoralRollNumber": PiiCategory.ID_NUMBER,
    "USUKPassportNumber": PiiCategory.ID_NUMBER,
}
_PII_DOCUMENT_LIMIT = 5_120


def _service_url(endpoint: str, path: str) -> str:
    return f"{endpoint.rstrip('/')}/{path}"


def _count(value: object) -> int | None:
    # A trustworthy counter: an int (never a bool) that fits a ledger column.
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value < _MAX_COUNT:
        return value
    return None


def _parse(body: bytes) -> dict[str, Any] | None:
    try:
        value = json.loads(body)
    except Exception:  # malformed, or nested deep enough to exhaust the parser
        return None
    return value if isinstance(value, dict) else None


class AzureShield:
    """Prompt Shields over REST (``2024-09-01``): one call, one attempt."""

    def __init__(self, transport: MeteredTransport, endpoint: str, scope: str) -> None:
        """Wire the adapter.

        Args:
            transport (MeteredTransport): The metered transport.
            endpoint (str): The validated Content Safety origin.
            scope (str): Its token scope.
        """
        self._transport = transport
        self._url = f"{_service_url(endpoint, SHIELD_PATH)}?api-version={SHIELD_API_VERSION}"
        self._scope = scope

    def _payload(self, user_prompt: str, documents: Sequence[str]) -> dict[str, Any]:
        if (
            len(documents) > SHIELD_DOCS_PER_CALL
            or sum(utf16_length(d) for d in documents) > SHIELD_CHARS_PER_CALL
            or utf16_length(user_prompt) > TASK_LIMIT
        ):
            raise ValueError("a Prompt Shields call is at most 5 documents and 10,000 characters")
        return {"userPrompt": user_prompt, "documents": list(documents)}

    async def screen(self, user_prompt: str, documents: Sequence[str]) -> ShieldResult | Refusal:
        """Screen one user prompt and its documents.

        Args:
            user_prompt (str): The question; sent even when empty.
            documents (Sequence[str]): At most 5 pieces, 10,000 characters together.

        Returns:
            ShieldResult | Refusal: CLEAN only for an explicit ``attackDetected: false``,
            except where nothing was submitted: an empty question, or no documents.
        """
        payload = self._payload(user_prompt, documents)
        records = text_records(user_prompt) + sum(text_records(d) for d in documents)
        call = Call(
            AiOperation.SHIELD,
            self._url,
            self._scope,
            payload,
            text_records=records,
            documents=len(documents),
            characters=utf16_length(user_prompt) + sum(utf16_length(d) for d in documents),
        )
        count = len(documents)

        def interpret(body: bytes) -> Interpreted[ShieldResult]:
            # A complete 2xx bills its text records whatever the body says.
            parsed = _parse(body)
            if parsed is None:
                return Interpreted(TextRecords(records), Refusal(RefusalReason.MALFORMED))
            result = _shield_result(parsed, count, empty_prompt=not user_prompt)
            return Interpreted(TextRecords(records), result, shield=_shield_shape(parsed, count))

        return await self._transport.post_once(call, interpret)


def _shield_verdict(analysis: object) -> Verdict:
    if not isinstance(analysis, dict):
        return Verdict.UNCHECKED
    detected = analysis.get("attackDetected")
    if detected is True:
        return Verdict.ATTACK
    return Verdict.CLEAN if detected is False else Verdict.UNCHECKED


def _analysis_code(analysis: object) -> str:
    if analysis is None:
        return "absent"
    verdict = _shield_verdict(analysis)
    return {Verdict.ATTACK: "attack", Verdict.CLEAN: "clean"}.get(verdict, "malformed")


def _shield_shape(parsed: dict[str, Any], count: int) -> str:
    """The reply's shape as closed codes, never its text: ``prompt:<code>,documents:<code>``."""
    analyses = parsed.get("documentsAnalysis")
    if not isinstance(analyses, list):
        documents = "absent" if analyses is None else "malformed"
    elif len(analyses) != count:
        documents = "count"
    else:
        documents = "+".join(sorted({_analysis_code(a) for a in analyses})) or "none"
    return f"prompt:{_analysis_code(parsed.get('userPromptAnalysis'))},documents:{documents}"


def _shield_result(parsed: dict[str, Any], count: int, *, empty_prompt: bool) -> ShieldResult:
    analysis = parsed.get("userPromptAnalysis")
    # Only what wasn't submitted may come back without a verdict: an empty question, or
    # the analysis list of a call with no documents. Anything submitted needs its own.
    prompt = Verdict.CLEAN if empty_prompt and analysis is None else _shield_verdict(analysis)
    analyses = parsed.get("documentsAnalysis")
    if count == 0 and analyses is None:
        analyses = []
    if not isinstance(analyses, list) or len(analyses) != count:
        # A malformed or extra analysis leaves the whole call unchecked.
        verdict = Verdict.ATTACK if prompt is Verdict.ATTACK else Verdict.UNCHECKED
        return ShieldResult(verdict, (Verdict.UNCHECKED,) * count)
    return ShieldResult(prompt, tuple(_shield_verdict(a) for a in analyses))


class AzurePii:
    """Language PII detection (``2024-11-01``): one call, one attempt, positions only."""

    def __init__(self, transport: MeteredTransport, endpoint: str, scope: str) -> None:
        """Wire the adapter.

        Args:
            transport (MeteredTransport): The metered transport.
            endpoint (str): The validated Language origin.
            scope (str): Its token scope.
        """
        self._transport = transport
        self._url = f"{_service_url(endpoint, PII_PATH)}?api-version={PII_API_VERSION}"
        self._scope = scope

    def _payload(self, texts: Sequence[str]) -> dict[str, Any]:
        if len(texts) > PII_DOCS_PER_CALL or any(len(t) > _PII_DOCUMENT_LIMIT for t in texts):
            raise ValueError("a PII call is at most 5 documents of 5,120 code points")
        return {
            "kind": "PiiEntityRecognition",
            "parameters": {
                "modelVersion": "latest",
                "stringIndexType": "UnicodeCodePoint",
                "loggingOptOut": True,
                "piiCategories": list(PII_CATEGORIES),
            },
            "analysisInput": {
                "documents": [
                    {"id": str(n), "language": "en", "text": t}
                    for n, t in enumerate(texts, start=1)
                ]
            },
        }

    async def detect(self, tenant_id: UUID, texts: Sequence[str]) -> list[list[PiiSpan]] | Refusal:
        """Detect entities, validated before any offset is used.

        Args:
            tenant_id (UUID): Unused here; the cache scopes by tenant.
            texts (Sequence[str]): At most 5 texts.

        Returns:
            list[list[PiiSpan]] | Refusal: Spans per text, or ``MALFORMED``.
        """
        if not texts:
            return []
        payload = self._payload(texts)
        records = sum(text_records(t) for t in texts)
        call = Call(
            AiOperation.PII,
            self._url,
            self._scope,
            payload,
            text_records=records,
            documents=len(texts),
            characters=sum(utf16_length(t) for t in texts),
        )
        lengths = {str(n): len(t) for n, t in enumerate(texts, start=1)}

        def interpret(body: bytes) -> Interpreted[list[list[PiiSpan]]]:
            parsed = _parse(body)
            spans = None if parsed is None else _pii_spans(parsed, lengths)
            if spans is None:
                return Interpreted(TextRecords(records), Refusal(RefusalReason.MALFORMED))
            counts = Counter(span.category for found in spans for span in found)
            return Interpreted(TextRecords(records), spans, dict(counts))

        return await self._transport.post_once(call, interpret)


def _pii_spans(parsed: dict[str, Any], lengths: Mapping[str, int]) -> list[list[PiiSpan]] | None:
    results = parsed.get("results")
    if not isinstance(results, dict):
        return None
    documents, errors = results.get("documents"), results.get("errors", [])
    if not isinstance(documents, list) or not isinstance(errors, list) or errors:
        return None
    by_id: dict[str, list[PiiSpan]] = {}
    for document in documents:
        if not isinstance(document, dict):
            return None
        doc_id, entities = document.get("id"), document.get("entities")
        if (
            not isinstance(doc_id, str)
            or doc_id not in lengths
            or doc_id in by_id
            or not isinstance(entities, list)
        ):
            return None
        spans = [_pii_span(e, lengths[doc_id]) for e in entities]
        if any(s is None for s in spans):
            return None
        by_id[doc_id] = [s for s in spans if s is not None]
    if by_id.keys() != lengths.keys():
        return None
    return [by_id[doc_id] for doc_id in lengths]


def _pii_span(entity: object, length: int) -> PiiSpan | None:
    if not isinstance(entity, dict):
        return None
    offset, size, score = (
        _count(entity.get("offset")),
        entity.get("length"),
        entity.get("confidenceScore"),
    )
    size = _count(size)
    if offset is None or size is None or size == 0 or offset + size > length:
        return None
    if not isinstance(score, int | float) or isinstance(score, bool) or not 0 <= score <= 1:
        return None
    category = entity.get("category")
    label = PII_CATEGORIES.get(category, PiiCategory.OTHER) if isinstance(category, str) else None
    return None if label is None else PiiSpan(label, offset, size, float(score))


class AzureEmbedder:
    """Embeddings on the OpenAI v1 path, 1,024 dimensions: one call, one attempt."""

    def __init__(
        self, transport: MeteredTransport, endpoint: str, scope: str, deployment: str
    ) -> None:
        """Wire the adapter.

        Args:
            transport (MeteredTransport): The metered transport.
            endpoint (str): The validated Azure OpenAI origin.
            scope (str): Its token scope.
            deployment (str): The configured embedding deployment.
        """
        self._transport = transport
        self._url = _service_url(endpoint, EMBEDDINGS_PATH)
        self._scope = scope
        self._deployment = deployment

    async def embed(self, texts: Sequence[str]) -> Embeddings | Refusal:
        """Embed approved, minimized texts.

        Args:
            texts (Sequence[str]): 1 to 2,048 inputs.

        Returns:
            Embeddings | Refusal: Vectors in input order, mapped by index.

        Raises:
            ValueError: For no inputs or more than 2,048.
        """
        if not 1 <= len(texts) <= 2_048:
            raise ValueError("an embeddings call takes 1 to 2048 inputs")
        payload = {
            "model": self._deployment,
            "input": list(texts),
            "dimensions": EMBEDDING_DIMENSIONS,
            "encoding_format": "float",
        }
        call = Call(
            AiOperation.EMBEDDINGS,
            self._url,
            self._scope,
            payload,
            documents=len(texts),
            characters=sum(utf16_length(t) for t in texts),
        )
        count = len(texts)

        def interpret(body: bytes) -> Interpreted[Embeddings]:
            parsed = _parse(body) or {}
            usage = parsed.get("usage")
            tokens = _count(usage.get("prompt_tokens")) if isinstance(usage, dict) else None
            if tokens is None:
                return Interpreted(None, Refusal(RefusalReason.MALFORMED))
            vectors = _vectors(parsed.get("data"), count)
            if vectors is None:
                return Interpreted(TokenUsage(tokens), Refusal(RefusalReason.MALFORMED))
            return Interpreted(TokenUsage(tokens), Embeddings(vectors, TokenUsage(tokens)))

        return await self._transport.post_once(call, interpret)


def _vectors(data: object, count: int) -> tuple[tuple[float, ...], ...] | None:
    if not isinstance(data, list) or len(data) != count:
        return None
    by_index: dict[int, tuple[float, ...]] = {}
    for item in data:
        if not isinstance(item, dict):
            return None
        index, vector = _count(item.get("index")), item.get("embedding")
        if index is None or index >= count or index in by_index:
            return None
        if not isinstance(vector, list) or len(vector) != EMBEDDING_DIMENSIONS:
            return None
        if not all(isinstance(v, int | float) and not isinstance(v, bool) for v in vector):
            return None
        try:
            values = tuple(float(v) for v in vector)  # an int too big for a float overflows
        except OverflowError:
            return None
        if not all(math.isfinite(v) for v in values):
            return None
        by_index[index] = values
    return tuple(by_index[i] for i in range(count))


class AzureChat:
    """Chat completions on the OpenAI v1 path: one call, one attempt."""

    def __init__(
        self,
        transport: MeteredTransport,
        endpoint: str,
        scope: str,
        deployment: str,
        *,
        identity: str = chat_identity(PRICE_VERSION),
    ) -> None:
        """Wire the adapter.

        Args:
            transport (MeteredTransport): The metered transport.
            endpoint (str): The validated Azure OpenAI origin.
            scope (str): Its token scope.
            deployment (str): The configured chat deployment.
            identity (str): The model every response must name: the one this build's
                price version was priced for (a month opens only at that version).
        """
        self._transport = transport
        self._url = _service_url(endpoint, CHAT_PATH)
        self._scope = scope
        self._deployment = deployment
        self._identity = identity

    async def complete(self, request: ChatRequest) -> ChatResult | Refusal:
        """Complete one request: trusted instructions as system, screened context as user.

        Args:
            request (ChatRequest): The request.

        Returns:
            ChatResult | Refusal: An accepted completion, or why it was refused.
        """
        user = request.context.render()
        if request.facts is not None:
            facts = json.dumps(request.facts.as_json(), separators=(",", ":"))
            user = f"<facts>{facts}</facts>\n{user}"
        payload: dict[str, Any] = {
            "model": self._deployment,
            "messages": [
                {"role": "system", "content": request.instructions.text},
                {"role": "user", "content": user},
            ],
            "max_completion_tokens": request.max_completion_tokens,
        }
        if request.tools:
            payload["tools"] = [dict(t) for t in request.tools]
            if request.tool_choice is not None:
                payload["tool_choice"] = {
                    "type": "function",
                    "function": {"name": request.tool_choice},
                }
            if request.parallel_tool_calls is not None:
                payload["parallel_tool_calls"] = request.parallel_tool_calls
        if request.response_format is not None:
            payload["response_format"] = dict(request.response_format)
        if request.reasoning_effort is not None:
            payload["reasoning_effort"] = request.reasoning_effort
        call = Call(
            AiOperation.CHAT,
            self._url,
            self._scope,
            payload,
            documents=1,
            characters=utf16_length(user) + utf16_length(request.instructions.text),
        )

        def interpret(body: bytes) -> Interpreted[ChatResult]:
            parsed = _parse(body) or {}
            if parsed.get("model") != self._identity:
                # Usage priced for another model can't be trusted: hold the maximum. Checked
                # before any telemetry, so nothing optional can turn it into another refusal.
                mismatch = Refusal(RefusalReason.MODEL_MISMATCH)
                return Interpreted(None, mismatch, finish=_finish_code(parsed))
            finish = _finish_code(parsed)
            usage = _chat_usage(parsed.get("usage"))
            if usage is None:
                return Interpreted(None, Refusal(RefusalReason.MALFORMED), finish=finish)
            return Interpreted(usage, _chat_result(parsed, usage, request), finish=finish)

        return await self._transport.post_once(call, interpret)


def _finish_code(parsed: dict[str, Any]) -> str | None:
    """The first choice's finish reason, bounded: never free text in a log line."""
    choices = parsed.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    finish = choices[0].get("finish_reason")
    if finish is None:
        return None
    # Any JSON type can arrive here; only a known string is kept.
    return finish if isinstance(finish, str) and finish in FINISH_CODES else "other"


def _chat_usage(usage: object) -> TokenUsage | None:
    if not isinstance(usage, dict):
        return None
    prompt, completion = _count(usage.get("prompt_tokens")), _count(usage.get("completion_tokens"))
    if prompt is None or completion is None:
        return None
    details = usage.get("completion_tokens_details")
    reasoning = _count(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    if reasoning is not None and reasoning > completion:
        reasoning = None  # inside completion by definition; anything else isn't trusted
    return TokenUsage(prompt, completion, reasoning)


def _chat_result(
    parsed: dict[str, Any], usage: TokenUsage, request: ChatRequest
) -> ChatResult | Refusal:
    malformed = Refusal(RefusalReason.MALFORMED)
    # An overrun is settled in full by the caller; only the output is refused.
    if usage.completion_tokens > request.max_completion_tokens:
        return malformed
    choices = parsed.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        return malformed
    finish, message = choices[0].get("finish_reason"), choices[0].get("message")
    if finish == "content_filter":
        return Refusal(RefusalReason.CONTENT_FILTERED)
    if not isinstance(message, dict):
        return malformed
    # A field may be absent or null; any other wrong type is malformed, never normalized.
    content, refusal = message.get("content"), message.get("refusal")
    raw_calls = message.get("tool_calls")
    if not isinstance(content, str | None) or not isinstance(refusal, str | None):
        return malformed
    if not isinstance(raw_calls, list | None):
        return malformed
    if refusal:
        return Refusal(RefusalReason.CONTENT_FILTERED)
    if finish == "stop" and content and raw_calls is None:
        return ChatResult(content, (), usage)
    if finish == "tool_calls" and request.tools and raw_calls:
        calls = [_tool_call(c) for c in raw_calls]
        if all(c is not None for c in calls):
            return ChatResult(content or None, tuple(c for c in calls if c is not None), usage)
    return malformed


def _tool_call(raw: object) -> ToolCall | None:
    if not isinstance(raw, dict) or raw.get("type") != "function":
        return None
    function = raw.get("function")
    if not isinstance(function, dict):
        return None
    call_id, name, arguments = raw.get("id"), function.get("name"), function.get("arguments")
    if not all(isinstance(v, str) and v for v in (call_id, name)) or not isinstance(arguments, str):
        return None
    return ToolCall(str(call_id), str(name), arguments)


@dataclass(frozen=True)
class AzureAiConfig:
    """Validated service settings (see :class:`spa.settings.AiSettings`).

    Attributes:
        openai_endpoint (str): Azure OpenAI origin.
        safety_endpoint (str): Content Safety origin.
        language_endpoint (str): Language origin.
        chat_deployment (str): Chat deployment.
        embedding_deployment (str): Embedding deployment.
        openai_scope (str): Azure OpenAI token scope.
        cognitive_scope (str): Content Safety and Language token scope.
    """

    openai_endpoint: str
    safety_endpoint: str
    language_endpoint: str
    chat_deployment: str
    embedding_deployment: str
    openai_scope: str
    cognitive_scope: str


@asynccontextmanager
async def azure_clients(
    config: AzureAiConfig,
    credential: AsyncTokenCredential,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[Callable[[SpendGate], AiPorts]]:
    """Open one client and token cache; yield a factory of uncached ports per spend gate.

    Each run gets its own :class:`MeteredTransport` over its own gate, so a run's
    attempts are metered through that run's bounds (design §9.1).

    Args:
        config (AzureAiConfig): Validated endpoints, deployments and scopes.
        credential (AsyncTokenCredential): The process identity, owned from here on.
        transport (httpx.AsyncBaseTransport | None): Tests only.

    Yields:
        Callable[[SpendGate], AiPorts]: Builds the four adapters over a given gate.
    """
    client = httpx.AsyncClient(
        transport=transport or httpx.AsyncHTTPTransport(retries=0),
        timeout=_PHASE_TIMEOUT,
        follow_redirects=False,
        trust_env=False,  # no proxy or .netrc from the environment
    )
    tokens = ScopedTokens(credential)

    def ports_for(gate: SpendGate) -> AiPorts:
        metered = MeteredTransport(client, tokens, gate)
        return AiPorts(
            AzureShield(metered, config.safety_endpoint, config.cognitive_scope),
            AzurePii(metered, config.language_endpoint, config.cognitive_scope),
            AzureEmbedder(
                metered, config.openai_endpoint, config.openai_scope, config.embedding_deployment
            ),
            AzureChat(metered, config.openai_endpoint, config.openai_scope, config.chat_deployment),
        )

    try:
        yield ports_for
    finally:
        try:
            await client.aclose()
        finally:
            await tokens.close()


@asynccontextmanager
async def azure_ports(
    config: AzureAiConfig,
    gate: SpendGate,
    credential: AsyncTokenCredential,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> AsyncIterator[AiPorts]:
    """Open the real adapters on one client; close it and the credential on exit.

    Args:
        config (AzureAiConfig): Validated endpoints, deployments and scopes.
        gate (SpendGate): The spend gate; :class:`NoLedger` until SPA-39.
        credential (AsyncTokenCredential): The process identity, owned from here on.
        transport (httpx.AsyncBaseTransport | None): Tests only.

    Yields:
        AiPorts: The four adapters, uncached.
    """
    async with azure_clients(config, credential, transport=transport) as ports_for:
        yield ports_for(gate)
