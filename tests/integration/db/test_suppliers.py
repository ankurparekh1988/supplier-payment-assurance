"""Supplier resolution against real PostgreSQL, as the real worker login (SPA-08)."""

import asyncio
import importlib.util
import json
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.app.ingest import CommitUnknownError, MaintenanceRequiredError, Outcome
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.suppliers import Outcome as Resolved
from spa.app.suppliers import Resolver, RuleMismatchError, Spelling, keyed
from spa.db.source_scope import use_tenant
from spa.db.suppliers import PostgresSupplierStore
from spa.domain.supplier_names import EXPECTED_FINGERPRINT, RULE_VERSION, fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import (
    AUGUST,
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.stats_env import adverse, assert_truncated
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)
RAISED = "P0001"
FK = "23503"
CHECK = "23514"


def resolver(env: Env, expected: str | None = None) -> Resolver:
    return Resolver(PostgresSupplierStore(env.worker), GATE, expected or fingerprint())


async def month(
    env: Env, names: Sequence[str], tenant: UUID = TENANT_A, period: date = SEPTEMBER
) -> UUID:
    """Stage and normalize one month whose records carry these beneficiaries, in order."""
    rows = [row(i + 1, beneficiary=name) for i, name in enumerate(names)]
    result = await env.ingestor(download(csv_bytes(rows))).run(tenant, period)
    assert result.outcome is Outcome.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    normalized = await env.normalizer().run(tenant, result.manifest_id)
    assert normalized.ok, normalized
    return result.manifest_id


async def view(env: Env, manifest_id: UUID) -> list[Any]:
    return await env.sql(
        "SELECT record_number, supplier_status, resolution_state, exclusion, supplier_id "
        "FROM spa.payment_supplier WHERE manifest_id = :m ORDER BY record_number",
        m=manifest_id,
    )


async def counts(env: Env) -> tuple[int, ...]:
    [row_] = await env.sql(
        "SELECT (SELECT count(*) FROM spa.supplier), (SELECT count(*) FROM spa.supplier_key), "
        "(SELECT count(*) FROM spa.supplier_alias), (SELECT count(*) FROM spa.supplier_resolution)"
    )
    return tuple(row_)


# --- The whole path and publication ---


async def test_a_month_resolves_into_name_groupings_and_publishes_once(env: Env) -> None:
    manifest = await month(
        env,
        ["Acme Ltd", "ACME LIMITED", "Acme LLP", "", "REDACTED", "Acme Ltd", "...", "Beta Plc"],
    )
    result = await resolver(env).run(TENANT_A, manifest)
    assert result.outcome is Resolved.RESOLVED, result
    c = result.counts
    assert c is not None
    # Named: 6 (blank and redacted are absent); spellings: 5, one ("...") excluded.
    assert (c.named_payments, c.absent_payments, c.distinct_spellings) == (6, 2, 5)
    assert (c.resolved_spellings, c.excluded_spellings, c.exact_only_spellings) == (4, 1, 0)
    assert (c.resolved_payments, c.excluded_payments) == (5, 1)
    assert await counts(env) == (3, 3, 5, 1)  # suppliers: acme ltd, acme llp, beta plc
    rows = await view(env, manifest)
    states = [(r.record_number, r.resolution_state, r.exclusion) for r in rows]
    assert states == [
        (1, "RESOLVED", None),
        (2, "RESOLVED", None),
        (3, "RESOLVED", None),
        (4, "NOT_APPLICABLE", None),
        (5, "NOT_APPLICABLE", None),
        (6, "RESOLVED", None),
        (7, "EXCLUDED", "NO_ALNUM"),
        (8, "RESOLVED", None),
    ]
    ids = {r.record_number: r.supplier_id for r in rows}
    assert ids[1] == ids[2] == ids[6] != ids[3]  # Ltd and Limited group; LLP stays apart
    assert ids[4] is ids[5] is ids[7] is None
    audits = await env.sql(
        "SELECT action, before_state, after_state FROM spa.audit_event WHERE object_id = :m "
        "AND action = 'supplier.resolved'",
        m=manifest,
    )
    assert [tuple(a) for a in audits] == [("supplier.resolved", "PENDING", "RESOLVED")]
    again = await resolver(env).run(TENANT_A, manifest)
    assert (again.outcome, again.counts) == (Resolved.ALREADY_RESOLVED, c)
    assert await counts(env) == (3, 3, 5, 1)
    assert (
        len(
            await env.sql(
                "SELECT 1 FROM spa.audit_event WHERE object_id = :m "
                "AND action = 'supplier.resolved'",
                m=manifest,
            )
        )
        == 1
    )


async def test_known_spellings_stay_pending_until_their_own_version_is_published(
    env: Env,
) -> None:
    august = await month(env, ["Acme Ltd", "Beta Plc"], period=AUGUST)
    assert (await resolver(env).run(TENANT_A, august)).ok
    september = await month(env, ["Acme Ltd", "Beta Plc"])
    # Every alias already exists, and a chunk is even committed: still PENDING.
    spellings = [keyed("Acme Ltd", 1, 1), keyed("Beta Plc", 2, 1)]
    await PostgresSupplierStore(env.worker).write(TENANT_A, september, RULE_VERSION, spellings)
    pending = await view(env, september)
    assert {(r.resolution_state, r.supplier_id) for r in pending} == {("PENDING", None)}
    assert (await resolver(env).run(TENANT_A, september)).outcome is Resolved.RESOLVED
    published = await view(env, september)
    assert {r.resolution_state for r in published} == {"RESOLVED"}
    assert {r.supplier_id for r in published} == {r.supplier_id for r in await view(env, august)}


@pytest.mark.parametrize(
    "records",
    [[], [["only", "three", "fields"], [""] * 15]],
    ids=["no_records", "every_record_rejected"],
)
async def test_a_verified_version_with_no_payments_at_all_publishes_zero_counts(
    env: Env, records: list[list[str]]
) -> None:
    staged = await env.ingestor(download(csv_bytes(records))).run(TENANT_A, SEPTEMBER)
    assert staged.manifest_id is not None
    normalized = await env.normalizer().run(TENANT_A, staged.manifest_id)
    assert (normalized.ok, normalized.rows_normalized) == (True, 0)
    result = await resolver(env).run(TENANT_A, staged.manifest_id)
    assert (result.outcome, result.chunks) == (Resolved.RESOLVED, 0)
    assert result.counts is not None and set(vars_(result.counts)) == {0}
    [coverage] = await env.sql(
        "SELECT resolved FROM spa.month_supplier_coverage WHERE manifest_id = :m",
        m=staged.manifest_id,
    )
    assert coverage.resolved is True
    again = await resolver(env).run(TENANT_A, staged.manifest_id)
    assert (again.outcome, again.counts) == (Resolved.ALREADY_RESOLVED, result.counts)


def vars_(counts: Any) -> list[int]:
    return [getattr(counts, name) for name in counts.__slots__]


async def test_a_superseded_version_and_its_return_show_only_their_own_resolution(
    env: Env,
) -> None:
    body_a = csv_bytes([row(1, beneficiary="Acme Ltd")])
    a = await month(env, ["Acme Ltd"])
    assert (await resolver(env).run(TENANT_A, a)).ok
    [resolved_a] = await view(env, a)
    b = await month(env, ["Beta Plc", "Acme Ltd"])  # supersedes A
    # A's payments leave the view; B's are PENDING, with no fallback to A's suppliers.
    assert await view(env, a) == []
    assert {(r.resolution_state, r.supplier_id) for r in await view(env, b)} == {("PENDING", None)}
    assert (await resolver(env).run(TENANT_A, b)).ok
    b_rows = await view(env, b)
    assert b_rows[1].supplier_id == resolved_a.supplier_id  # same spelling, same supplier
    back = await env.ingestor(download(body_a)).run(TENANT_A, SEPTEMBER)  # A -> B -> A
    assert back.outcome is Outcome.SAME_VERSION
    assert await view(env, b) == []
    [again] = await view(env, a)
    assert (again.resolution_state, again.supplier_id) == ("RESOLVED", resolved_a.supplier_id)
    [coverage] = await env.sql(
        "SELECT manifest_id, resolved FROM spa.month_supplier_coverage WHERE tenant_id = :t",
        t=TENANT_A,
    )
    assert (coverage.manifest_id, coverage.resolved) == (a, True)


async def test_a_version_without_named_payments_still_publishes_with_zero_counts(
    env: Env,
) -> None:
    absent = await month(env, ["", "REDACTED"])
    result = await resolver(env).run(TENANT_A, absent)
    assert result.outcome is Resolved.RESOLVED
    assert result.counts is not None
    assert (result.counts.named_payments, result.counts.absent_payments) == (0, 2)
    assert {r.resolution_state for r in await view(env, absent)} == {"NOT_APPLICABLE"}


async def test_the_same_spelling_in_two_tenants_is_two_suppliers(env: Env) -> None:
    a = await month(env, ["Acme Ltd"], tenant=TENANT_A)
    b = await month(env, ["Acme Ltd"], tenant=TENANT_B)
    assert (await resolver(env).run(TENANT_A, a)).ok
    assert (await resolver(env).run(TENANT_B, b)).ok
    [ra], [rb] = await view(env, a), await view(env, b)
    assert ra.supplier_id != rb.supplier_id
    assert len(await env.sql("SELECT 1 FROM spa.supplier")) == 2


# --- Refusals that write nothing ---


async def test_an_unverified_version_is_refused_and_nothing_is_written(env: Env) -> None:
    rows = [row(1, beneficiary="Acme Ltd")]
    staged = await env.ingestor(download(csv_bytes(rows))).run(TENANT_A, SEPTEMBER)
    assert staged.manifest_id is not None
    result = await resolver(env).run(TENANT_A, staged.manifest_id)
    assert result.outcome is Resolved.NOT_VERIFIED
    assert (await resolver(env).run(TENANT_A, uuid4())).outcome is Resolved.NOT_FOUND
    assert await counts(env) == (0, 0, 0, 0)


async def test_an_unfrozen_rule_writes_nothing(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd"])
    stale = Resolver(PostgresSupplierStore(env.worker), GATE, "0" * 64)
    assert (await stale.run(TENANT_A, manifest)).outcome is Resolved.RULE_NOT_FROZEN
    assert await counts(env) == (0, 0, 0, 0)


async def test_a_suspended_tenant_writes_nothing(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd"])
    await env.sql("UPDATE spa.tenant SET status = 'SUSPENDED' WHERE id = :t", t=TENANT_A)
    assert (await resolver(env).run(TENANT_A, manifest)).outcome is Resolved.TENANT_INACTIVE
    assert await counts(env) == (0, 0, 0, 0)


async def test_an_audit_failure_leaves_the_version_pending_and_a_rerun_publishes(
    env: Env,
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    await env.fail_audit("supplier.resolved")
    assert (await resolver(env).run(TENANT_A, manifest)).outcome is Resolved.FAILED
    assert [r.resolution_state for r in await view(env, manifest)] == ["PENDING"]
    assert (await counts(env))[3] == 0
    await env.sql("DROP TRIGGER it_fail_audit ON spa.audit_event")
    assert (await resolver(env).run(TENANT_A, manifest)).outcome is Resolved.RESOLVED


async def test_a_tenant_suspended_between_chunks_stops_and_a_rerun_completes(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("spa.app.suppliers.CHUNK", 1)
    manifest = await month(env, ["Acme Ltd", "Beta Plc"])
    store = PostgresSupplierStore(env.worker)
    real = store.write

    async def then_suspend(*args: Any) -> Any:
        written = await real(*args)
        await env.sql("UPDATE spa.tenant SET status = 'SUSPENDED' WHERE id = :t", t=TENANT_A)
        return written

    monkeypatch.setattr(store, "write", then_suspend)
    result = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert (result.outcome, result.chunks) == (Resolved.TENANT_INACTIVE, 1)
    assert await counts(env) == (1, 1, 1, 0)  # the first chunk stays; nothing published
    assert {r.resolution_state for r in await view(env, manifest)} == {"PENDING"}
    await env.sql("UPDATE spa.tenant SET status = 'ACTIVE' WHERE id = :t", t=TENANT_A)
    rerun = await resolver(env).run(TENANT_A, manifest)
    assert (rerun.outcome, rerun.keys_created) == (Resolved.RESOLVED, 1)
    assert await counts(env) == (2, 2, 2, 1)


# --- Lost commits: one reconciliation, never a replay ---


async def test_a_lost_chunk_commit_is_confirmed_against_everything_it_wrote(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = await month(env, ["Acme Ltd", "Beta Plc"])
    store = PostgresSupplierStore(env.worker)
    real = store.write

    async def lost(*args: Any) -> Any:
        await real(*args)  # committed, but the caller never hears
        raise CommitUnknownError

    monkeypatch.setattr(store, "write", lost)
    result = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert result.outcome is Resolved.RESOLVED
    assert result.aliases_created is None  # not invented after a lost commit


async def test_an_unconfirmed_chunk_stops_without_replaying(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    store = PostgresSupplierStore(env.worker)

    async def never(*args: Any) -> Any:
        raise CommitUnknownError  # nothing committed

    monkeypatch.setattr(store, "write", never)
    result = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert result.outcome is Resolved.UNKNOWN
    assert await counts(env) == (0, 0, 0, 0)


async def test_a_lost_completion_commit_is_read_back(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    store = PostgresSupplierStore(env.worker)
    real = store.complete

    async def lost(*args: Any) -> Any:
        await real(*args)
        raise CommitUnknownError

    monkeypatch.setattr(store, "complete", lost)
    assert (await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)).ok
    assert (await counts(env))[3] == 1


async def audits(env: Env, manifest: UUID) -> int:
    rows = await env.sql(
        "SELECT 1 FROM spa.audit_event WHERE object_id = :m AND action = 'supplier.resolved'",
        m=manifest,
    )
    return len(rows)


async def test_a_lost_completion_that_never_committed_or_cant_be_read_is_unknown(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    store = PostgresSupplierStore(env.worker)
    attempts = 0

    async def never(*args: Any) -> Any:
        nonlocal attempts
        attempts += 1
        raise CommitUnknownError  # nothing committed

    monkeypatch.setattr(store, "complete", never)
    result = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert (result.outcome, attempts) == (Resolved.UNKNOWN, 1)
    assert ((await counts(env))[3], await audits(env, manifest)) == (0, 0)

    async def unreadable(*args: Any) -> Any:
        raise ConnectionError

    monkeypatch.undo()  # complete() is real again, and from here the readback fails
    monkeypatch.setattr(store, "completed", unreadable)
    assert (await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)).ok
    # Published now: the no-op path must read it back, and can't.
    again = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert (again.outcome, again.ok) == (Resolved.UNKNOWN, False)
    assert await audits(env, manifest) == 1


async def test_a_duplicate_completion_reads_the_committed_winner_and_audits_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest = await month(env, ["Acme Ltd", "Acme Limited", "Beta Plc"])
    store = PostgresSupplierStore(env.worker)
    real, reads = store.complete, store.completed
    read_back = 0

    async def after_a_winner(*args: Any) -> Any:
        assert await real(*args) is True  # another run publishes first...
        return await real(*args)  # ...so this insert finds its record: False, no audit

    async def counted(*args: Any) -> Any:
        nonlocal read_back
        read_back += 1
        return await reads(*args)

    monkeypatch.setattr(store, "complete", after_a_winner)
    monkeypatch.setattr(store, "completed", counted)
    result = await Resolver(store, GATE, fingerprint()).run(TENANT_A, manifest)
    assert (result.outcome, read_back) == (Resolved.ALREADY_RESOLVED, 1)
    assert result.counts is not None and result.counts.distinct_spellings == 3
    assert (await counts(env), await audits(env, manifest)) == ((2, 2, 3, 1), 1)
    [stored] = await env.sql(
        "SELECT rule_fingerprint FROM spa.supplier_resolution WHERE manifest_id = :m",
        m=manifest,
    )
    assert stored.rule_fingerprint == EXPECTED_FINGERPRINT


async def test_a_chunk_reconciles_only_against_exactly_what_the_rule_computes(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd", "Beta Plc"])
    store = PostgresSupplierStore(env.worker)
    acme, beta = keyed("Acme Ltd", 1, 1), keyed("Beta Plc", 2, 1)
    await store.write(TENANT_A, manifest, RULE_VERSION, [acme])
    assert await store.confirm(TENANT_A, RULE_VERSION, [acme]) is True
    assert await store.confirm(TENANT_A, RULE_VERSION, [acme, beta]) is False  # partial
    assert acme.key is not None
    other_key = Spelling(acme.name, 1, 1, acme.mode, "n:other", None, False)
    placeholder = Spelling(acme.name, 1, 1, acme.mode, acme.key, None, True)
    for disagreeing in (other_key, placeholder):  # stored alias, then stored key, differ
        with pytest.raises(RuleMismatchError):
            await store.confirm(TENANT_A, RULE_VERSION, [disagreeing, beta])


# --- Concurrency ---


async def test_two_versions_creating_the_same_keys_at_once_share_one_supplier_each(
    env: Env,
) -> None:
    names = [f"Shared {i} Ltd" for i in range(40)]
    a = await month(env, names, period=AUGUST)
    b = await month(env, list(reversed(names)))
    first, second = await asyncio.gather(
        resolver(env).run(TENANT_A, a), resolver(env).run(TENANT_A, b)
    )
    assert first.ok and second.ok, (first, second)
    assert await counts(env) == (40, 40, 40, 2)
    assert (first.keys_created or 0) + (second.keys_created or 0) == 40


@pytest.mark.parametrize("holder_commits", [False, True], ids=["rolls_back", "commits"])
async def test_a_writer_waiting_on_an_uncommitted_key_follows_how_that_transaction_ends(
    env: Env, holder_commits: bool
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    acme = keyed("Acme Ltd", 1, 1)
    async with env.worker_transaction() as holder:
        # Another writer's key, supplier and alias for the same spelling, not committed.
        await holder.execute(
            text(
                "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key) "
                "VALUES (:t, 'name-norm/1', :k)"
            ),
            {"t": TENANT_A, "k": acme.key},
        )
        await holder.execute(
            text(
                "INSERT INTO spa.supplier (tenant_id, id, origin_rule_version, origin_key) "
                "VALUES (:t, :s, 'name-norm/1', :k)"
            ),
            {"t": TENANT_A, "s": uuid4(), "k": acme.key},
        )
        await holder.execute(
            text(
                "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, "
                "method, mode, first_manifest_id, first_record_number) VALUES (:t, "
                "'name-norm/1', 'Acme Ltd', :k, 'NEW_KEY', 'NORMALIZED', :m, 1)"
            ),
            {"t": TENANT_A, "k": acme.key, "m": manifest},
        )
        waiting = asyncio.create_task(resolver(env).run(TENANT_A, manifest))
        await env.a_lock_waiter()  # the resolver's key insert queues behind this one
        if not holder_commits:
            await holder.rollback()
    result = await asyncio.wait_for(waiting, 5)
    assert result.outcome is Resolved.RESOLVED, result
    # Rolled back: the waiter inserts the key itself. Committed: it joins the winner's.
    assert result.keys_created == (0 if holder_commits else 1)
    assert await counts(env) == (1, 1, 1, 1)
    [published] = await view(env, manifest)
    assert published.resolution_state == "RESOLVED"


async def test_the_same_version_resolved_twice_at_once_publishes_once(env: Env) -> None:
    manifest = await month(env, [f"Name {i}" for i in range(30)])
    results = await asyncio.gather(*(resolver(env).run(TENANT_A, manifest) for _ in range(2)))
    assert sorted(r.outcome.value for r in results) == ["ALREADY_RESOLVED", "RESOLVED"]
    audits = await env.sql(
        "SELECT 1 FROM spa.audit_event WHERE object_id = :m AND action = 'supplier.resolved'",
        m=manifest,
    )
    assert len(audits) == 1


async def test_a_prune_and_a_resolution_of_the_same_version_dont_wait_on_each_other(
    env: Env,
) -> None:
    manifest = await month(env, ["Acme Ltd"])
    # The pruner's lock on the manifest, held open while the whole resolution runs.
    async with env.worker_transaction() as pruner:
        await pruner.execute(
            text("SELECT 1 FROM spa.source_manifest WHERE id = :m FOR UPDATE"), {"m": manifest}
        )
        result = await asyncio.wait_for(resolver(env).run(TENANT_A, manifest), 5)
    assert result.outcome is Resolved.RESOLVED


# --- Database refusals, as the real worker ---


async def _refused(env: Env, statement: str, **params: Any) -> str:
    with pytest.raises(DBAPIError) as caught:
        await env.as_worker(statement, **params)
    return str(getattr(caught.value.orig, "sqlstate", ""))


async def test_an_alias_needs_a_named_payment_with_exactly_its_spelling(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd", ""])
    other = await month(env, ["Acme Ltd"], tenant=TENANT_B)
    key = text(
        "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key, exclusion) "
        "VALUES (:t, 'name-norm/1', 'n:acme ltd', 'PLACEHOLDER')"
    )
    alias = text(
        "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, method, "
        "mode, first_manifest_id, first_record_number) VALUES (:t, 'name-norm/1', :n, "
        "'n:acme ltd', 'NEW_KEY', 'NORMALIZED', :m, :r)"
    )
    forged = [
        ("Acme Ltd ", manifest, 1, RAISED),  # a different spelling
        ("Acme Ltd", manifest, 2, RAISED),  # a blank payment
        ("Acme Ltd", manifest, 9, FK),  # no such record
        ("Acme Ltd", other, 1, FK),  # another tenant's payment (invisible, so absent)
    ]
    for name, version, record, expected in forged:
        with pytest.raises(DBAPIError) as caught:
            async with env.worker_transaction() as worker:
                await worker.execute(key, {"t": TENANT_A})
                await worker.execute(alias, {"t": TENANT_A, "n": name, "m": version, "r": record})
        assert getattr(caught.value.orig, "sqlstate", None) == expected, (name, record)
    assert await counts(env) == (0, 0, 0, 0)


async def test_a_key_without_an_alias_and_a_supplier_without_its_key_never_commit(
    env: Env,
) -> None:
    assert (
        await _refused(
            env,
            "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key, exclusion) "
            "VALUES (:t, 'name-norm/1', 'n:orphan', 'PLACEHOLDER')",
            t=TENANT_A,
        )
        == RAISED
    )
    assert (
        await _refused(
            env,
            "INSERT INTO spa.supplier (tenant_id, id, origin_rule_version, origin_key) "
            "VALUES (:t, :s, 'name-norm/1', 'n:orphan')",
            t=TENANT_A,
            s=uuid4(),
        )
        == FK
    )
    assert await counts(env) == (0, 0, 0, 0)


async def test_a_key_needs_its_supplier_and_an_excluded_key_never_has_one(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd"])
    key = (
        "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key, exclusion) "
        "VALUES (:t, 'name-norm/1', 'n:acme ltd', :x)"
    )
    alias = (
        "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, method, "
        "mode, first_manifest_id, first_record_number) VALUES (:t, 'name-norm/1', 'Acme Ltd', "
        "'n:acme ltd', 'NEW_KEY', 'NORMALIZED', :m, 1)"
    )
    supplier = (
        "INSERT INTO spa.supplier (tenant_id, id, origin_rule_version, origin_key) "
        "VALUES (:t, :s, 'name-norm/1', 'n:acme ltd')"
    )
    # A resolving key with an alias but no supplier: refused at commit.
    with pytest.raises(DBAPIError) as caught:
        async with env.worker_transaction() as worker:
            await worker.execute(text(key), {"t": TENANT_A, "x": None})
            await worker.execute(text(alias), {"t": TENANT_A, "m": manifest})
    assert "with its supplier" in str(caught.value)
    # An excluded key given a supplier: refused at once.
    with pytest.raises(DBAPIError) as caught:
        async with env.worker_transaction() as worker:
            await worker.execute(text(key), {"t": TENANT_A, "x": "PLACEHOLDER"})
            await worker.execute(text(alias), {"t": TENANT_A, "m": manifest})
            await worker.execute(text(supplier), {"t": TENANT_A, "s": uuid4()})
    assert "excluded key has no supplier" in str(caught.value)
    assert await counts(env) == (0, 0, 0, 0)


async def test_completion_is_refused_for_unverified_versions_and_forged_counts(
    env: Env,
) -> None:
    staged = await env.ingestor(download(csv_bytes([row(1, beneficiary="")]))).run(TENANT_A, AUGUST)
    verified = await month(env, ["Acme Ltd", "Acme Ltd"])
    complete = (
        "INSERT INTO spa.supplier_resolution (tenant_id, manifest_id, rule_version, "
        "rule_fingerprint, named_payments, absent_payments, distinct_spellings, "
        "resolved_spellings, excluded_spellings, exact_only_spellings, resolved_payments, "
        "excluded_payments) VALUES (:t, :m, 'name-norm/1', :f, :n, :a, :d, :d, 0, 0, :n, 0)"
    )
    base: dict[str, Any] = {"t": TENANT_A, "f": EXPECTED_FINGERPRINT}
    # Unverified, even with nothing to resolve.
    assert await _refused(env, complete, m=staged.manifest_id, n=0, a=1, d=0, **base) == RAISED
    # Verified, but its named payments have no alias yet.
    assert await _refused(env, complete, m=verified, n=2, a=0, d=1, **base) == RAISED
    store = PostgresSupplierStore(env.worker)
    await store.write(TENANT_A, verified, RULE_VERSION, [keyed("Acme Ltd", 1, 2)])
    # Every alias present now, but the counts are forged (one payment, not two).
    assert await _refused(env, complete, m=verified, n=1, a=1, d=1, **base) == RAISED
    # The true counts, but a well-formed fingerprint that isn't name-norm/1's frozen one.
    forged = {**base, "f": "a" * 64}
    assert await _refused(env, complete, m=verified, n=2, a=0, d=1, **forged) == CHECK
    await env.as_worker(complete, m=verified, n=2, a=0, d=1, **base)  # the true record passes


async def test_every_supplier_table_is_immutable(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd"])
    assert (await resolver(env).run(TENANT_A, manifest)).ok
    for table in ("supplier", "supplier_key", "supplier_alias", "supplier_resolution"):
        # The worker holds no UPDATE or DELETE grant at all...
        assert await _refused(env, f"DELETE FROM spa.{table}") == "42501"
        assert await _refused(env, f"UPDATE spa.{table} SET tenant_id = tenant_id") == "42501"
        # ...and even the owner's changes are refused by trigger.
        for change in (f"DELETE FROM spa.{table}", f"UPDATE spa.{table} SET tenant_id = tenant_id",
                       f"TRUNCATE spa.{table} CASCADE"):  # fmt: skip
            with pytest.raises(DBAPIError) as caught:
                await env.sql(change)
            assert "is immutable" in str(caught.value)


async def test_the_view_states_its_version_scoped_access_contract(env: Env) -> None:
    # Owner contract (R49): one tenant and one pinned manifest per read, never a whole tenant.
    [(comment,)] = await env.sql("SELECT obj_description('spa.payment_supplier'::regclass)")
    assert "one pinned current manifest" in comment
    assert "Not for unbounded whole-tenant reads" in comment


async def test_an_open_resolution_write_never_blocks_the_pruner_lock(env: Env) -> None:
    manifest = await month(env, ["Acme Ltd"])
    spelling = keyed("Acme Ltd", 1, 1)
    # A chunk's writes, left uncommitted: its foreign keys lock the payment row, not the
    # manifest, so the pruner's FOR UPDATE on the manifest is granted at once.
    async with env.worker_transaction() as writer:
        await writer.execute(
            text(
                "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key, exclusion) "
                "VALUES (:t, 'name-norm/1', :k, 'PLACEHOLDER')"
            ),
            {"t": TENANT_A, "k": spelling.key},
        )
        await writer.execute(
            text(
                "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, "
                "method, mode, first_manifest_id, first_record_number) VALUES (:t, "
                "'name-norm/1', 'Acme Ltd', :k, 'NEW_KEY', 'NORMALIZED', :m, 1)"
            ),
            {"t": TENANT_A, "k": spelling.key, "m": manifest},
        )
        async with env.worker_transaction() as pruner:
            locked = await pruner.execute(
                text("SELECT 1 FROM spa.source_manifest WHERE id = :m FOR UPDATE NOWAIT"),
                {"m": manifest},
            )
            assert locked.scalar_one() == 1
        await writer.rollback()


# --- Plans under adverse statistics (R42-C05, R50-02) ---
#
# Statistics that say "empty" (as after a migration, or after rows were deleted), then real
# rows. Each lookup is planned by the role that really runs it: a native foreign-key check
# runs as the referenced table's owner, outside row-level security; the deferred checks and
# the completion recount are invoker functions, so they run as the worker under its tenant.
# Each is executed (EXPLAIN ANALYZE) with a forced custom and a forced generic plan. This is
# tested PostgreSQL 16 behaviour, not a planner guarantee.

PLAN_MODES = ("force_custom_plan", "force_generic_plan")
PROBE_ROWS = 3_000
VIEW_ROWS = 2_000
EARLIER_ROWS = 200  # the tenant's earlier month, which a pinned read must not probe

PROBES = {
    # The alias -> key foreign key's check (as the owner).
    "supplier_key": (
        "SELECT 1 FROM ONLY spa.supplier_key x WHERE tenant_id OPERATOR(pg_catalog.=) $1 "
        "AND rule_version OPERATOR(pg_catalog.=) $2 AND name_key OPERATOR(pg_catalog.=) $3 "
        "FOR KEY SHARE OF x",
        "(uuid, text, text)",
        "supplier_key_pkey",
        "admin",
    ),
    # The alias -> payment foreign key's check (payment's own keys, from SPA-07).
    "payment": (
        "SELECT 1 FROM ONLY spa.payment x WHERE tenant_id OPERATOR(pg_catalog.=) $1 "
        "AND manifest_id OPERATOR(pg_catalog.=) $2 "
        "AND record_number OPERATOR(pg_catalog.=) $3 FOR KEY SHARE OF x",
        "(uuid, uuid, integer)",
        "payment_tenant_id_manifest_id_record_number_key",
        "admin",
    ),
    # The deferred key-needs-supplier check (as the worker).
    "supplier": (
        "SELECT 1 FROM spa.supplier s WHERE s.tenant_id = $1 AND s.origin_rule_version = $2 "
        "AND s.origin_key = $3",
        "(uuid, text, text)",
        "supplier_tenant_id_origin_rule_version_origin_key_key",
        "spa_worker",
    ),
    # The deferred key-needs-alias check (as the worker).
    "supplier_alias": (
        "SELECT 1 FROM spa.supplier_alias a WHERE a.tenant_id = $1 AND a.rule_version = $2 "
        "AND a.name_key = $3",
        "(uuid, text, text)",
        "supplier_alias_key",
        "spa_worker",
    ),
}


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


def _scans(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [n for n in _nodes(plan) if n.get("Relation Name")]


def _read(scan: dict[str, Any]) -> int:
    # Rows a scan node produced or threw away, over all its loops (EXPLAIN gives per loop).
    per_loop = scan["Actual Rows"] + scan.get("Rows Removed by Filter", 0)
    return int(per_loop * scan["Actual Loops"])


async def _executed(
    env: Env, role: str, statement: str, types: str, args: str
) -> dict[str, dict[str, Any]]:
    """The executed plan of a prepared statement under each plan mode (rolled back)."""
    plans = {}
    for mode in PLAN_MODES:
        async with (
            connect(env.cluster, role, database=DATABASE) as connection,
            connection.begin(),
        ):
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


ADVERSE_TABLES = ("supplier_key", "supplier", "supplier_alias", "payment")


@asynccontextmanager
async def _adverse_statistics(env: Env, vacuumed: bool) -> AsyncIterator[None]:
    # Statistics taken now, while the tables are empty, and kept: autovacuum is off for
    # these tables until the test ends, so nothing refreshes them mid-test.
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        admin = await admin.execution_options(isolation_level="AUTOCOMMIT")
        for table in ADVERSE_TABLES:
            await admin.exec_driver_sql(f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)")
            await admin.exec_driver_sql(f"{'VACUUM ' if vacuumed else ''}ANALYZE spa.{table}")
        if vacuumed:
            await assert_truncated(env, *ADVERSE_TABLES)
        try:
            yield
        finally:
            for table in ADVERSE_TABLES:
                await admin.exec_driver_sql(f"ALTER TABLE spa.{table} RESET (autovacuum_enabled)")


@pytest.mark.parametrize("vacuumed", [True, False], ids=["vacuumed_empty", "dead_rows_empty"])
async def test_key_and_alias_lookups_probe_their_full_key_even_when_statistics_say_empty(
    env: Env, vacuumed: bool
) -> None:
    async with _adverse_statistics(env, vacuumed):
        await _probe_full_keys(env, vacuumed)


async def _probe_full_keys(env: Env, vacuumed: bool) -> None:
    names = [f"Probe Supplier {i:05d} Ltd" for i in range(PROBE_ROWS)]
    manifest = await month(env, names)
    store = PostgresSupplierStore(env.worker)
    spellings = [keyed(n, i + 1, 1) for i, n in enumerate(names)]
    if not vacuumed:
        await _refused_on_dead_rows(env, store, manifest, spellings)
        return
    await store.write(TENANT_A, manifest, RULE_VERSION, spellings)
    [stats] = await env.sql(
        "SELECT reltuples FROM pg_class WHERE oid = 'spa.supplier_key'::regclass"
    )
    assert stats.reltuples <= 0  # still believed empty: the adverse case
    for table, (statement, types, index, role) in PROBES.items():
        if table == "payment":
            args = f"'{TENANT_A}', '{manifest}', 1500"
        else:
            args = f"'{TENANT_A}', 'name-norm/1', 'n:probe supplier 01500 ltd'"
        for mode, plan in (await _executed(env, role, statement, types, args)).items():
            [scan] = _scans(plan)
            where = (table, mode, scan)
            assert scan["Node Type"] in ("Index Scan", "Index Only Scan"), where
            assert scan["Index Name"] == index, where
            # One probe, one row, nothing read and thrown away, a handful of pages.
            assert (scan["Actual Loops"], scan["Actual Rows"]) == (1, 1), where
            assert scan.get("Rows Removed by Filter", 0) == 0, where
            assert scan.get("Rows Removed by Index Recheck", 0) == 0, where
            assert scan["Shared Hit Blocks"] + scan["Shared Read Blocks"] <= 10, where


SUPPLIER_TABLES = ("supplier_key", "supplier", "supplier_alias")


async def _refused_on_dead_rows(
    env: Env, store: PostgresSupplierStore, manifest: UUID, spellings: list[Spelling]
) -> None:
    # The months loaded with sound statistics (an earlier stage); then the supplier tables
    # are left holding only dead rows and analyzed. The write refuses before its first
    # statement instead of planning on them, and writes nothing.
    await store.write(TENANT_A, manifest, RULE_VERSION, spellings)
    await adverse(env, *SUPPLIER_TABLES)
    with pytest.raises(MaintenanceRequiredError) as refused:
        await store.write(TENANT_A, manifest, RULE_VERSION, spellings)
    assert refused.value.relations == tuple(sorted(SUPPLIER_TABLES))
    for table in SUPPLIER_TABLES:
        assert await env.sql(f"SELECT 1 FROM spa.{table} LIMIT 1") == []


def _migration() -> Any:
    path = Path(__file__).resolve().parents[3] / "src/spa/db/migrations/versions/0006_suppliers.py"
    spec = importlib.util.spec_from_file_location("spa_migration_0006", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("vacuumed", [True, False], ids=["vacuumed_empty", "dead_rows_empty"])
async def test_the_completion_recount_and_a_pinned_view_read_stay_bounded_on_stale_statistics(
    env: Env, vacuumed: bool
) -> None:
    # The state the W3 build hit: statistics say the version has about one payment and the
    # alias table is empty, while thousands of each are there. Bounds are on rows read, not
    # time: a stale plan may read the tenant's payments once, never once per row. As joins,
    # the view's supplier lookups read the tenant's rows per payment here (R50).
    async with _adverse_statistics(env, vacuumed):
        await _recount_and_view_stay_bounded(env, vacuumed)


async def _recount_and_view_stay_bounded(env: Env, vacuumed: bool) -> None:
    earlier_names = [f"Earlier Supplier {i:05d} Ltd" for i in range(EARLIER_ROWS)]
    earlier = await month(env, earlier_names, period=AUGUST)
    names = [f"Recount Supplier {i:05d} Ltd" for i in range(VIEW_ROWS)]
    manifest = await month(env, names)
    store = PostgresSupplierStore(env.worker)
    spellings = [keyed(n, i + 1, 1) for i, n in enumerate(names)]
    if not vacuumed:
        await _refused_on_dead_rows(env, store, manifest, spellings)
        return
    await store.write(TENANT_A, manifest, RULE_VERSION, spellings)
    assert earlier != manifest
    recount = _migration().COMPLETION_COUNTS.format(t="$1", m="$2", r="$3")
    args = f"'{TENANT_A}', '{manifest}', 'name-norm/1'"
    # A stale plan may scan the whole payment table once (both months), never per row.
    tenant_rows = {
        "payment": VIEW_ROWS + EARLIER_ROWS,
        "supplier_alias": VIEW_ROWS,
        "supplier_key": VIEW_ROWS,
    }
    for mode, plan in (
        await _executed(env, "spa_worker", recount, "(uuid, uuid, text)", args)
    ).items():
        assert all(n["Node Type"] != "Nested Loop" for n in _nodes(plan)), (mode, plan)
        for scan in _scans(plan):
            # Each relation is read once, and only the rows the recount needs.
            where = (mode, scan["Relation Name"], scan)
            assert scan["Actual Loops"] == 1, where
            assert _read(scan) <= tenant_rows[scan["Relation Name"]], where
    # The view, read as its contract says (one tenant, one pinned version), once published.
    assert (await resolver(env).run(TENANT_A, manifest)).outcome is Resolved.RESOLVED
    pinned = (
        "SELECT payment_id, resolution_state, supplier_id FROM spa.payment_supplier "
        "WHERE tenant_id = $1 AND manifest_id = $2"
    )
    for mode, plan in (
        await _executed(env, "spa_worker", pinned, "(uuid, uuid)", f"'{TENANT_A}', '{manifest}'")
    ).items():
        assert plan["Actual Rows"] == VIEW_ROWS, (mode, plan)
        for scan in _scans(plan):
            relation = scan["Relation Name"]
            where = (mode, relation, scan)
            if relation in HISTORY:
                # current_payment's current-version check (SPA-07): on these statistics it
                # runs once per payment, over the tenant's observations (two months here).
                assert scan["Actual Loops"] <= VIEW_ROWS * len(HISTORY), where
                assert _read(scan) / scan["Actual Loops"] <= len(HISTORY), where
            elif relation == "payment":
                assert scan["Actual Loops"] == 1, where
                assert _read(scan) <= tenant_rows["payment"], where
            else:
                # At most one probe per payment into each supplier table, on its full key,
                # each finding at most one row (R50: as joins, these scanned the tenant).
                assert VIEW_KEYS[relation] in scan.get("Index Cond", ""), where
                assert scan["Actual Loops"] <= VIEW_ROWS, where
                assert _read(scan) <= VIEW_ROWS, where
    rows = await view(env, manifest)
    assert {r.resolution_state for r in rows} == {"RESOLVED"}
    assert len({r.supplier_id for r in rows}) == VIEW_ROWS


VIEW_KEYS = {
    "supplier_resolution": "manifest_id",
    "supplier_alias": "exact_name",
    "supplier_key": "name_key",
    "supplier": "origin_key",
}
HISTORY = ("import_run", "source_manifest")
