"""Migrations through the real CLI, as the restricted migrator, on a fresh database."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.db import agent_sql, context
from spa.domain.duplicates import EXPECTED_FINGERPRINT as DUP_FINGERPRINT
from spa.domain.supplier_names import EXPECTED_FINGERPRINT
from tests.integration.db import catalog
from tests.integration.db.registry import SCHEMAS
from tests.integration.db.support import (
    Cluster,
    connect,
    migrate,
    provision_database,
    recreate_database,
    require_database,
    rows,
    run,
    sqlstate,
)

require_database()
pytestmark = pytest.mark.integration

DATABASE = "spa_migrate_it"


@pytest.fixture(scope="module")
def fresh(cluster: Cluster) -> Iterator[str]:
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    yield DATABASE


async def _snapshot(connection: AsyncConnection) -> dict[str, Any]:
    """Everything security- or shape-relevant, normalized for comparison."""
    extra = {
        "constraints": await rows(
            connection,
            "SELECT c.relname, k.conname, pg_get_constraintdef(k.oid) FROM pg_constraint AS k "
            "JOIN pg_class AS c ON c.oid = k.conrelid JOIN pg_namespace AS n "
            "ON n.oid = c.relnamespace WHERE n.nspname = ANY(:s) ORDER BY 1, 2",
            s=SCHEMAS,
        ),
        "indexes": await rows(
            connection,
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = ANY(:s) ORDER BY 1",
            s=SCHEMAS,
        ),
        "triggers": await rows(
            connection,
            "SELECT tgname, pg_get_triggerdef(t.oid), tgenabled FROM pg_trigger AS t "
            "JOIN pg_class AS c ON c.oid = t.tgrelid JOIN pg_namespace AS n "
            "ON n.oid = c.relnamespace WHERE n.nspname = ANY(:s) AND NOT t.tgisinternal "
            "ORDER BY 1",
            s=SCHEMAS,
        ),
        "function_bodies": await rows(
            connection,
            "SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid) FROM pg_proc AS p "
            "JOIN pg_namespace AS n ON n.oid = p.pronamespace WHERE n.nspname = ANY(:s) "
            "ORDER BY 1",
            s=SCHEMAS,
        ),
        "schema_acl": await rows(
            connection,
            "SELECT nspname, coalesce(nspacl, acldefault('n', nspowner))::text "
            "FROM pg_namespace WHERE nspname = ANY(:s) ORDER BY 1",
            s=SCHEMAS,
        ),
        "owners": await rows(
            connection,
            "SELECT c.relname, pg_get_userbyid(c.relowner) FROM pg_class AS c "
            "JOIN pg_namespace AS n ON n.oid = c.relnamespace WHERE n.nspname = ANY(:s) "
            "ORDER BY 1",
            s=SCHEMAS,
        ),
    }
    return {
        "relations": await catalog.relations(connection, SCHEMAS),
        "policies": dict(await catalog.policies(connection, SCHEMAS)),
        "grants": dict(await catalog.table_grants(connection, SCHEMAS)),
        "column_grants": dict(await catalog.column_grants(connection, SCHEMAS)),
        "foreign_keys": dict(await catalog.foreign_keys(connection, SCHEMAS)),
        "columns": dict(await catalog.columns(connection, SCHEMAS)),
        "functions": await catalog.functions(connection, SCHEMAS),
        **extra,
    }


async def _take(cluster: Cluster) -> dict[str, Any]:
    async with connect(cluster, "admin", database=DATABASE) as connection:
        return await _snapshot(connection)


def _ok(cluster: Cluster, *args: str) -> None:
    result = migrate(cluster, *args, database=DATABASE)
    assert result.returncode == 0, result.stderr


async def test_upgrade_downgrade_upgrade_is_identical(cluster: Cluster, fresh: str) -> None:
    before = await _take(cluster)
    _ok(cluster, "upgrade", "head")
    first = await _take(cluster)
    assert "spa.outbox" in first["relations"]

    _ok(cluster, "downgrade", "base")
    emptied = await _take(cluster)
    # Only Alembic's (now empty) version table is left; schema ACLs are as provisioned.
    assert emptied["relations"] == {"spa.alembic_version": "r"}
    assert emptied["functions"] == {} and emptied["policies"] == {}
    assert emptied["schema_acl"] == before["schema_acl"]

    _ok(cluster, "upgrade", "head")
    assert await _take(cluster) == first


@pytest.mark.parametrize(
    ("previous", "revision"),
    [
        ("0001", "0002"),
        ("0002", "0003"),
        ("0003", "0004"),
        ("0004", "0005"),
        ("0005", "0006"),
        ("0006", "0007"),
        ("0007", "0008"),
        ("0019", "0020"),
    ],
)
async def test_each_revision_downgrades_to_the_previous_shape(
    cluster: Cluster, fresh: str, previous: str, revision: str
) -> None:
    _ok(cluster, "downgrade", "base")
    _ok(cluster, "upgrade", previous)
    baseline = await _take(cluster)
    _ok(cluster, "upgrade", revision)
    assert await _take(cluster) != baseline
    _ok(cluster, "downgrade", previous)
    assert await _take(cluster) == baseline
    _ok(cluster, "upgrade", "head")


async def test_the_vocabulary_migration_refuses_existing_unknown_classes(
    cluster: Cluster, fresh: str
) -> None:
    _ok(cluster, "upgrade", "head")
    _ok(cluster, "downgrade", "0001")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql(
            "INSERT INTO spa.tenant (id, status) VALUES ('00000000-0000-4000-8000-0000000000ee', "
            "'ACTIVE')"
        )
        await admin.exec_driver_sql(
            "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, "
            "record_classes) VALUES (gen_random_uuid(), '00000000-0000-4000-8000-0000000000ee', "
            "'2026-01-01', '2026-02-01', ARRAY['widget'])"
        )
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql("DELETE FROM spa.engagement")
            await admin.exec_driver_sql("DELETE FROM spa.tenant")
            await admin.commit()
    assert result.returncode == 1
    assert "engagement_record_classes" in result.stderr
    _ok(cluster, "upgrade", "head")


async def test_the_runtime_migration_refuses_existing_terminal_rows(
    cluster: Cluster, fresh: str
) -> None:
    # Their real terminal time is unknown, and a guess could prune them early.
    _ok(cluster, "upgrade", "head")
    _ok(cluster, "downgrade", "0002")
    tenant = "00000000-0000-4000-8000-0000000000ef"
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql(
            f"INSERT INTO spa.tenant (id, status) VALUES ('{tenant}', 'ACTIVE')"
        )
        await admin.exec_driver_sql(
            "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
            f"actor_service, status) VALUES (gen_random_uuid(), '{tenant}', 'it_effect', "
            "'it:old', 'SERVICE', 'svc', 'DONE')"
        )
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql("DELETE FROM spa.outbox")
            await admin.exec_driver_sql("DELETE FROM spa.tenant")
            await admin.commit()
    assert result.returncode == 1
    assert "outbox_terminal_at" in result.stderr
    _ok(cluster, "upgrade", "head")


_RUN_TENANT = "00000000-0000-4000-8000-0000000000f1"
_SUCCESSFUL_RUN = [
    f"INSERT INTO spa.tenant (id, status) VALUES ('{_RUN_TENANT}', 'ACTIVE')",
    "INSERT INTO spa.import_run (id, tenant_id, source, period, force_fetch, deadline_at) "
    f"VALUES ('00000000-0000-4000-8000-0000000000f2', '{_RUN_TENANT}', 'leeds-spending', "
    "'2026-09-01', false, now() + interval '10 minutes')",
    "INSERT INTO spa.source_manifest (id, tenant_id, source, period, version, origin_run_id, "
    "resource_name, resource_url, effective_url, fetched_at, sha256, byte_size, encoding, "
    "header_fingerprint, raw_header_fingerprint, adapter_version, licence, "
    "licence_evidence_url, attribution, publisher_statement, rows_read, rows_staged, "
    f"raw_delete_by) VALUES ('00000000-0000-4000-8000-0000000000f3', '{_RUN_TENANT}', "
    "'leeds-spending', '2026-09-01', 1, '00000000-0000-4000-8000-0000000000f2', 'r', "
    "'https://x', 'https://x', now(), repeat('a', 64), 1, 'utf-8', repeat('b', 64), "
    "repeat('c', 64), 'leeds/1', 'OGL', 'https://x', 'a', 's', 0, 0, "
    "now() + interval '168 hours')",
]


async def _clear_runs(admin: AsyncConnection) -> None:
    await admin.exec_driver_sql("SET session_replication_role = replica")
    for table in (
        "spa.anomaly_decision",
        "spa.anomaly_case",
        "spa.anomaly_flag",
        "spa.anomaly_run",
        "spa.investigation_request",
        "spa.investigation",
        "spa.review_decision",
        "spa.case_build_seal",
        "spa.case_build_batch",
        "spa.case_build_supersede",
        "spa.case_link",
        "spa.case_build_case",
        "spa.case_payment",
        "spa.case_flag",
        "spa.case_revision_seal",
        "spa.case_revision",
        "spa.review_case",
        "spa.case_build_batch_plan",
        "spa.case_build_target",
        "spa.case_build",
        "spa.duplicate_run_seal",
        "spa.duplicate_flag",
        "spa.duplicate_reversal",
        "spa.duplicate_run_slot",
        "spa.duplicate_run",
        "spa.screening_decision",
        "spa.screening_hit",
        "spa.screening_case",
        "spa.screening_result",
        "spa.screening_run",
        "spa.sanction_load",
        "spa.sanction_entry",
        "spa.sanction_list",
        "spa.supplier_company",
        "spa.company_check",
        "spa.supplier_resolution",
        "spa.supplier_alias",
        "spa.supplier",
        "spa.supplier_key",
        "spa.payment",
        "spa.payment_rejection",
        "spa.normalized_version",
        "spa.import_run",
        "spa.source_manifest",
        "spa.tenant",
    ):
        await admin.exec_driver_sql(
            f"DO $$ BEGIN DELETE FROM {table}; EXCEPTION WHEN undefined_table THEN NULL; END $$"
        )
    await admin.exec_driver_sql("SET session_replication_role = origin")
    await admin.commit()


async def test_the_payments_migration_refuses_runs_it_can_t_order(
    cluster: Cluster, fresh: str
) -> None:
    # A successful run from before the ordinal has no provable place in the order.
    _ok(cluster, "upgrade", "head")
    _ok(cluster, "downgrade", "0004")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for statement in _SUCCESSFUL_RUN:
            await admin.exec_driver_sql(statement)
        await admin.exec_driver_sql(
            "UPDATE spa.import_run SET outcome = 'STAGED_NEW_VERSION', finished_at = now(), "
            "manifest_id = '00000000-0000-4000-8000-0000000000f3'"
        )
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await _clear_runs(admin)
    assert result.returncode == 1
    assert "import_run_observation_seq" in result.stderr
    _ok(cluster, "upgrade", "head")


@pytest.mark.parametrize(
    ("populate", "constraint"),
    [
        (
            "UPDATE spa.import_run SET outcome = 'STAGED_NEW_VERSION', finished_at = now(), "
            "observation_seq = 1, manifest_id = '00000000-0000-4000-8000-0000000000f3'",
            "import_run_downgrade_refused",
        ),
        (
            # Written past the guards (replica role) only to prove the refusal.
            "INSERT INTO spa.payment_rejection (tenant_id, manifest_id, record_number, "
            f"line_number, code, field, source_fingerprint) VALUES ('{_RUN_TENANT}', "
            "'00000000-0000-4000-8000-0000000000f3', 1, 2, 'EMPTY_RECORD', NULL, "
            "repeat('d', 64))",
            "payment_rejection_downgrade_refused",
        ),
    ],
)
async def test_a_populated_payments_schema_never_downgrades(
    cluster: Cluster, fresh: str, populate: str, constraint: str
) -> None:
    _ok(cluster, "upgrade", "head")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for statement in _SUCCESSFUL_RUN:
            await admin.exec_driver_sql(statement)
        await admin.exec_driver_sql("SET session_replication_role = replica")
        await admin.exec_driver_sql(populate)
        await admin.exec_driver_sql("SET session_replication_role = origin")
        await admin.commit()
        try:
            result = migrate(cluster, "downgrade", "0004", database=DATABASE)
        finally:
            await _clear_runs(admin)
    assert result.returncode == 1
    assert constraint in result.stderr
    _ok(cluster, "upgrade", "head")


_MANIFEST = "00000000-0000-4000-8000-0000000000f3"


@pytest.mark.parametrize(
    ("table", "populate"),
    [
        (
            "supplier_key",
            "INSERT INTO spa.supplier_key (tenant_id, rule_version, name_key) "
            f"VALUES ('{_RUN_TENANT}', 'name-norm/1', 'n:kept')",
        ),
        (
            "supplier",
            "INSERT INTO spa.supplier (tenant_id, id, origin_rule_version, origin_key) "
            f"VALUES ('{_RUN_TENANT}', '00000000-0000-4000-8000-0000000000f4', "
            "'name-norm/1', 'n:kept')",
        ),
        (
            "supplier_alias",
            "INSERT INTO spa.supplier_alias (tenant_id, rule_version, exact_name, name_key, "
            "method, mode, first_manifest_id, first_record_number) VALUES "
            f"('{_RUN_TENANT}', 'name-norm/1', 'Kept', 'n:kept', 'NEW_KEY', 'NORMALIZED', "
            f"'{_MANIFEST}', 1)",
        ),
        (
            "supplier_resolution",
            "INSERT INTO spa.supplier_resolution (tenant_id, manifest_id, rule_version, "
            "rule_fingerprint, named_payments, absent_payments, distinct_spellings, "
            "resolved_spellings, excluded_spellings, exact_only_spellings, resolved_payments, "
            f"excluded_payments) VALUES ('{_RUN_TENANT}', '{_MANIFEST}', 'name-norm/1', "
            f"'{EXPECTED_FINGERPRINT}', 0, 0, 0, 0, 0, 0, 0, 0)",
        ),
    ],
)
async def test_a_populated_supplier_schema_never_downgrades(
    cluster: Cluster, fresh: str, table: str, populate: str
) -> None:
    # One row in any supplier table keeps 0006, so resolved data is never dropped.
    _ok(cluster, "upgrade", "head")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for statement in _SUCCESSFUL_RUN:
            await admin.exec_driver_sql(statement)
        # Written past the guards (replica role) only to prove the refusal.
        await admin.exec_driver_sql("SET session_replication_role = replica")
        await admin.exec_driver_sql(populate)
        await admin.exec_driver_sql("SET session_replication_role = origin")
        await admin.commit()
        try:
            result = migrate(cluster, "downgrade", "0005", database=DATABASE)
        finally:
            await _clear_runs(admin)
    assert result.returncode == 1
    assert f"{table}_downgrade_refused" in result.stderr
    _ok(cluster, "upgrade", "head")


async def test_the_migration_ran_as_the_migrator(cluster: Cluster, fresh: str) -> None:
    _ok(cluster, "upgrade", "head")
    snapshot = await _take(cluster)
    agent_views = set(agent_sql.OWNED_VIEWS)
    owners = {owner for name, owner in snapshot["owners"] if name not in agent_views}
    assert owners == {"spa_migrator"}
    # The agent's views alone belong to their NOLOGIN owner.
    assert {o for n, o in snapshot["owners"] if n in agent_views} == {"spa_view_owner"}
    for name in ("auth.my_memberships()", "auth.lock_my_membership()"):
        assert snapshot["functions"][name]["owner"] == "spa_auth_owner"


def test_preflight_refuses_any_other_login(cluster: Cluster, fresh: str) -> None:
    result = migrate(cluster, "upgrade", "head", database=DATABASE, role="spa_app")
    assert result.returncode == 1
    assert "must log in as spa_migrator, not spa_app" in result.stderr


async def test_preflight_refuses_a_drifted_role(cluster: Cluster, fresh: str) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql("ALTER ROLE spa_view_owner CREATEDB")
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql("ALTER ROLE spa_view_owner NOCREATEDB")
            await admin.commit()
    assert result.returncode == 1
    assert "role spa_view_owner has unsafe attributes" in result.stderr


@pytest.mark.parametrize(
    ("change", "revert", "message"),
    [
        ("ALTER ROLE spa_worker BYPASSRLS", "ALTER ROLE spa_worker NOBYPASSRLS", "role spa_worker"),
        ("ALTER ROLE spa_app BYPASSRLS", "ALTER ROLE spa_app NOBYPASSRLS", "role spa_app"),
    ],
)
async def test_preflight_allows_bypassing_rls_only_where_the_registry_says(
    cluster: Cluster, fresh: str, change: str, revert: str, message: str
) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql(change)
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql(revert)
            await admin.commit()
    assert result.returncode == 1
    assert message in result.stderr


async def test_preflight_accepts_a_checkpoint_role_that_bypasses_nothing(
    cluster: Cluster, fresh: str
) -> None:
    # A hosted server's checkpoint role can't bypass RLS; the dump itself still requires it.
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql("ALTER ROLE spa_checkpoint NOBYPASSRLS")
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql("ALTER ROLE spa_checkpoint BYPASSRLS")
            await admin.commit()
    assert result.returncode == 0, result.stderr


async def test_preflight_accepts_fenced_runtime_logins(cluster: Cluster, fresh: str) -> None:
    # A first window migrates while every runtime login is still fenced (NOLOGIN).
    fenced = ("spa_app", "spa_worker", "spa_dispatcher", "spa_scanner")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for role in fenced:
            await admin.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN")
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            for role in fenced:
                await admin.exec_driver_sql(f"ALTER ROLE {role} LOGIN")
            await admin.commit()
    assert result.returncode == 0, result.stderr


def test_migrate_output_never_contains_the_password(cluster: Cluster, fresh: str) -> None:
    result = migrate(cluster, "upgrade", "head", database=DATABASE, role="spa_app")
    assert cluster.passwords["spa_app"] not in result.stdout + result.stderr


@pytest.mark.parametrize(
    ("change", "revert", "message"),
    [
        (
            "GRANT spa_dispatcher TO spa_app",
            "REVOKE spa_dispatcher FROM spa_app",
            "unexpected or unsafe membership: spa_app in spa_dispatcher",
        ),
        (
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT TRUE",
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT FALSE",
            "unexpected or unsafe membership: spa_worker in spa_agent_ro",
        ),
        (
            "CREATE TABLE spa.intruder (x int)",
            "DROP TABLE spa.intruder",
            "spa.intruder has an unexpected owner",
        ),
        (
            "GRANT USAGE ON SCHEMA spa TO spa_dispatcher WITH GRANT OPTION",
            "REVOKE GRANT OPTION FOR USAGE ON SCHEMA spa FROM spa_dispatcher",
            "spa has a privilege granted WITH GRANT OPTION",
        ),
        (
            "GRANT SELECT (dedup_key) ON spa.processed_event TO spa_dispatcher WITH GRANT OPTION",
            "REVOKE GRANT OPTION FOR SELECT (dedup_key) ON spa.processed_event FROM spa_dispatcher",
            "spa.processed_event.dedup_key has a privilege granted WITH GRANT OPTION",
        ),
        (
            "GRANT CREATE ON SCHEMA auth TO spa_app",
            "REVOKE CREATE ON SCHEMA auth FROM spa_app",
            "spa_app has CREATE on schema auth",
        ),
        (
            "GRANT CREATE ON SCHEMA spa TO spa_auth_owner",
            "REVOKE CREATE ON SCHEMA spa FROM spa_auth_owner",
            "spa_auth_owner has CREATE on schema spa",
        ),
        (
            "GRANT CREATE ON SCHEMA public TO PUBLIC",
            "REVOKE CREATE ON SCHEMA public FROM PUBLIC",
            "has CREATE on schema public",
        ),
        (
            "GRANT TEMP ON DATABASE spa_migrate_it TO spa_worker",
            "REVOKE TEMP ON DATABASE spa_migrate_it FROM spa_worker",
            "spa_worker has TEMP on the database",
        ),
        (
            "GRANT CREATE ON DATABASE spa_migrate_it TO spa_migrator",
            "REVOKE CREATE ON DATABASE spa_migrate_it FROM spa_migrator",
            "spa_migrator has CREATE on the database",
        ),
        (
            "GRANT CONNECT ON DATABASE spa_migrate_it TO spa_scanner WITH GRANT OPTION",
            "REVOKE GRANT OPTION FOR CONNECT ON DATABASE spa_migrate_it FROM spa_scanner",
            "database spa_migrate_it has a privilege granted WITH GRANT OPTION",
        ),
        (
            "ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator GRANT EXECUTE ON FUNCTIONS TO PUBLIC",
            "ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator "
            "REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC",
            "spa_migrator's default privileges must revoke function EXECUTE from PUBLIC",
        ),
        (
            "ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA spa "
            "GRANT SELECT ON TABLES TO PUBLIC",
            "ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA spa "
            "REVOKE SELECT ON TABLES FROM PUBLIC",
            "spa_migrator's default privileges must revoke function EXECUTE from PUBLIC",
        ),
    ],
)
async def test_preflight_refuses_unsafe_memberships_owners_and_privileges(
    cluster: Cluster, fresh: str, change: str, revert: str, message: str
) -> None:
    _ok(cluster, "upgrade", "head")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await admin.exec_driver_sql(change)
        await admin.commit()
        try:
            result = migrate(cluster, "upgrade", "head", database=DATABASE)
        finally:
            await admin.exec_driver_sql(revert)
            await admin.commit()
    assert result.returncode == 1
    assert message in result.stderr
    _ok(cluster, "upgrade", "head")


async def test_a_populated_duplicate_schema_never_downgrades(cluster: Cluster, fresh: str) -> None:
    # A run keeps 0007, so detection evidence is never dropped.
    _ok(cluster, "upgrade", "head")
    zeros = ", ".join(["0"] * 20)
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for statement in _SUCCESSFUL_RUN:
            await admin.exec_driver_sql(statement)
        await admin.exec_driver_sql("SET session_replication_role = replica")
        await admin.exec_driver_sql(
            "INSERT INTO spa.duplicate_run (tenant_id, id, source, period, manifest_id, "
            "rule_version, rule_fingerprint, reference_semantics, a_back, a_fwd, back_days, "
            "fwd_days, caps_fingerprint, snapshot_digest, evidence_digest, slots, gap_slots, "
            "flags, rule1_flags, rule2_flags, rule3_flags, rule4_flags, suppressed, "
            "reversal_rows, matched, contested, ambiguous, incomplete_rows, eligible, "
            "below_floor_pairs, below_floor_amount, swap_not_checked, unaligned, gap_payments, "
            f"reversal_none, reversal_incomplete_unseen) VALUES ('{_RUN_TENANT}', "
            f"'00000000-0000-4000-8000-0000000000f5', 'leeds-spending', '2026-09-01', "
            f"'{_MANIFEST}', 'dup/1', '{DUP_FINGERPRINT}', 'LINE_ID', 92, 0, 123, 123, "
            f"repeat('a', 64), repeat('b', 64), repeat('c', 64), 1, {zeros})"
        )
        await admin.exec_driver_sql("SET session_replication_role = origin")
        await admin.commit()
        try:
            result = migrate(cluster, "downgrade", "0006", database=DATABASE)
        finally:
            await _clear_runs(admin)
    assert result.returncode == 1
    assert "duplicate_run_downgrade_refused" in result.stderr
    _ok(cluster, "upgrade", "head")


_RUN_ID = "00000000-0000-4000-8000-0000000000f5"
_ZEROS = ", ".join(["0"] * 20)
_RUN_INSERT = (
    "INSERT INTO spa.duplicate_run (tenant_id, id, source, period, manifest_id, "
    "rule_version, rule_fingerprint, reference_semantics, a_back, a_fwd, back_days, "
    "fwd_days, caps_fingerprint, snapshot_digest, evidence_digest, slots, gap_slots, "
    "flags, rule1_flags, rule2_flags, rule3_flags, rule4_flags, suppressed, "
    "reversal_rows, matched, contested, ambiguous, incomplete_rows, eligible, "
    "below_floor_pairs, below_floor_amount, swap_not_checked, unaligned, gap_payments, "
    f"reversal_none, reversal_incomplete_unseen) VALUES ('{_RUN_TENANT}', '{_RUN_ID}', "
    f"'leeds-spending', '2026-09-01', '{_MANIFEST}', 'dup/1', '{DUP_FINGERPRINT}', 'LINE_ID', "
    f"92, 0, 123, 123, repeat('a', 64), repeat('b', 64), repeat('c', 64), 1, {_ZEROS})"
)
_FLAG_INSERT = (
    "INSERT INTO spa.duplicate_flag (tenant_id, run_id, pair_key, rule, earlier_payment_id, "
    "later_payment_id, earlier_manifest_id, later_manifest_id, earlier_supplier_id, "
    "later_supplier_id, amount, day_gap, reference_relation, expense_relation, "
    "reversal_status, credit_payment_id, gap_boundary, unaligned, severity, disposition, "
    f"restricted_class) VALUES ('{_RUN_TENANT}', '{_RUN_ID}', repeat('d', 64), "
    "'SAME_SUPPLIER_WINDOW', gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), "
    "gen_random_uuid(), '00000000-0000-4000-8000-0000000000f7', "
    "'00000000-0000-4000-8000-0000000000f7', 1000.00, 3, 'LINE_ID', 'EQUAL', "
    "'NONE', NULL, false, false, 'LOW', 'CANDIDATE', 'STANDARD')"
)


async def _populate(admin: AsyncConnection, statements: list[str]) -> None:
    for statement in _SUCCESSFUL_RUN:
        await admin.exec_driver_sql(statement)
    # Replica mode skips foreign keys and triggers, never CHECK constraints.
    await admin.exec_driver_sql("SET session_replication_role = replica")
    for statement in statements:
        await admin.exec_driver_sql(statement)
    await admin.exec_driver_sql("SET session_replication_role = origin")
    await admin.commit()


async def test_the_cases_migration_round_trips_over_published_flags(
    cluster: Cluster, fresh: str
) -> None:
    # Q9: the class-carrying key is built on a populated duplicate_flag and removed again.
    _ok(cluster, "downgrade", "0007")
    key = "SELECT count(*) FROM pg_constraint WHERE conname = 'duplicate_flag_class_key'"
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await _populate(admin, [_RUN_INSERT, _FLAG_INSERT])
        try:
            # Each check commits, so no read lock outlives it into the next migration.
            _ok(cluster, "upgrade", "0008")
            assert await rows(admin, key) == [(1,)]
            await admin.commit()
            _ok(cluster, "downgrade", "0007")
            assert await rows(admin, key) == [(0,)]
            assert await rows(admin, "SELECT count(*) FROM spa.duplicate_flag") == [(1,)]
            await admin.commit()
            _ok(cluster, "upgrade", "0008")
            assert await rows(admin, key) == [(1,)]
            await admin.commit()
        finally:
            await _clear_runs(admin)
    _ok(cluster, "upgrade", "head")


async def test_a_populated_cases_schema_never_downgrades(cluster: Cluster, fresh: str) -> None:
    # A case keeps 0008, so no decision or its evidence is ever dropped.
    _ok(cluster, "upgrade", "head")
    build = "00000000-0000-4000-8000-0000000000f6"
    case = (
        "INSERT INTO spa.review_case (tenant_id, id, case_key, case_type, family, status, "
        "version, revision_no, created_build_id, restricted_class) VALUES "
        f"('{_RUN_TENANT}', gen_random_uuid(), repeat('e', 64), 'DUPLICATE', 'SAME_SUPPLIER', "
        f"'REVIEW_REQUIRED', 1, 1, '{build}', 'STANDARD')"
    )
    async with connect(cluster, "admin", database=DATABASE) as admin:
        await _populate(admin, [case])
        try:
            result = migrate(cluster, "downgrade", "0007", database=DATABASE)
        finally:
            await _clear_runs(admin)
    assert result.returncode == 1
    assert "review_case_downgrade_refused" in result.stderr
    _ok(cluster, "upgrade", "head")


# --- Investigations (0013) over populated cases --------------------------------------

_TENANT_A = "00000000-0000-4000-8000-0000000013a1"
_TENANT_B = "00000000-0000-4000-8000-0000000013b1"
_CASE_A = "00000000-0000-4000-8000-0000000013ca"
_CASE_B = "00000000-0000-4000-8000-0000000013cb"
_INV = "00000000-0000-4000-8000-00000000013f"
_PERSON = "00000000-0000-4000-8000-00000000013e"
_CASES = (
    "SELECT tenant_id, id, case_key, status, version, revision_no, restricted_class "
    "FROM spa.review_case ORDER BY id"
)
_CLASS_KEY = "SELECT count(*) FROM pg_constraint WHERE conname = 'review_case_class_key'"
_TABLES = (
    "SELECT count(*) FROM pg_tables WHERE schemaname = 'spa' "
    "AND tablename IN ('investigation', 'investigation_request')"
)


def _case(tenant: str, case: str, key: str) -> str:
    return (
        "INSERT INTO spa.review_case (tenant_id, id, case_key, case_type, family, status, "
        "version, revision_no, created_build_id, restricted_class) VALUES "
        f"('{tenant}', '{case}', repeat('{key}', 64), 'DUPLICATE', 'SAME_SUPPLIER', "
        "'REVIEW_REQUIRED', 3, 2, gen_random_uuid(), 'STANDARD')"
    )


def _investigation(tenant: str, case: str, cls: str = "STANDARD") -> str:
    return (
        "INSERT INTO spa.investigation (tenant_id, id, case_id, state, run_no, attempt, "
        "severity_rank, exposure, requester_directory, requester_oid, "
        "requested_by_pseudonym, restricted_class) VALUES "
        f"('{tenant}', '{_INV}', '{case}', 'DRAFTED', 2, 0, 1, 900.00, '{_PERSON}', "
        f"'{_PERSON}', 'p', '{cls}')"
    )


async def _tenant_cases(cluster: Cluster) -> dict[str, list[Any]]:
    """Each tenant's cases as the runtime login reads them in that tenant's context."""
    seen: dict[str, list[Any]] = {}
    async with connect(cluster, "spa_app", database=DATABASE) as app:
        for tenant in (_TENANT_A, _TENANT_B):
            async with app.begin():  # finished before the next migration
                await context.apply(
                    app, context.TenantContext(UUID(tenant), context.AuthMode.SERVICE)
                )
                seen[tenant] = await rows(app, _CASES)
    return seen


def _expected(seen: dict[str, list[Any]]) -> None:
    """Each tenant sees exactly its own case, with its values, and never the other."""
    for tenant, case, key in ((_TENANT_A, _CASE_A, "a"), (_TENANT_B, _CASE_B, "b")):
        assert [tuple(r) for r in seen[tenant]] == [
            (UUID(tenant), UUID(case), key * 64, "REVIEW_REQUIRED", 3, 2, "STANDARD")
        ]


async def _refused(admin: AsyncConnection, statement: str) -> str | None:
    try:
        await admin.exec_driver_sql(statement)
    except Exception as exc:
        await admin.rollback()
        return sqlstate(exc)
    await admin.rollback()
    return None


async def test_the_investigation_migration_over_populated_cases(
    cluster: Cluster, fresh: str
) -> None:
    _ok(cluster, "upgrade", "head")
    _ok(cluster, "downgrade", "0012")
    async with connect(cluster, "admin", database=DATABASE) as admin:
        for tenant in (_TENANT_A, _TENANT_B):
            await admin.exec_driver_sql(
                f"INSERT INTO spa.tenant (id, status) VALUES ('{tenant}', 'ACTIVE')"
            )
        await admin.exec_driver_sql("SET session_replication_role = replica")  # no build rows
        await admin.exec_driver_sql(_case(_TENANT_A, _CASE_A, "a"))
        await admin.exec_driver_sql(_case(_TENANT_B, _CASE_B, "b"))
        await admin.exec_driver_sql("SET session_replication_role = origin")
        await admin.commit()
        try:
            before = await rows(admin, _CASES)
            await admin.commit()
            _expected(await _tenant_cases(cluster))  # populated 0012, as each tenant sees it
            # Each step commits first, so no read lock reaches into the next migration.
            _ok(cluster, "upgrade", "0013")
            assert await rows(admin, _CASES) == before  # every case as it was
            _expected(await _tenant_cases(cluster))  # and as each tenant sees it at 0013
            assert await rows(admin, _CLASS_KEY) == [(1,)]
            await admin.commit()
            # Another tenant's case, or a class the case doesn't have, is refused.
            assert await _refused(admin, _investigation(_TENANT_A, _CASE_B)) == "23503"
            assert await _refused(admin, _investigation(_TENANT_A, _CASE_A, "SCREENING")) == (
                "23514"
            )
            await admin.exec_driver_sql(_investigation(_TENANT_A, _CASE_A))
            mismatched = (
                "INSERT INTO spa.investigation_request (tenant_id, requester_directory, "
                "requester_oid, request_key, investigation_id, case_id, run_no, "
                f"restricted_class) VALUES ('{_TENANT_A}', '{_PERSON}', '{_PERSON}', "
                f"gen_random_uuid(), '{_INV}', '{{case}}', {{run}}, 'STANDARD')"
            )
            for run_no in (1, 2):  # key history: the first request and the re-request
                await admin.exec_driver_sql(mismatched.format(case=_CASE_A, run=run_no))
            await admin.commit()
            assert await _refused(admin, mismatched.format(case=_CASE_B, run=3)) == "23503"
            # Investigation data refuses the downgrade, and nothing of it is undone.
            refused = migrate(cluster, "downgrade", "0012", database=DATABASE)
            assert refused.returncode == 1
            assert "investigation_request_downgrade_refused" in refused.stderr
            assert await rows(admin, _TABLES) == [(2,)]
            assert await rows(admin, _CLASS_KEY) == [(1,)]
            assert await rows(
                admin,
                "SELECT i.id, i.case_id, i.run_no, k.investigation_id, k.case_id, k.run_no "
                "FROM spa.investigation i JOIN spa.investigation_request k "
                "ON k.investigation_id = i.id ORDER BY k.run_no",
            ) == [
                (UUID(_INV), UUID(_CASE_A), 2, UUID(_INV), UUID(_CASE_A), 1),
                (UUID(_INV), UUID(_CASE_A), 2, UUID(_INV), UUID(_CASE_A), 2),
            ]  # the investigation and both key-to-run associations, intact
            await admin.commit()
            # Without it the round trip is clean, and the cases are untouched throughout.
            await admin.exec_driver_sql("SET session_replication_role = replica")
            await admin.exec_driver_sql("DELETE FROM spa.investigation_request")
            await admin.exec_driver_sql("DELETE FROM spa.investigation")
            await admin.exec_driver_sql("SET session_replication_role = origin")
            await admin.commit()
            _ok(cluster, "downgrade", "0012")
            assert (await rows(admin, _TABLES), await rows(admin, _CLASS_KEY)) == ([(0,)], [(0,)])
            assert await rows(admin, _CASES) == before
            await admin.commit()
            _expected(await _tenant_cases(cluster))  # and as each tenant sees it, rolled back
        finally:
            await _clear_runs(admin)
    _ok(cluster, "upgrade", "head")
