"""Duplicate detection against real PostgreSQL, as the real worker login (SPA-09)."""

import asyncio
import dataclasses
import importlib.util
import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.adapters.councils.leeds import HEADER
from spa.app.duplicates import Detector, Evidence, Outcome, backlog
from spa.app.ingest import CommitUnknownError
from spa.app.ingest import Outcome as Staged
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.suppliers import Resolver
from spa.db import duplicates as store
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.source_scope import use_tenant
from spa.db.suppliers import PostgresSupplierStore
from spa.domain import duplicates as dup
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)
_DATE = HEADER.index("Payment Date")
_REF = HEADER.index("Transaction Number")


def line(n: int, name: str, amount: str, day: str, ref: str | None = None) -> list[str]:
    """One synthetic record: beneficiary, amount, payment date (dd/mm/yyyy), reference."""
    r = row(n, amount=amount, beneficiary=name)
    r[_DATE] = day
    r[_REF] = ref if ref is not None else f"T-{n:05d}"
    return r


async def published_month(
    env: Env, lines: Sequence[list[str]], period: date = SEPTEMBER, tenant: UUID = TENANT_A
) -> UUID:
    """Stage, normalize and resolve one month."""
    result = await env.ingestor(download(csv_bytes(lines))).run(tenant, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    assert (await env.normalizer().run(tenant, result.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(tenant, result.manifest_id)).ok
    return result.manifest_id


def detector(env: Env, caps: dup.Caps | None = None) -> Detector:
    return Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint(), caps)


async def stored(env: Env, run: UUID) -> tuple[list[tuple[Any, ...]], list[tuple[Any, ...]], Any]:
    """A run's stored pairs and credit rows by payment (name, date), and its counts."""
    pairs = await env.sql(
        "SELECT f.rule, e.supplier_name, e.payment_date, l.supplier_name, l.payment_date, "
        "f.reversal_status, f.disposition FROM spa.duplicate_flag f "
        "JOIN spa.payment e ON e.tenant_id = f.tenant_id AND e.id = f.earlier_payment_id "
        "JOIN spa.payment l ON l.tenant_id = f.tenant_id AND l.id = f.later_payment_id "
        "WHERE f.run_id = :r ORDER BY 1, 2, 3, 4, 5",
        r=run,
    )
    credits = await env.sql(
        "SELECT p.supplier_name, p.payment_date, v.status, c.payment_date AS credit_date "
        "FROM spa.duplicate_reversal v "
        "JOIN spa.payment p ON p.tenant_id = v.tenant_id AND p.id = v.payment_id "
        "LEFT JOIN spa.payment c ON c.tenant_id = v.tenant_id AND c.id = v.credit_payment_id "
        "WHERE v.run_id = :r ORDER BY 1, 2",
        r=run,
    )
    [counts] = await env.sql(
        "SELECT r.flags, r.suppressed, r.matched, r.reversal_rows, "
        "(SELECT count(*) FROM spa.duplicate_run_seal s "
        " WHERE s.tenant_id = r.tenant_id AND s.run_id = r.id) AS seals, "
        "(SELECT count(*) FROM spa.audit_event a "
        " WHERE a.action = 'duplicate.detected' AND a.object_id = r.id) AS audits "
        "FROM spa.duplicate_run r WHERE r.id = :r",
        r=run,
    )
    return [tuple(p) for p in pairs], [tuple(c) for c in credits], counts


async def flags(env: Env, run: UUID) -> list[Any]:
    return await env.sql(
        "SELECT rule, day_gap, amount, reversal_status, disposition, severity, gap_boundary "
        "FROM spa.duplicate_flag WHERE run_id = :r ORDER BY rule, day_gap",
        r=run,
    )


async def test_a_month_publishes_one_sealed_run_with_its_candidates_and_one_audit(
    env: Env,
) -> None:
    manifest = await published_month(
        env,
        [
            line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
            line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),  # rule 3, 3 days
            line(3, "Acme Widgetz Ltd", "800.00", "06/09/2026"),
            line(4, "Acme Widgets Ltd", "800.00", "09/09/2026"),  # rule 4, near alias
            line(5, "Small Things Ltd", "120.00", "03/09/2026"),
            line(6, "Small Things Ltd", "120.00", "03/09/2026"),  # under the floor
        ],
    )
    result = await detector(env).run(TENANT_A, manifest)
    assert result.outcome is Outcome.DETECTED, result
    assert result.run_id is not None
    assert result.complete is False  # neighbouring months are absent
    got = [tuple(f) for f in await flags(env, result.run_id)]
    assert [(g[0], g[1]) for g in got] == [
        ("NEAR_ALIAS_WINDOW", 3),
        ("SAME_SUPPLIER_WINDOW", 3),
    ]
    [run] = await env.sql(
        "SELECT slots, gap_slots, flags, below_floor_pairs, below_floor_amount "
        "FROM spa.duplicate_run WHERE id = :r",
        r=result.run_id,
    )
    assert run.slots == len(dup.scope(dup.POLICIES["leeds-spending"], SEPTEMBER))
    assert (run.flags, run.below_floor_pairs, str(run.below_floor_amount)) == (2, 1, "120.00")
    audits = await env.sql(
        "SELECT action FROM spa.audit_event WHERE object_id = :r", r=result.run_id
    )
    assert [a.action for a in audits] == ["duplicate.detected"]
    again = await detector(env).run(TENANT_A, manifest)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_DETECTED, result.run_id)
    current = await env.sql(
        "SELECT run_id FROM spa.duplicate_current_run WHERE manifest_id = :m", m=manifest
    )
    assert [c.run_id for c in current] == [result.run_id]


# --- Publication integrity: the seal (R56-I01), as the real worker ---


async def prepared(env: Env, manifest: UUID) -> Evidence:
    evidence = await detector(env).prepare(TENANT_A, manifest, dup.fingerprint())
    assert isinstance(evidence, Evidence), evidence
    return evidence


async def two_pairs(env: Env) -> UUID:
    return await published_month(
        env,
        [
            line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
            line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
            line(3, "Acme Widgets Ltd", "-1250.00", "06/09/2026"),
            line(4, "Beta Gadgets Ltd", "900.00", "03/09/2026"),
            line(5, "Beta Gadgets Ltd", "900.00", "04/09/2026"),
        ],
    )


async def refusal(env: Env, work: Callable[[AsyncConnection], Awaitable[object]]) -> str:
    with pytest.raises(DBAPIError) as caught:
        async with env.worker_transaction() as worker:
            await work(worker)
    return str(caught.value.orig)


def forged(evidence: Evidence, **changes: Any) -> Evidence:
    return dataclasses.replace(evidence, run_id=uuid4(), **changes)


async def test_no_row_of_any_kind_joins_a_sealed_run_empty_or_not(env: Env) -> None:
    manifest = await two_pairs(env)
    sealed = await prepared(env, manifest)
    assert sealed.detection.flags and sealed.detection.reversals
    flag = sealed.detection.flags[0]
    # A target payment with no reversal row of its own (no credit for the 900.00 pair).
    no_credit = next(f.later for f in sealed.detection.flags if f.later.amount == Decimal("900.00"))
    none = dataclasses.replace(sealed.detection, flags=[], reversals=[])
    late_flag = dataclasses.replace(
        sealed,
        slots=(),
        detection=dataclasses.replace(none, flags=[dataclasses.replace(flag, pair_key="0" * 64)]),
    )
    late_reversal = dataclasses.replace(
        sealed,
        slots=(),
        detection=dataclasses.replace(
            sealed.detection,
            flags=[],
            reversals=[dataclasses.replace(sealed.detection.reversals[0], payment=no_credit)],
        ),
    )
    late_slot = dataclasses.replace(
        sealed,
        slots=(dup.Slot(date(2030, 1, 1), dup.SlotState.ABSENT),),
        detection=dataclasses.replace(sealed.detection, flags=[], reversals=[]),
    )
    # Within the publishing transaction: rows after its own seal are refused.
    message = await refusal(env, lambda w: _publish_then(w, sealed, late_slot))
    assert "sealed" in message
    async with env.worker_transaction() as worker:
        await store.insert_run(worker, TENANT_A, sealed)
        await store.insert_evidence(worker, TENANT_A, sealed)
        await store.seal(worker, TENANT_A, sealed)
    for late in (late_flag, late_reversal, late_slot):

        async def insert(w: AsyncConnection, e: Evidence = late) -> None:
            await store.insert_evidence(w, TENANT_A, e)

        message = await refusal(env, insert)
        assert "sealed" in message, message


async def _publish_then(worker: AsyncConnection, evidence: Evidence, late: Evidence) -> None:
    await store.insert_run(worker, TENANT_A, evidence)
    await store.insert_evidence(worker, TENANT_A, evidence)
    await store.seal(worker, TENANT_A, evidence)
    await store.insert_evidence(worker, TENANT_A, dataclasses.replace(late, run_id=evidence.run_id))


async def test_a_run_never_commits_unsealed_even_empty_or_forced_immediate(env: Env) -> None:
    manifest = await published_month(env, [line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026")])
    evidence = await prepared(env, manifest)
    assert not evidence.detection.flags  # an empty run
    message = await refusal(env, lambda w: store.insert_run(w, TENANT_A, evidence))
    assert "commits only with its seal" in message

    async def immediate(worker: AsyncConnection) -> None:
        await worker.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await store.insert_run(worker, TENANT_A, evidence)
        await store.insert_evidence(worker, TENANT_A, evidence)
        await store.seal(worker, TENANT_A, evidence)

    assert "commits only with its seal" in await refusal(env, immediate)
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []


async def test_a_premature_or_forged_seal_is_refused(env: Env) -> None:
    manifest = await two_pairs(env)
    evidence = await prepared(env, manifest)

    async def early(worker: AsyncConnection) -> None:
        # The slots, then the seal before any flag or reversal row.
        await store.insert_run(worker, TENANT_A, evidence)
        none = dataclasses.replace(evidence.detection, flags=[], reversals=[])
        await store.insert_evidence(worker, TENANT_A, dataclasses.replace(evidence, detection=none))
        await store.seal(worker, TENANT_A, evidence)

    assert "counts don't match" in await refusal(env, early)
    wrong = dataclasses.replace(evidence, evidence_digest="f" * 64)
    assert "evidence digest" in await refusal(env, lambda w: _publish(w, wrong))
    counts_ = list(evidence.counts)
    counts_[dup.COUNTS.index("below_floor_pairs")] = 7  # an application count, forged
    assert "evidence digest" in await refusal(
        env, lambda w: _publish(w, dataclasses.replace(evidence, counts=tuple(counts_)))
    )
    snapshot = dataclasses.replace(evidence, snapshot_digest="e" * 64)
    assert "snapshot digest" in await refusal(env, lambda w: _publish(w, snapshot))
    stale = list(evidence.slots)
    stale[0] = dup.Slot(stale[0].period, dup.SlotState.PENDING, uuid4())
    message = await refusal(
        env, lambda w: _publish(w, dataclasses.replace(evidence, slots=tuple(stale)))
    )
    assert "not present" in message or "snapshot" in message or "foreign key" in message
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []


async def _publish(worker: AsyncConnection, evidence: Evidence) -> None:
    await store.insert_run(worker, TENANT_A, evidence)
    await store.insert_evidence(worker, TENANT_A, evidence)
    await store.seal(worker, TENANT_A, evidence)


async def test_a_concurrent_writer_cant_add_to_an_unsealed_or_a_sealed_run(env: Env) -> None:
    manifest = await two_pairs(env)
    evidence = await prepared(env, manifest)
    other = dataclasses.replace(
        evidence,
        slots=(dup.Slot(date(2030, 1, 1), dup.SlotState.ABSENT),),
        detection=dataclasses.replace(evidence.detection, flags=[], reversals=[]),
    )
    async with env.worker_transaction() as publisher:
        await _publish(publisher, evidence)
        # Not yet committed: invisible to another transaction, so its rows have no run.
        message = await refusal(env, lambda w: store.insert_evidence(w, TENANT_A, other))
        assert "foreign key" in message
    message = await refusal(env, lambda w: store.insert_evidence(w, TENANT_A, other))
    assert "sealed" in message


async def test_an_audit_failure_publishes_nothing_and_a_rerun_publishes(env: Env) -> None:
    manifest = await two_pairs(env)
    await env.fail_audit("duplicate.detected")
    assert (await detector(env).run(TENANT_A, manifest)).outcome is Outcome.FAILED
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []
    await env.sql("DROP TRIGGER it_fail_audit ON spa.audit_event")
    assert (await detector(env).run(TENANT_A, manifest)).outcome is Outcome.DETECTED


async def test_flag_and_reversal_rows_must_match_their_payments(env: Env) -> None:
    manifest = await two_pairs(env)
    evidence = await prepared(env, manifest)
    flag = evidence.detection.flags[0]
    other = evidence.detection.flags[1]
    bad_flags = [
        dataclasses.replace(flag, day_gap=flag.day_gap + 1),
        dataclasses.replace(flag, later=dataclasses.replace(flag.later, amount=Decimal("1.00"))),
        dataclasses.replace(
            flag, earlier=dataclasses.replace(flag.earlier, supplier=other.earlier.supplier)
        ),
        dataclasses.replace(flag, pair_key="a" * 64),
        dataclasses.replace(flag, expense_relation="DIFFERENT"),
        dataclasses.replace(flag, reference_relation="EQUAL"),
        dataclasses.replace(flag, rule=dup.Rule.SAME_SUPPLIER_REFERENCE),
    ]
    for bad in bad_flags:
        ev = forged(
            evidence, detection=dataclasses.replace(evidence.detection, flags=[bad], reversals=[])
        )

        async def publish(w: AsyncConnection, e: Evidence = ev) -> None:
            await _publish(w, e)

        message = await refusal(env, publish)
        assert "doesn't match its payments" in message or "violates check" in message, bad
    rev = evidence.detection.reversals[0]
    bad_reversal = dataclasses.replace(
        rev, status=dup.Reversal.MATCHED, strong=1, possible=0, credit_id=other.later.id
    )  # a positive, not its credit
    ev = forged(
        evidence,
        detection=dataclasses.replace(evidence.detection, flags=[], reversals=[bad_reversal]),
    )
    assert "doesn't match its payments" in await refusal(env, lambda w: _publish(w, ev))
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []


async def test_every_duplicate_table_is_immutable_and_the_app_role_has_no_access(env: Env) -> None:
    manifest = await two_pairs(env)
    assert (await detector(env).run(TENANT_A, manifest)).ok
    for table in (
        "duplicate_run",
        "duplicate_run_slot",
        "duplicate_flag",
        "duplicate_reversal",
        "duplicate_run_seal",
    ):
        with pytest.raises(DBAPIError):
            await env.sql(f"DELETE FROM spa.{table}")
    grants = await env.sql(
        "SELECT table_name FROM information_schema.role_table_grants "
        "WHERE grantee = 'spa_app' AND table_name LIKE 'duplicate%'"
    )
    assert grants == []


# --- Currency, concurrency and the calendar (R54-M02/M04, R55-C04) ---

AUGUST = date(2026, 8, 1)


async def current_run(env: Env, manifest: UUID) -> list[UUID]:
    rows = await env.sql(
        "SELECT run_id FROM spa.duplicate_current_run WHERE manifest_id = :m", m=manifest
    )
    return [r.run_id for r in rows]


async def test_the_cross_month_pair_is_found_once_by_its_later_payments_month(env: Env) -> None:
    august = await published_month(
        env, [line(1, "Acme Widgets Ltd", "1250.00", "31/08/2026")], period=AUGUST
    )
    september = await published_month(env, [line(1, "Acme Widgets Ltd", "1250.00", "01/09/2026")])
    aug = await detector(env).run(TENANT_A, august)
    sep = await detector(env).run(TENANT_A, september)
    assert aug.ok and sep.ok
    assert aug.flags == 0  # its payment is the earlier end: owned by September
    assert sep.run_id is not None
    [flag] = await flags(env, sep.run_id)
    assert (flag.rule, flag.day_gap) == ("SAME_SUPPLIER_WINDOW", 1)


async def test_a_misaligned_earlier_payment_published_later_is_found_by_the_right_owner(
    env: Env,
) -> None:
    # September's file holds a payment dated 31 July; August's holds 1 August: August owns it.
    august = await published_month(
        env, [line(1, "Acme Widgets Ltd", "1250.00", "01/08/2026")], period=AUGUST
    )
    await published_month(env, [line(1, "Acme Widgets Ltd", "1250.00", "31/07/2026")])
    result = await detector(env).run(TENANT_A, august)
    assert result.ok and result.run_id is not None
    [flag] = await flags(env, result.run_id)
    assert flag.day_gap == 1


async def test_a_new_version_in_scope_makes_the_run_stale_and_redetection_replaces_it(
    env: Env,
) -> None:
    september = await two_pairs(env)
    first = await detector(env).run(TENANT_A, september)
    assert await current_run(env, september) == [first.run_id]
    await published_month(
        env, [line(1, "Acme Widgets Ltd", "1250.00", "30/08/2026")], period=AUGUST
    )
    assert await current_run(env, september) == []  # stale, never served as current
    second = await detector(env).run(TENANT_A, september)
    assert second.outcome is Outcome.DETECTED and second.run_id != first.run_id
    assert await current_run(env, september) == [second.run_id]
    kept = await env.sql("SELECT count(*) AS n FROM spa.duplicate_run")
    assert kept[0].n == 2  # history is immutable and kept


async def test_a_gap_month_resolving_after_publication_makes_the_run_stale(env: Env) -> None:
    september = await two_pairs(env)
    result = await env.ingestor(
        download(csv_bytes([line(1, "Acme Widgets Ltd", "1250.00", "30/08/2026")]))
    ).run(TENANT_A, AUGUST)
    assert result.manifest_id is not None
    assert (await env.normalizer().run(TENANT_A, result.manifest_id)).ok  # unresolved: a gap
    run = await detector(env).run(TENANT_A, september)
    assert run.ok and run.complete is False
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(TENANT_A, result.manifest_id)).ok
    assert await current_run(env, september) == []
    again = await detector(env).run(TENANT_A, september)
    assert again.outcome is Outcome.DETECTED and again.run_id != run.run_id


async def test_a_to_b_to_a_reuses_the_historical_run_for_a(env: Env) -> None:
    lines_a = [
        line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "03/09/2026"),
    ]
    a = await published_month(env, lines_a)
    run_a = await detector(env).run(TENANT_A, a)
    b = await published_month(env, [line(1, "Beta Gadgets Ltd", "900.00", "02/09/2026")])
    assert await current_run(env, a) == []
    assert (await detector(env).run(TENANT_A, b)).ok
    back = await env.ingestor(download(csv_bytes(lines_a))).run(TENANT_A, SEPTEMBER)
    assert back.outcome is Staged.SAME_VERSION
    assert await current_run(env, a) == [run_a.run_id]
    assert await current_run(env, b) == []
    again = await detector(env).run(TENANT_A, a)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_DETECTED, run_a.run_id)


async def test_a_version_change_before_publication_is_stale_pins_and_writes_nothing(
    env: Env,
) -> None:
    september = await two_pairs(env)
    store_ = PostgresDuplicateStore(env.worker)
    real = store_.keys

    async def meanwhile(tenant_id: UUID, suppliers: Sequence[UUID]) -> dict[UUID, str]:
        await published_month(env, [line(1, "Acme Widgets Ltd", "1250.00", "30/08/2026")],
                              period=AUGUST)  # fmt: skip
        return await real(tenant_id, suppliers)

    store_.keys = meanwhile  # type: ignore[method-assign]
    result = await Detector(store_, GATE, dup.fingerprint()).run(TENANT_A, september)
    assert result.outcome is Outcome.STALE_PINS
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []


async def test_two_detections_of_one_target_at_once_publish_once_with_one_audit(env: Env) -> None:
    september = await two_pairs(env)
    results = await asyncio.gather(
        detector(env).run(TENANT_A, september), detector(env).run(TENANT_A, september)
    )
    assert sorted(r.outcome.value for r in results) == ["ALREADY_DETECTED", "DETECTED"]
    assert results[0].run_id == results[1].run_id
    audits = await env.sql(
        "SELECT 1 FROM spa.audit_event WHERE action = 'duplicate.detected' AND object_id = :r",
        r=results[0].run_id,
    )
    assert len(audits) == 1


async def test_a_lost_commit_is_read_back_and_one_that_never_committed_is_unknown(
    env: Env,
) -> None:
    september = await two_pairs(env)
    store_ = PostgresDuplicateStore(env.worker)
    real = store_.publish

    async def lost(tenant_id: UUID, evidence: Evidence) -> float | None:
        await real(tenant_id, evidence)
        raise CommitUnknownError

    async def never(tenant_id: UUID, evidence: Evidence) -> float | None:
        raise CommitUnknownError

    store_.publish = never  # type: ignore[method-assign]
    assert (await Detector(store_, GATE, dup.fingerprint()).run(TENANT_A, september)).outcome is (
        Outcome.UNKNOWN
    )
    store_.publish = lost  # type: ignore[method-assign]
    result = await Detector(store_, GATE, dup.fingerprint()).run(TENANT_A, september)
    assert result.outcome is Outcome.DETECTED and result.run_id is not None


async def test_refusals_are_distinct_outcomes_and_write_nothing(env: Env) -> None:
    september = await two_pairs(env)
    assert (await detector(env, dup.Caps(flags=1)).run(TENANT_A, september)).outcome is (
        Outcome.CAPACITY_EXCEEDED
    )
    unfrozen = Detector(PostgresDuplicateStore(env.worker), GATE, "0" * 64)
    assert (await unfrozen.run(TENANT_A, september)).outcome is Outcome.RULE_NOT_FROZEN
    unsupported = Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint(), policies={})
    assert (await unsupported.run(TENANT_A, september)).outcome is Outcome.UNSUPPORTED_SOURCE
    assert (await detector(env).run(TENANT_A, uuid4())).outcome is Outcome.NOT_FOUND
    pending = await env.ingestor(
        download(csv_bytes([line(1, "Acme Widgets Ltd", "1.00", "02/08/2026")]))
    ).run(TENANT_A, AUGUST)
    assert pending.manifest_id is not None
    assert (await detector(env).run(TENANT_A, pending.manifest_id)).outcome is Outcome.NOT_READY
    assert await env.sql("SELECT 1 FROM spa.duplicate_run") == []


async def test_the_backlog_continues_past_refusals_and_reports_where_to_resume(env: Env) -> None:
    august = await published_month(
        env, [line(1, "Acme Widgets Ltd", "1250.00", "02/08/2026")], period=AUGUST
    )
    september = await two_pairs(env)
    store_ = PostgresDuplicateStore(env.worker)
    tight = Detector(store_, GATE, dup.fingerprint(), dup.Caps(flags=1))
    results, after = await backlog(tight, store_, TENANT_A, None, 10)
    assert [(r.manifest_id, r.outcome) for r in results] == [
        (august, Outcome.DETECTED),
        (september, Outcome.CAPACITY_EXCEEDED),
    ]
    assert after == date(2026, 10, 1)
    results, _ = await backlog(tight, store_, TENANT_A, after, 10)
    assert results == []  # moved past the permanent refusal by the operator's cursor


# --- Matched credits under full coverage (design §15.2) ---
# A credit is MATCHED only when every month that could hold a competitor is resolved:
# August to January for a September payment. The run counts pairs it suppresses and
# payments whose credit matched separately; neither implies the other.

OCTOBER = date(2026, 10, 1)


async def covered_september(
    env: Env, september: Sequence[list[str]], october: Sequence[list[str]] = ()
) -> UUID:
    """Publish September with every month its credits depend on resolved."""
    months = (AUGUST, OCTOBER, date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1))
    for i, period in enumerate(months):
        filler = line(90 + i, "Filler Services Ltd", f"{11 + i}.00", period.strftime("15/%m/%Y"))
        await published_month(env, [filler, *(october if period == OCTOBER else [])], period)
    return await published_month(env, september)


async def detected_once(env: Env, september: UUID) -> UUID:
    result = await detector(env).run(TENANT_A, september)
    assert result.outcome is Outcome.DETECTED and result.run_id is not None, result
    again = await detector(env).run(TENANT_A, september)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_DETECTED, result.run_id)
    return result.run_id


ACME, ACMEZ = "Acme Widgets Ltd", "Acme Widgetz Ltd"


def day(d: int, m: int = 9) -> date:
    return date(2026, m, d)


async def test_a_matched_credit_without_any_pair_publishes(env: Env) -> None:
    september = await covered_september(
        env, [line(1, ACME, "5000.00", "02/09/2026"), line(2, ACME, "-5000.00", "03/09/2026")]
    )
    pairs, credits, counts = await stored(env, await detected_once(env, september))
    assert pairs == []
    assert credits == [(ACME, day(2), "MATCHED", day(3))]
    assert tuple(counts) == (0, 0, 1, 1, 1, 1)


async def test_a_credit_matched_to_the_original_leaves_its_duplicate_a_candidate(
    env: Env,
) -> None:
    september = await covered_september(
        env,
        [
            line(1, ACME, "5000.00", "02/09/2026"),
            line(2, ACME, "5000.00", "03/09/2026"),
            line(3, ACME, "-5000.00", "02/09/2026"),  # before the copy: reverses only the original
        ],
    )
    pairs, credits, counts = await stored(env, await detected_once(env, september))
    assert pairs == [("SAME_SUPPLIER_WINDOW", ACME, day(2), ACME, day(3), "NONE", "CANDIDATE")]
    assert credits == [(ACME, day(2), "MATCHED", day(2))]
    assert tuple(counts) == (1, 0, 1, 1, 1, 1)


async def test_two_pairs_suppressed_through_one_matched_later_payment(env: Env) -> None:
    september = await covered_september(
        env,
        [
            line(1, ACME, "5000.00", "02/09/2026"),
            line(2, ACMEZ, "5000.00", "10/09/2026"),  # a near alias of the same name
            line(3, ACME, "5000.00", "16/09/2026"),
        ],
        # 18 days after the later copy and 32 after the first: it can reverse only the later.
        october=[line(1, ACME, "-5000.00", "04/10/2026")],
    )
    pairs, credits, counts = await stored(env, await detected_once(env, september))
    assert pairs == [
        ("NEAR_ALIAS_WINDOW", ACME, day(2), ACMEZ, day(10), "NONE", "CANDIDATE"),
        ("NEAR_ALIAS_WINDOW", ACMEZ, day(10), ACME, day(16), "MATCHED", "SUPPRESSED_REVERSAL"),
        ("SAME_SUPPLIER_WINDOW", ACME, day(2), ACME, day(16), "MATCHED", "SUPPRESSED_REVERSAL"),
    ]
    assert credits == [(ACME, day(16), "MATCHED", day(4, 10))]
    assert tuple(counts) == (3, 2, 1, 1, 1, 1)


# --- Adverse statistics on the write path (R54-M05, R56-I04) ---
# Statistics are taken while the tables are empty (dead rows or vacuumed) and kept, with
# autovacuum off. A publication must then succeed exactly under the ordinary limits, and the
# native foreign keys' probes and the guards' row checks, executed with forced custom and
# generic plans as their real roles, must read a bounded number of rows: never the tenant's
# payments once per inserted row (the R51-01 family). Tested PostgreSQL 16 behaviour.
#
# Statistics taken over dead rows only can make those probes match the tenant alone, so an
# unmaintained publication may exceed the statement limit. That state must either publish
# exactly (its lock hold recorded, not bounded) or fail safely: the statement timeout on the
# flag insert, and nothing published. After the operator's
# maintenance (VACUUM ANALYZE of detection's relations, as their owner, between loading and
# detection) the same data must publish exactly within the limits.

ADVERSE = ("payment", "supplier", "supplier_alias", "supplier_key", "duplicate_run",
           "duplicate_run_slot", "duplicate_flag", "duplicate_reversal")  # fmt: skip
PAIRS = 1_500  # rule-3 pairs in the target month
HISTORY = 3_000  # an earlier month's payments the checks must not scan per row
PROBED = ("payment", "supplier_alias", "supplier", "supplier_key")
MAINTAINED = (*ADVERSE, "duplicate_run_seal")  # the local runbook's list before detection


@asynccontextmanager
async def adverse_statistics(env: Env, vacuumed: bool) -> AsyncIterator[None]:
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        admin = await admin.execution_options(isolation_level="AUTOCOMMIT")
        for table in ADVERSE:
            await admin.exec_driver_sql(f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)")
            await admin.exec_driver_sql(f"{'VACUUM ' if vacuumed else ''}ANALYZE spa.{table}")
        try:
            yield
        finally:
            for table in ADVERSE:
                await admin.exec_driver_sql(f"ALTER TABLE spa.{table} RESET (autovacuum_enabled)")


def _migration() -> Any:
    path = Path(__file__).resolve().parents[3] / "src/spa/db/migrations/versions/0007_duplicates.py"
    spec = importlib.util.spec_from_file_location("spa_migration_0007", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _read(scan: dict[str, Any]) -> int:
    per_loop = scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0)
    return int(per_loop * scan["Actual Loops"])


async def _executed(env: Env, role: str, statement: str, types: str, args: str) -> dict[str, Any]:
    plans = {}
    for mode in ("force_custom_plan", "force_generic_plan"):
        async with connect(env.cluster, role, database=DATABASE) as connection, connection.begin():
            if role == "spa_worker":
                await use_tenant(connection, TENANT_A)
            await connection.exec_driver_sql(f"SET LOCAL plan_cache_mode = {mode}")
            await connection.exec_driver_sql(f"PREPARE probe {types} AS {statement}")
            [[explained]] = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) EXECUTE probe({args})"
            )
            await connection.rollback()
        document = explained if isinstance(explained, list) else json.loads(explained)
        plans[mode] = document[0]["Plan"]
    return plans


@pytest.mark.parametrize(
    ("vacuumed", "maintained"),
    [(True, False), (False, False), (False, True)],
    ids=["vacuumed_empty", "dead_rows_empty", "dead_rows_maintained"],
)
async def test_publication_writes_stay_bounded_on_stale_statistics(
    env: Env, vacuumed: bool, maintained: bool, record_property: Callable[[str, object], None]
) -> None:
    unmaintained = not vacuumed and not maintained
    async with adverse_statistics(env, vacuumed):
        await _bounded_writes(env, unmaintained=unmaintained, maintain=maintained,
                              record=record_property)  # fmt: skip


async def _published_rows(env: Env) -> list[int]:
    tables = ("duplicate_run", "duplicate_run_slot", "duplicate_run_seal", "duplicate_flag",
              "duplicate_reversal")  # fmt: skip
    counts = [
        (await env.sql(f"SELECT count(*) AS n FROM spa.{t} WHERE tenant_id = :t", t=TENANT_A))[0].n
        for t in tables
    ]
    audits = await env.sql("SELECT count(*) AS n FROM spa.audit_event WHERE action = :a",
                           a="duplicate.detected")  # fmt: skip
    return [*counts, audits[0].n]


async def _bounded_writes(
    env: Env, *, unmaintained: bool, maintain: bool, record: Callable[[str, object], None]
) -> None:
    history = [line(i + 1, f"History Supplier {i:05d} Ltd", "700.00", "10/08/2026")
               for i in range(HISTORY)]  # fmt: skip
    await published_month(env, history, period=AUGUST)
    target = []
    for i in range(PAIRS):
        name = f"Pair Supplier {i:05d} Ltd"
        target += [line(2 * i + 1, name, "900.00", "02/09/2026"),
                   line(2 * i + 2, name, "900.00", "03/09/2026")]  # fmt: skip
    target += [line(2 * PAIRS + i + 1, f"Pair Supplier {i:05d} Ltd", "-900.00", "05/09/2026")
               for i in range(200)]  # fmt: skip
    september = await published_month(env, target)
    [stats] = await env.sql(
        "SELECT reltuples FROM pg_class WHERE oid = 'spa.duplicate_flag'::regclass"
    )
    assert stats.reltuples <= 0  # still believed empty: the adverse case
    if maintain:  # the operator's maintenance, as the owner, before the dependent job
        async with connect(env.cluster, "spa_migrator", database=DATABASE) as owner:
            owner = await owner.execution_options(isolation_level="AUTOCOMMIT")
            for table in MAINTAINED:
                await owner.exec_driver_sql(f"VACUUM (ANALYZE, INDEX_CLEANUP ON) spa.{table}")
    before = await _published_rows(env)
    errors: list[tuple[str | None, str]] = []

    def seen(context: ExceptionContext) -> None:
        state = getattr(context.original_exception, "sqlstate", None)
        errors.append((state, " ".join((context.statement or "").split()[:3])))

    event.listen(env.worker.sync_engine, "handle_error", seen)
    try:
        # The real publication, ordinary limits (2 s statement and lock, 10 s transaction).
        result = await detector(env).run(TENANT_A, september)
    finally:
        event.remove(env.worker.sync_engine, "handle_error", seen)
    if unmaintained and result.outcome is Outcome.FAILED:
        # Only the known failure: the flag insert's statement timeout, nothing published.
        assert errors == [("57014", "INSERT INTO spa.duplicate_flag")], errors
        assert result.run_id is None
        assert await _published_rows(env) == before
        return
    assert errors == [], errors
    assert result.outcome is Outcome.DETECTED, result
    assert (result.flags, result.reversal_rows) == (PAIRS, 400)
    assert result.run_id is not None and result.lock_hold is not None
    if unmaintained:
        # A documented operational limitation: prove the exact sealed publication, and record
        # (not bound) its lock hold; timing and plan bounds belong to the maintained state.
        slots = len(dup.scope(dup.POLICIES["leeds-spending"], SEPTEMBER))
        after = await _published_rows(env)
        assert [a - b for a, b in zip(after, before, strict=True)] == [1, slots, 1, PAIRS, 400, 1]
        assert await env.sql(
            "SELECT 1 FROM spa.duplicate_run_seal WHERE tenant_id = :t AND run_id = :r",
            t=TENANT_A, r=result.run_id,
        )  # fmt: skip
        pairs, credits, counts = await stored(env, result.run_id)
        names = [f"Pair Supplier {i:05d} Ltd" for i in range(PAIRS)]
        assert pairs == [
            ("SAME_SUPPLIER_WINDOW", n, day(2), n, day(3), "CONTESTED", "CANDIDATE")
            if i < 200
            else ("SAME_SUPPLIER_WINDOW", n, day(2), n, day(3), "INCOMPLETE", "CANDIDATE")
            for i, n in enumerate(names)
        ]
        assert credits == sorted(
            (n, d, "CONTESTED", None) for n in names[:200] for d in (day(2), day(3))
        )
        assert tuple(counts) == (PAIRS, 0, 0, 400, 1, 1)  # one seal, its own one audit
        record("unmaintained_lock_hold_seconds", result.lock_hold)
        return
    assert result.lock_hold < 2.0, result.lock_hold
    run = result.run_id
    module = _migration()
    checks = {
        "flag guard": (module.FLAG_CHECK, "duplicate_flag f", "f"),
        "reversal guard": (module.REVERSAL_CHECK, "duplicate_reversal v", "v"),
    }
    for name, (check, table, alias_) in checks.items():
        statement = check.replace(
            f"FROM added {alias_}",
            f"FROM (SELECT * FROM spa.{table.split()[0]} "
            f"WHERE tenant_id = $1 AND run_id = $2) {alias_}",
        )
        for mode, plan in (
            await _executed(env, "spa_worker", statement, "(uuid, uuid)", f"'{TENANT_A}', '{run}'")
        ).items():
            rows = PAIRS if name == "flag guard" else 400
            for scan in (n for n in _nodes(plan) if n.get("Relation Name")):
                where = (name, mode, scan["Relation Name"], scan.get("Index Name"))
                # At most a few rows per checked row; never the tenant's history per row.
                assert _read(scan) <= 4 * rows + HISTORY, where
                if scan["Relation Name"] in (
                    "payment",
                    "supplier_alias",
                    "supplier",
                    "supplier_key",
                ):
                    assert scan["Node Type"] in ("Index Scan", "Index Only Scan"), where
                    assert (
                        scan["Actual Rows"] <= 1 and scan.get("Rows Removed by Filter", 0) == 0
                    ), where
    # The native foreign keys' checks, as the owner runs them: one full-key probe each.
    probes = {
        name: (
            f"SELECT 1 FROM ONLY spa.{name} x WHERE tenant_id OPERATOR(pg_catalog.=) $1 "
            "AND id OPERATOR(pg_catalog.=) $2 FOR KEY SHARE OF x",
            "(uuid, uuid)",
            f"{name}_pkey",
        )
        for name in ("payment", "supplier")
    }
    [flag] = await env.sql(
        "SELECT later_payment_id, later_supplier_id FROM spa.duplicate_flag "
        "WHERE run_id = :r LIMIT 1",
        r=run,
    )
    for name, (statement, types, index) in probes.items():
        key = flag.later_payment_id if name == "payment" else flag.later_supplier_id
        for mode, plan in (
            await _executed(env, "admin", statement, types, f"'{TENANT_A}', '{key}'")
        ).items():
            [scan] = [n for n in _nodes(plan) if n.get("Relation Name")]
            got = (scan["Index Name"], scan["Actual Loops"], scan["Actual Rows"])
            assert got == (index, 1, 1), (name, mode, scan)
