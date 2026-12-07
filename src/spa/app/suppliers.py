"""Supplier resolution: verified payments grouped into tenant-local suppliers (FR-3).

Named payments group by exact spelling, then by ``name-norm/1`` key.

A supplier is a **provisional name grouping** within one tenant, never a verified legal
entity. Blank and redacted payments are never resolved. Resolution runs after
normalization has committed, in its own short transactions: the keys, suppliers and
aliases of a version are written in chunks (idempotent, immutable, so a crash between
chunks leaves only correct partial work), and a final transaction publishes the version
as complete; the database refuses that record unless every named payment has an alias
and every count matches. Until then the version's payments read as PENDING.

Nothing is retried automatically. A commit whose outcome is lost is reconciled once,
against everything it should have written; anything less stops for an explicit retry.
A version reads as resolved only when its committed completion record is read back and
carries this rule's fingerprint (and, after a write, the expected counts).
Logs carry counts and identifiers only, never a name, a key or a hash of either.
"""

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol
from uuid import UUID

from spa.app.ingest import CommitUnknownError, MaintenanceRequiredError, TenantInactiveError
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.domain.supplier_names import (
    EXPECTED_FINGERPRINT,
    Mode,
    RuleNotFrozenError,
    name_key,
    require_frozen,
)

logger = logging.getLogger(__name__)

CHUNK: Final = 5_000
"""Spellings per write transaction (each statement takes the whole chunk)."""
BACKLOG_DEFAULT: Final = 24
BACKLOG_MAX: Final = 100


class VersionNotVerifiedError(Exception):
    """The version isn't verified, so its payments can't be resolved."""


class VersionNotFoundError(Exception):
    """No such version in this tenant."""


class RuleMismatchError(Exception):
    """A stored alias or key disagrees with the running rule: stop, never overwrite."""


class ReconcileFailedError(Exception):
    """A lost commit couldn't be confirmed: nothing more is written until a retry."""


@dataclass(frozen=True, slots=True)
class Spelling:
    """One distinct named spelling of a version, and its key.

    Attributes:
        name (str): The payment's stored supplier name.
        first_record (int): The lowest record number with this spelling.
        payments (int): How many named payments have it.
        mode (Mode): The key's branch, ``NONE`` without a key.
        key (str | None): Its ``name-norm/1`` key.
        exclusion (str | None): Why it has no key.
        placeholder (bool): Its key is a reviewed placeholder (excluded).
    """

    name: str
    first_record: int
    payments: int
    mode: Mode
    key: str | None
    exclusion: str | None
    placeholder: bool

    @property
    def excluded(self) -> bool:
        """Whether the spelling belongs to no supplier.

        Returns:
            bool: True without a key or with a placeholder key.
        """
        return self.key is None or self.placeholder


@dataclass(frozen=True, slots=True)
class Named:
    """One distinct named spelling of a version, as read (no key yet).

    Attributes:
        name (str): The payment's stored supplier name.
        first_record (int): The lowest record number with this spelling.
        payments (int): How many named payments have it.
    """

    name: str
    first_record: int
    payments: int


@dataclass(frozen=True, slots=True)
class VersionNames:
    """A verified version's named spellings, read once.

    Attributes:
        spellings (tuple[Named, ...]): Distinct spellings, in code-point order.
        absent_payments (int): Blank and redacted payments (never resolved).
        resolved (bool): A completion record already exists for this rule version.
    """

    spellings: tuple[Named, ...]
    absent_payments: int
    resolved: bool


@dataclass(frozen=True, slots=True)
class Counts:
    """The completion record's counts, which the database recomputes and must match.

    Attributes:
        named_payments (int): Named payments.
        absent_payments (int): Blank and redacted payments.
        distinct_spellings (int): Distinct named spellings.
        resolved_spellings (int): Spellings with a supplier.
        excluded_spellings (int): Spellings without one.
        exact_only_spellings (int): Resolved spellings on the exact-only branch.
        resolved_payments (int): Named payments with a supplier.
        excluded_payments (int): Named payments without one.
    """

    named_payments: int
    absent_payments: int
    distinct_spellings: int
    resolved_spellings: int
    excluded_spellings: int
    exact_only_spellings: int
    resolved_payments: int
    excluded_payments: int


@dataclass(frozen=True, slots=True)
class Completion:
    """A committed completion record, as read back.

    Attributes:
        fingerprint (str): The rule fingerprint it was published under.
        counts (Counts): Its counts.
    """

    fingerprint: str
    counts: Counts


@dataclass(frozen=True, slots=True)
class Written:
    """One chunk's per-attempt telemetry; None when a lost commit was reconciled.

    Attributes:
        keys (int | None): Keys this attempt created.
        suppliers (int | None): Suppliers this attempt created.
        aliases (int | None): Aliases this attempt created.
    """

    keys: int | None
    suppliers: int | None
    aliases: int | None


class SupplierStore(Protocol):
    """The worker's supplier-resolution transactions."""

    async def names(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> VersionNames:
        """Read a verified version's distinct named spellings (keys not yet computed)."""
        ...

    async def write(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, chunk: Sequence[Spelling]
    ) -> Written:
        """Write one chunk's keys, suppliers and aliases in one transaction."""
        ...

    async def confirm(self, tenant_id: UUID, rule: str, chunk: Sequence[Spelling]) -> bool:
        """Whether every alias and key of the chunk is committed exactly as expected."""
        ...

    async def complete(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, fingerprint: str, counts: Counts
    ) -> bool:
        """Insert the completion record and its audit row; False if one already existed."""
        ...

    async def completed(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> Completion | None:
        """The committed completion record, if any."""
        ...

    async def backlog(self, tenant_id: UUID, rule: str, limit: int) -> list[UUID]:
        """Verified versions without a completion record, by first observation."""
        ...


class Outcome(StrEnum):
    """How one resolution ended."""

    RESOLVED = "RESOLVED"
    ALREADY_RESOLVED = "ALREADY_RESOLVED"
    NOT_VERIFIED = "NOT_VERIFIED"
    NOT_FOUND = "NOT_FOUND"
    TENANT_INACTIVE = "TENANT_INACTIVE"
    WINDOW_CLOSED = "WINDOW_CLOSED"
    RULE_NOT_FROZEN = "RULE_NOT_FROZEN"
    RULE_MISMATCH = "RULE_MISMATCH"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    MAINTENANCE_REQUIRED = "MAINTENANCE_REQUIRED"


SUCCEEDED = frozenset({Outcome.RESOLVED, Outcome.ALREADY_RESOLVED})


@dataclass(frozen=True, slots=True)
class ResolveResult:
    """How one resolution ended.

    Attributes:
        manifest_id (UUID): The version.
        outcome (Outcome): The outcome.
        counts (Counts | None): The completion record's counts, when published.
        keys_created (int | None): This attempt's new keys; None if not known exactly.
        suppliers_created (int | None): This attempt's new suppliers.
        aliases_created (int | None): This attempt's new aliases.
        chunks (int): Write transactions this attempt committed.
        seconds (float | None): Wall time of the whole run, when it ran.
    """

    manifest_id: UUID
    outcome: Outcome
    counts: Counts | None = None
    keys_created: int | None = None
    suppliers_created: int | None = None
    aliases_created: int | None = None
    chunks: int = 0
    seconds: float | None = None

    @property
    def ok(self) -> bool:
        """Whether the version is published as resolved (now or before).

        Returns:
            bool: True on success.
        """
        return self.outcome in SUCCEEDED


def keyed(name: str, first_record: int, payments: int) -> Spelling:
    """Return one spelling with its ``name-norm/1`` key.

    Args:
        name (str): The stored supplier name.
        first_record (int): Its lowest record number in the version.
        payments (int): Its named payments in the version.

    Returns:
        Spelling: The spelling and its key or exclusion.
    """
    result = name_key(name)
    exclusion = None if result.exclusion is None else result.exclusion.value
    return Spelling(
        name, first_record, payments, result.mode, result.key, exclusion, result.placeholder
    )


def counts(spellings: Sequence[Spelling], absent_payments: int) -> Counts:
    """Return the completion counts for a version's spellings.

    Args:
        spellings (Sequence[Spelling]): Every distinct named spelling.
        absent_payments (int): Blank and redacted payments.

    Returns:
        Counts: The counts the database will recompute.
    """
    resolved = [s for s in spellings if not s.excluded]
    excluded = [s for s in spellings if s.excluded]
    return Counts(
        named_payments=sum(s.payments for s in spellings),
        absent_payments=absent_payments,
        distinct_spellings=len(spellings),
        resolved_spellings=len(resolved),
        excluded_spellings=len(excluded),
        exact_only_spellings=sum(1 for s in resolved if s.mode is Mode.EXACT_ONLY),
        resolved_payments=sum(s.payments for s in resolved),
        excluded_payments=sum(s.payments for s in excluded),
    )


def _total(values: list[int | None]) -> int | None:
    return None if any(v is None for v in values) else sum(v for v in values if v is not None)


class Resolver:
    """The supplier-resolution use case: one tenant, one verified version per call."""

    def __init__(
        self,
        store: SupplierStore,
        gate: Gate,
        expected_fingerprint: str | None = EXPECTED_FINGERPRINT,
        rule: str = "name-norm/1",
    ) -> None:
        """Wire the ports.

        Args:
            store (SupplierStore): The worker's database identity.
            gate (Gate): The window gate; resolution runs only when the window is OPEN.
            expected_fingerprint (str | None): The approved rule's fingerprint; nothing
                is written unless the running rule matches it.
            rule (str): The rule version written.
        """
        self._store = store
        self._gate = gate
        self._expected = expected_fingerprint
        self._rule = rule

    async def run(self, tenant_id: UUID, manifest_id: UUID) -> ResolveResult:
        """Resolve one verified version, or confirm it already is.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.

        Returns:
            ResolveResult: How it ended; never raises for an expected refusal.
        """
        try:
            fingerprint = require_frozen(self._expected)
            await self._gate.check(Job.INGEST)
        except RuleNotFrozenError:
            return self._done(ResolveResult(manifest_id, Outcome.RULE_NOT_FROZEN))
        except WindowClosedError:
            return self._done(ResolveResult(manifest_id, Outcome.WINDOW_CLOSED))
        began = time.perf_counter()
        try:
            names = await self._store.names(tenant_id, manifest_id, self._rule)
        except Exception as exc:
            return self._done(ResolveResult(manifest_id, _refused(exc)))
        if names.resolved:
            try:
                done = await self._published(tenant_id, manifest_id, fingerprint, None)
            except Exception as exc:
                return self._done(ResolveResult(manifest_id, _refused(exc)))
            return self._done(ResolveResult(manifest_id, Outcome.ALREADY_RESOLVED, done))
        spellings = await asyncio.to_thread(
            lambda: tuple(keyed(s.name, s.first_record, s.payments) for s in names.spellings)
        )
        written: list[Written] = []
        for start in range(0, len(spellings), CHUNK):
            chunk = spellings[start : start + CHUNK]
            try:
                await self._gate.check(Job.INGEST)
                written.append(await self._write(tenant_id, manifest_id, chunk))
            except Exception as exc:
                return self._done(ResolveResult(manifest_id, _refused(exc), chunks=len(written)))
        expected = counts(spellings, names.absent_payments)
        try:
            await self._gate.check(Job.INGEST)
            published = await self._complete(tenant_id, manifest_id, fingerprint, expected)
        except Exception as exc:
            return self._done(ResolveResult(manifest_id, _refused(exc), chunks=len(written)))
        outcome = Outcome.RESOLVED if published else Outcome.ALREADY_RESOLVED
        return self._done(
            ResolveResult(
                manifest_id,
                outcome,
                expected,
                _total([w.keys for w in written]),
                _total([w.suppliers for w in written]),
                _total([w.aliases for w in written]),
                len(written),
                time.perf_counter() - began,
            )
        )

    async def backlog(self, tenant_id: UUID, limit: int = BACKLOG_DEFAULT) -> list[UUID]:
        """Verified versions of a tenant still waiting for resolution, oldest first.

        Args:
            tenant_id (UUID): The tenant.
            limit (int): At most this many, between 1 and 100.

        Returns:
            list[UUID]: Manifest ids, by first successful observation.

        Raises:
            ValueError: The limit is out of bounds.
        """
        if not 1 <= limit <= BACKLOG_MAX:
            raise ValueError("limit must be between 1 and 100")
        return await self._store.backlog(tenant_id, self._rule, limit)

    async def _write(
        self, tenant_id: UUID, manifest_id: UUID, chunk: Sequence[Spelling]
    ) -> Written:
        try:
            return await self._store.write(tenant_id, manifest_id, self._rule, chunk)
        except CommitUnknownError:
            # One fresh, complete check of what the chunk should have written; no replay.
            try:
                confirmed = await self._store.confirm(tenant_id, self._rule, chunk)
            except RuleMismatchError:
                raise
            except Exception:
                raise ReconcileFailedError from None
            if not confirmed:
                raise ReconcileFailedError from None
            return Written(None, None, None)

    async def _complete(
        self, tenant_id: UUID, manifest_id: UUID, fingerprint: str, expected: Counts
    ) -> bool:
        try:
            published = await self._store.complete(
                tenant_id, manifest_id, self._rule, fingerprint, expected
            )
        except CommitUnknownError:
            await self._published(tenant_id, manifest_id, fingerprint, expected)
            return True
        if not published:
            # Another run published first: its record must be the one this run would write.
            await self._published(tenant_id, manifest_id, fingerprint, expected)
        return published

    async def _published(
        self, tenant_id: UUID, manifest_id: UUID, fingerprint: str, expected: Counts | None
    ) -> Counts:
        # One fresh read of the committed record; missing or unreadable is never success.
        try:
            found = await self._store.completed(tenant_id, manifest_id, self._rule)
        except Exception as exc:
            logger.warning("suppliers.readback_failed error=%s", type(exc).__name__)
            raise ReconcileFailedError from None
        if found is None:
            raise ReconcileFailedError
        if found.fingerprint != fingerprint or (expected is not None and found.counts != expected):
            raise RuleMismatchError
        return found.counts

    @staticmethod
    def _done(result: ResolveResult) -> ResolveResult:
        # Counts and identifiers only: never a name, a key or a hash.
        c = result.counts
        logger.info(
            "suppliers.finished manifest=%s outcome=%s named=%s spellings=%s resolved=%s "
            "excluded=%s exact_only=%s attempt_keys=%s attempt_suppliers=%s "
            "attempt_aliases=%s chunks=%d ms=%s",
            result.manifest_id,
            result.outcome.value,
            "-" if c is None else c.named_payments,
            "-" if c is None else c.distinct_spellings,
            "-" if c is None else c.resolved_spellings,
            "-" if c is None else c.excluded_spellings,
            "-" if c is None else c.exact_only_spellings,
            "-" if result.keys_created is None else result.keys_created,
            "-" if result.suppliers_created is None else result.suppliers_created,
            "-" if result.aliases_created is None else result.aliases_created,
            result.chunks,
            "-" if result.seconds is None else round(result.seconds * 1000),
        )
        return result


def _refused(exc: Exception) -> Outcome:
    mapped = {
        VersionNotFoundError: Outcome.NOT_FOUND,
        VersionNotVerifiedError: Outcome.NOT_VERIFIED,
        TenantInactiveError: Outcome.TENANT_INACTIVE,
        WindowClosedError: Outcome.WINDOW_CLOSED,
        RuleMismatchError: Outcome.RULE_MISMATCH,
        ReconcileFailedError: Outcome.UNKNOWN,
    }
    if isinstance(exc, MaintenanceRequiredError):
        # Refused before its first write; the owner's maintenance of the stage clears it.
        logger.warning("suppliers.maintenance_required relations=%s", ",".join(exc.relations))
        return Outcome.MAINTENANCE_REQUIRED
    for kind, outcome in mapped.items():
        if isinstance(exc, kind):
            return outcome
    # Rolled back before commit; only the class name is logged.
    logger.warning("suppliers.failed error=%s", type(exc).__name__)
    return Outcome.FAILED
