"""Council ingestion: one monthly source file, acquired, checked and staged as published.

A run fetches one period's file through a source adapter, checks its structure, and
stages every record exactly as published (``raw_row``) together with its manifest, the
audit row and the run's own outcome, in one transaction. The same bytes for the same
tenant, source and period are one version; changed bytes make a new version and never
overwrite an old one. Nothing is converted, trimmed, filtered or de-duplicated here:
that is normalization's job (SPA-07).

Network and parsing happen outside any database transaction. Staging and a ``304``
finish the run under the same checks: the window gate, then, inside the transaction and
after its locks, the run's ownership, the tenant and the run's deadline by the
database clock. A failure is recorded on the run only once the transaction is known to
have rolled back; if its commit outcome is unknown, the run is re-read and, if still
unresolved, left for the next run to reconcile after its deadline.
"""

import asyncio
import csv
import hashlib
import io
import json
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Protocol, TypeVar
from uuid import UUID

from spa.app.lifecycle import Gate, Job, WindowClosedError

logger = logging.getLogger(__name__)

MAX_RECORDS = 100_000
"""Data records per file. Leeds months hold about 20,000 to 35,000. Measured with the
database's insert guard: 100,000 records of about 30 MB stage in about 3 s, inside the
10 s transaction deadline (the bound was lowered from 250,000 rather than widening the
deadline)."""
MAX_FIELDS = 64
"""Fields per record."""
MAX_FIELD_CHARS = 2_000
"""Characters per field."""


class Outcome(StrEnum):
    """How an import run ended (``RUNNING`` until it does)."""

    RUNNING = "RUNNING"
    STAGED_NEW_VERSION = "STAGED_NEW_VERSION"
    SAME_VERSION = "SAME_VERSION"
    NOT_MODIFIED = "NOT_MODIFIED"
    FAILED = "FAILED"


SUCCEEDED = frozenset({Outcome.STAGED_NEW_VERSION, Outcome.SAME_VERSION, Outcome.NOT_MODIFIED})


class Reason(StrEnum):
    """Why a run failed. A closed set: no free text reaches the database or logs."""

    ABANDONED = "abandoned"
    RUN_EXPIRED = "run_expired"
    TENANT_INACTIVE = "tenant_inactive"
    WINDOW_CLOSED = "window_closed"
    CATALOGUE_INVALID = "catalogue_invalid"
    PUBLISHER_CHANGED = "publisher_changed"
    LICENCE_CHANGED = "licence_changed"
    RESOURCE_NOT_FOUND = "resource_not_found"
    RESOURCE_AMBIGUOUS = "resource_ambiguous"
    URL_REFUSED = "url_refused"
    TOO_MANY_REDIRECTS = "too_many_redirects"
    UNEXPECTED_STATUS = "unexpected_status"
    VALIDATOR_MISMATCH = "validator_mismatch"
    CONTENT_ENCODING = "content_encoding"
    PARTIAL_CONTENT = "partial_content"
    LENGTH_MISMATCH = "length_mismatch"
    LIMIT_EXCEEDED = "limit_exceeded"
    UNAVAILABLE = "unavailable"
    TIMEOUT = "timeout"
    UNDECODABLE = "undecodable"
    NUL_BYTE = "nul_byte"
    MALFORMED_CSV = "malformed_csv"
    SCHEMA_DRIFT = "schema_drift"
    DATABASE_ERROR = "database_error"


class IngestFailedError(Exception):
    """A run can't continue; ``reason`` says why, in the closed vocabulary.

    Attributes:
        reason (Reason): Why.
        url (str | None): The resource URL, once known and validated.
        status (int | None): The last HTTP status, when one was received.
    """

    def __init__(self, reason: Reason, url: str | None = None, status: int | None = None) -> None:
        """Keep the reason and what was observed before the failure.

        Args:
            reason (Reason): Why the run failed.
            url (str | None): The validated resource URL, if known.
            status (int | None): The last HTTP status, if any.
        """
        super().__init__(reason.value)
        self.reason = reason
        self.url = url
        self.status = status


class TenantInactiveError(Exception):
    """The tenant is missing or not ACTIVE; nothing may be started or staged for it."""


class MaintenanceRequiredError(Exception):
    """A relation the write probes is in the known adverse statistics state.

    Raised before the write's first statement, so its transaction wrote nothing. The
    owner's maintenance of the stage clears the state; nothing retries automatically.

    Attributes:
        stage (str): The stage that refused.
        relations (tuple[str, ...]): The relations in the adverse state.
    """

    def __init__(self, stage: str, relations: Sequence[str]) -> None:
        """Name the stage and its relations in the adverse state.

        Args:
            stage (str): The stage that refused.
            relations (Sequence[str]): The relations in the adverse state.
        """
        super().__init__(f"{stage}: {', '.join(relations)}")
        self.stage = stage
        self.relations = tuple(relations)


class RunNotOwnedError(Exception):
    """This run is no longer RUNNING (another run abandoned it): it must stage nothing."""


class RunExpiredError(Exception):
    """This run's deadline passed before it could stage; it stages nothing."""


class CommitUnknownError(Exception):
    """The staging transaction's commit outcome is unknown."""


@dataclass(frozen=True, slots=True)
class Licence:
    """What a source's licence evidence says, recorded on every manifest.

    Attributes:
        licence (str): Licence identifier, e.g. ``OGL-UK-3.0``.
        evidence_url (str): Where the licence is stated.
        attribution (str): The attribution text the licence requires.
        publisher_statement (str): The publisher's own words on coverage, quoted.
    """

    licence: str
    evidence_url: str
    attribution: str
    publisher_statement: str


@dataclass(frozen=True, slots=True)
class SourceSpec:
    """A source adapter's fixed identity.

    Attributes:
        source (str): Source key, e.g. ``leeds-spending``.
        adapter_version (str): ``<adapter>/<n>``; changes with parsing or the header.
        header (tuple[str, ...]): The pinned header, names trimmed, in order.
        licence (Licence): Licence and statement for every manifest.
    """

    source: str
    adapter_version: str
    header: tuple[str, ...]
    licence: Licence


@dataclass(frozen=True, slots=True)
class Observation:
    """What a successful earlier run saw for the same tenant, source and period.

    Attributes:
        url (str): The URL that answered it (after any redirect): the representation
            its ETag belongs to.
        etag (str | None): The ETag it received, as sent.
        manifest_id (UUID): The version that run staged or matched.
    """

    url: str
    etag: str | None
    manifest_id: UUID


@dataclass(frozen=True, slots=True)
class Download:
    """One complete, length-checked response body.

    Attributes:
        resource_name (str): The catalogue's name for the resource.
        url (str): The validated resource URL, as listed.
        effective_url (str): The validated URL that answered (after any redirect).
        body (bytes): Exactly the bytes received; never written anywhere.
        sha256 (str): Hex SHA-256 of ``body``.
        etag (str | None): ETag, as sent (bounded).
        last_modified (str | None): Last-Modified, as sent (bounded).
        fetched_at (datetime): When the body finished arriving (UTC, local clock).
    """

    resource_name: str
    url: str
    effective_url: str
    body: bytes
    sha256: str
    etag: str | None
    last_modified: str | None
    fetched_at: datetime


@dataclass(frozen=True, slots=True)
class NotModified:
    """A ``304`` to a conditional request: the file is the observed version.

    Attributes:
        url (str): The URL the conditional request went to and the 304 came from.
        etag (str): The strong ETag the request carried (and the 304 matched, if sent).
        manifest_id (UUID): The observed version's manifest.
    """

    url: str
    etag: str
    manifest_id: UUID


class Source(Protocol):
    """A council source adapter: finds and fetches one period's file."""

    spec: SourceSpec

    async def fetch(self, period: date, conditional: Observation | None) -> Download | NotModified:
        """Fetch the period's file, conditionally when ``conditional`` allows it.

        Args:
            period (date): First day of the month.
            conditional (Observation | None): The last successful observation, or None
                for an unconditional fetch.

        Returns:
            Download | NotModified: The body, or the observed version unchanged.

        Raises:
            IngestFailedError: For any refusal, limit, status or network failure.
        """


@dataclass(frozen=True, slots=True)
class Record:
    """One CSV record, exactly as published.

    Attributes:
        record_number (int): Logical record number; the header is record 0.
        line_number (int): Physical line the record starts on (the header is line 1).
        fields (tuple[str, ...]): Field values, untrimmed. Any width.
    """

    record_number: int
    line_number: int
    fields: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Parsed:
    """A structurally valid file.

    Attributes:
        encoding (str): ``utf-8`` or ``windows-1252``.
        header_fingerprint (str): SHA-256 of the trimmed header names as a JSON array.
        raw_header_fingerprint (str): The same over the names as published.
        records (list[Record]): Every data record, in order.
    """

    encoding: str
    header_fingerprint: str
    raw_header_fingerprint: str
    records: list[Record]


@dataclass(frozen=True, slots=True)
class StageRequest:
    """Everything one staging transaction records. Carries no raw bytes.

    Attributes:
        tenant_id (UUID): The tenant.
        run_id (UUID): The run doing the staging.
        spec (SourceSpec): The adapter's identity.
        period (date): First day of the month.
        resource_name (str): The catalogue's name.
        url (str): The validated resource URL, as listed.
        effective_url (str): The URL that answered.
        etag (str | None): ETag as sent.
        last_modified (str | None): Last-Modified as sent.
        sha256 (str): Hex SHA-256 of the bytes.
        byte_size (int): Length of the bytes.
        fetched_at (datetime): When the bytes arrived.
        parsed (Parsed): The records.
    """

    tenant_id: UUID
    run_id: UUID
    spec: SourceSpec
    period: date
    resource_name: str
    url: str
    effective_url: str
    etag: str | None
    last_modified: str | None
    sha256: str
    byte_size: int
    fetched_at: datetime
    parsed: Parsed


@dataclass(frozen=True, slots=True)
class Staged:
    """What the staging transaction committed.

    Attributes:
        outcome (Outcome): ``STAGED_NEW_VERSION`` or ``SAME_VERSION``.
        manifest_id (UUID): The version staged or matched.
        version (int): Its version number (commit order, not publisher chronology).
    """

    outcome: Outcome
    manifest_id: UUID
    version: int


@dataclass(frozen=True, slots=True)
class Started:
    """A run that has been recorded as RUNNING.

    Attributes:
        run_id (UUID): The run.
        latest (Observation | None): The last successful observation, if any.
    """

    run_id: UUID
    latest: Observation | None


@dataclass(frozen=True, slots=True)
class RunState:
    """A run as the database records it.

    Attributes:
        outcome (Outcome): Its outcome.
        manifest_id (UUID | None): The version it staged, matched or confirmed.
        reason (Reason | None): Why it failed, if it did.
    """

    outcome: Outcome
    manifest_id: UUID | None
    reason: Reason | None


class IngestStore(Protocol):
    """The worker's ingestion transactions. Times come from the database."""

    async def start(self, tenant_id: UUID, source: str, period: date, force: bool) -> Started:
        """Abandon expired runs of this period, then record a new RUNNING run.

        Raises:
            TenantInactiveError: If the tenant isn't ACTIVE.
        """

    async def stage(self, request: StageRequest) -> Staged:
        """Stage a new version, or match an existing one, and finish the run, atomically.

        Raises:
            TenantInactiveError: The tenant stopped being ACTIVE (rolled back).
            RunNotOwnedError: The run isn't RUNNING any more (rolled back).
            RunExpiredError: The run's deadline passed (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """

    async def not_modified(
        self, tenant_id: UUID, run_id: UUID, source: str, period: date, seen: NotModified
    ) -> None:
        """Finish the run as NOT_MODIFIED, under the same checks as ``stage``.

        Raises:
            TenantInactiveError: The tenant stopped being ACTIVE (rolled back).
            RunNotOwnedError: The run isn't RUNNING any more (rolled back).
            RunExpiredError: The run's deadline passed (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """

    async def fail(
        self, tenant_id: UUID, run_id: UUID, reason: Reason, url: str | None, status: int | None
    ) -> bool:
        """Finish the run as FAILED if it is still RUNNING; True if it was."""

    async def outcome(self, tenant_id: UUID, run_id: UUID) -> RunState:
        """Re-read the run as recorded."""


@dataclass(frozen=True, slots=True)
class RunResult:
    """How one run ended.

    Attributes:
        run_id (UUID | None): The run, unless none could be started.
        outcome (Outcome): Its outcome; ``RUNNING`` if a commit outcome stayed unknown.
        reason (Reason | None): Why it failed, if it did.
        manifest_id (UUID | None): The version staged, matched or unchanged.
        version (int | None): Its number, when staged or matched in this run.
        rows (int): Records staged by this run (0 unless a new version).
        sha256 (str | None): The bytes' hash, when a body arrived.
        staging_seconds (float | None): Wall time of the staging transaction.
    """

    run_id: UUID | None
    outcome: Outcome
    reason: Reason | None = None
    manifest_id: UUID | None = None
    version: int | None = None
    rows: int = 0
    sha256: str | None = None
    staging_seconds: float | None = None

    @property
    def ok(self) -> bool:
        """Whether the run succeeded (staged, matched or unchanged).

        Returns:
            bool: True on success.
        """
        return self.outcome in SUCCEEDED


def _fingerprint(names: list[str]) -> str:
    # A JSON array is unambiguous: no delimiter inside a name can merge two names.
    encoded = json.dumps(names, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def decode(body: bytes) -> tuple[str, str]:
    """Decode strictly: UTF-8 (a BOM is dropped), else Windows-1252.

    Windows-1252 is tried only when the bytes aren't valid UTF-8, and its five
    undefined bytes still fail. Nothing is ever replaced.

    Args:
        body (bytes): The file.

    Returns:
        tuple[str, str]: The text and the encoding used.

    Raises:
        IngestFailedError: ``undecodable`` or ``nul_byte``.
    """
    try:
        text, encoding = body.decode("utf-8-sig"), "utf-8"
    except UnicodeDecodeError:
        try:
            text, encoding = body.decode("cp1252"), "windows-1252"
        except UnicodeDecodeError:
            raise IngestFailedError(Reason.UNDECODABLE) from None
    if "\x00" in text:
        # PostgreSQL text can't hold NUL; refusing is the only lossless choice.
        raise IngestFailedError(Reason.NUL_BYTE)
    return text, encoding


def parse(body: bytes, header: tuple[str, ...]) -> Parsed:
    """Check a file's structure and keep every record as published.

    The header must be exactly ``header`` once each name is trimmed. Records of any
    width are kept unchanged (normalization rejects them with a code); a structurally
    invalid CSV fails the whole file. Bounds are checked while reading.

    Args:
        body (bytes): The file.
        header (tuple[str, ...]): The pinned header.

    Returns:
        Parsed: The records and fingerprints.

    Raises:
        IngestFailedError: ``undecodable``, ``nul_byte``, ``malformed_csv``,
            ``schema_drift`` or ``limit_exceeded``.
    """
    text, encoding = decode(body)
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    records: list[Record] = []
    try:
        raw_header = next(reader, None)
        if raw_header is None or [name.strip() for name in raw_header] != list(header):
            raise IngestFailedError(Reason.SCHEMA_DRIFT)
        line = reader.line_num
        for fields in reader:
            if len(records) == MAX_RECORDS or len(fields) > MAX_FIELDS:
                raise IngestFailedError(Reason.LIMIT_EXCEEDED)
            if any(len(value) > MAX_FIELD_CHARS for value in fields):
                raise IngestFailedError(Reason.LIMIT_EXCEEDED)
            records.append(Record(len(records) + 1, line + 1, tuple(fields)))
            line = reader.line_num
    except csv.Error:
        raise IngestFailedError(Reason.MALFORMED_CSV) from None
    return Parsed(encoding, _fingerprint(list(header)), _fingerprint(raw_header), records)


_T = TypeVar("_T")


class Ingestor:
    """The ingestion use case: one tenant, one source, one period per run."""

    def __init__(self, source: Source, store: IngestStore, gate: Gate) -> None:
        """Wire the ports.

        Args:
            source (Source): The council adapter.
            store (IngestStore): The worker's database identity.
            gate (Gate): The window gate; ingestion runs only when the window is OPEN.
        """
        self._source = source
        self._store = store
        self._gate = gate

    async def run(self, tenant_id: UUID, period: date, force_fetch: bool = False) -> RunResult:
        """Import one period's file for one tenant.

        Args:
            tenant_id (UUID): The tenant; must be ACTIVE.
            period (date): First day of the month.
            force_fetch (bool): Always fetch unconditionally (byte-level check).

        Returns:
            RunResult: How the run ended.

        Raises:
            WindowClosedError: If the gate refuses the run before it starts.
            TenantInactiveError: If the tenant isn't ACTIVE when the run starts.
        """
        if period.day != 1:
            raise ValueError("period must be the first day of a month")
        await self._gate.check(Job.INGEST)
        spec = self._source.spec
        started = await self._store.start(tenant_id, spec.source, period, force_fetch)
        run_id = started.run_id
        conditional = None if force_fetch else started.latest
        try:
            fetched = await self._source.fetch(period, conditional)
        except IngestFailedError as exc:
            return await self._failed(tenant_id, run_id, exc.reason, exc.url, exc.status)
        if isinstance(fetched, NotModified):
            return await self._not_modified(tenant_id, run_id, spec.source, period, fetched)
        try:
            # Parsing is CPU work; keep it off the event loop.
            parsed = await asyncio.to_thread(parse, fetched.body, spec.header)
        except IngestFailedError as exc:
            # The URL and status are known; the content never leaves the parser.
            return await self._failed(tenant_id, run_id, exc.reason, fetched.effective_url, 200)
        request = StageRequest(
            tenant_id=tenant_id,
            run_id=run_id,
            spec=spec,
            period=period,
            resource_name=fetched.resource_name,
            url=fetched.url,
            effective_url=fetched.effective_url,
            etag=fetched.etag,
            last_modified=fetched.last_modified,
            sha256=fetched.sha256,
            byte_size=len(fetched.body),
            fetched_at=fetched.fetched_at,
            parsed=parsed,
        )
        del fetched  # the bytes are no longer needed; only the parsed records remain
        return await self._stage(request)

    async def _finish(
        self,
        tenant_id: UUID,
        run_id: UUID,
        observed: tuple[str, int],
        sha256: str | None,
        action: Callable[[], Awaitable[_T]],
    ) -> _T | RunResult:
        """Run a finishing transaction behind the gate; map its refusals to outcomes.

        Returns the action's value, or the run's result if the action didn't finish it.
        """
        url, status = observed
        try:
            await self._gate.check(Job.INGEST)
        except WindowClosedError:
            return await self._failed(tenant_id, run_id, Reason.WINDOW_CLOSED, url, status)
        try:
            return await action()
        except CommitUnknownError:
            return await self._reconcile(tenant_id, run_id, sha256)
        except RunNotOwnedError:
            # Another run abandoned this one after its deadline; that outcome stands.
            return await self._recorded(tenant_id, run_id, sha256)
        except RunExpiredError:
            return await self._failed(tenant_id, run_id, Reason.RUN_EXPIRED, url, status)
        except TenantInactiveError:
            return await self._failed(tenant_id, run_id, Reason.TENANT_INACTIVE, url, status)
        except Exception as exc:
            # Rolled back before commit; only the class name is logged.
            logger.warning("ingest.stage_failed run=%s error=%s", run_id, type(exc).__name__)
            return await self._failed(tenant_id, run_id, Reason.DATABASE_ERROR, url, status)

    async def _stage(self, request: StageRequest) -> RunResult:
        began = time.perf_counter()
        staged = await self._finish(
            request.tenant_id,
            request.run_id,
            (request.effective_url, 200),
            request.sha256,
            lambda: self._store.stage(request),
        )
        if isinstance(staged, RunResult):
            return staged
        seconds = time.perf_counter() - began
        run_id = request.run_id
        rows = len(request.parsed.records) if staged.outcome is Outcome.STAGED_NEW_VERSION else 0
        result = RunResult(
            run_id,
            staged.outcome,
            manifest_id=staged.manifest_id,
            version=staged.version,
            rows=rows,
            sha256=request.sha256,
            staging_seconds=seconds,
        )
        _log(result)
        return result

    async def _reconcile(self, tenant_id: UUID, run_id: UUID, sha256: str | None) -> RunResult:
        try:
            state = await self._store.outcome(tenant_id, run_id)
        except Exception:
            state = RunState(Outcome.RUNNING, None, None)
        if state.outcome is Outcome.RUNNING:
            # Unresolved: left RUNNING for the next run to abandon after its deadline.
            logger.warning("ingest.commit_unknown run=%s", run_id)
        result = RunResult(run_id, state.outcome, state.reason, state.manifest_id, sha256=sha256)
        _log(result)
        return result

    async def _recorded(self, tenant_id: UUID, run_id: UUID, sha256: str | None) -> RunResult:
        # The run was finished elsewhere: report what the database says, nothing else.
        state = await self._store.outcome(tenant_id, run_id)
        result = RunResult(run_id, state.outcome, state.reason, state.manifest_id, sha256=sha256)
        _log(result)
        return result

    async def _not_modified(
        self, tenant_id: UUID, run_id: UUID, source: str, period: date, seen: NotModified
    ) -> RunResult:
        done = await self._finish(
            tenant_id,
            run_id,
            (seen.url, 304),
            None,
            lambda: self._store.not_modified(tenant_id, run_id, source, period, seen),
        )
        if isinstance(done, RunResult):
            return done
        result = RunResult(run_id, Outcome.NOT_MODIFIED, manifest_id=seen.manifest_id)
        _log(result)
        return result

    async def _failed(
        self, tenant_id: UUID, run_id: UUID, reason: Reason, url: str | None, status: int | None
    ) -> RunResult:
        if not await self._store.fail(tenant_id, run_id, reason, url, status):
            # Already finished (a success is never overwritten): its record stands.
            return await self._recorded(tenant_id, run_id, None)
        result = RunResult(run_id, Outcome.FAILED, reason)
        _log(result)
        return result


def _log(result: RunResult) -> None:
    # Counts, codes and a hash prefix only: never a field value.
    logger.info(
        "ingest.finished run=%s outcome=%s reason=%s manifest=%s version=%s rows=%d "
        "sha256=%s staging_ms=%s",
        result.run_id,
        result.outcome.value,
        result.reason.value if result.reason else "-",
        result.manifest_id or "-",
        result.version if result.version is not None else "-",
        result.rows,
        result.sha256[:12] if result.sha256 else "-",
        round(result.staging_seconds * 1000) if result.staging_seconds is not None else "-",
    )
