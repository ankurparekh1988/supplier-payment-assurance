"""R7-04 behaviour of the RLS template, on disposable tables built from the same helpers.

No product tables are classified yet, so a throwaway schema stands in: a case, a child
that inherits its class through a composite key, a screening result with no case, and
a payment-like table under the engagement policy. The feature PRs repeat these tests
on their real tables.
"""

from collections.abc import AsyncIterator
from datetime import date
from uuid import UUID, uuid4

import pytest
from sqlalchemy.exc import DBAPIError

from spa.db.context import AuthMode, Engagement, TenantContext
from spa.db.rls import (
    classification_column,
    classification_policy,
    engagement_policy,
    forced_rls,
    tenant_policy,
)
from tests.integration.db import catalog
from tests.integration.db.registry import Table
from tests.integration.db.seed import TENANT_A, TENANT_B
from tests.integration.db.support import (
    Cluster,
    connect,
    expect_error,
    require_database,
    rows,
    sqlstate,
    transaction,
)

require_database()
pytestmark = pytest.mark.integration

FX = "rls_fixture"
CASE_STD, CASE_SCR, CASE_B = uuid4(), uuid4(), uuid4()
SCREENING_FIRST = uuid4()
JAN, MAY = date(2026, 1, 15), date(2026, 5, 15)
ENGAGEMENT = Engagement(uuid4(), date(2026, 1, 1), date(2026, 3, 31), frozenset({"payment"}))


@pytest.fixture
async def fx(cluster: Cluster) -> AsyncIterator[None]:
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(f"DROP SCHEMA IF EXISTS {FX} CASCADE")
        await admin.exec_driver_sql(f"CREATE SCHEMA {FX} AUTHORIZATION spa_migrator")
        await admin.commit()
    tenant = "tenant_id uuid NOT NULL REFERENCES spa.tenant (id)"
    statements = [
        f"CREATE TABLE {FX}.fx_case (id uuid PRIMARY KEY, {tenant}, {classification_column()}, "
        "UNIQUE (tenant_id, id), UNIQUE (tenant_id, id, restricted_class))",
        f"CREATE TABLE {FX}.fx_flag (id uuid PRIMARY KEY, {tenant}, case_id uuid NOT NULL, "
        f"{classification_column()}, FOREIGN KEY (tenant_id, case_id, restricted_class) "
        f"REFERENCES {FX}.fx_case (tenant_id, id, restricted_class))",
        # A screening result can exist before any case: it is its own trusted parent.
        f"CREATE TABLE {FX}.fx_screening (id uuid PRIMARY KEY, {tenant}, "
        f"{classification_column()})",
        f"CREATE TABLE {FX}.fx_payment (id uuid PRIMARY KEY, {tenant}, period_date date NOT NULL)",
    ]
    for table in ("fx_case", "fx_flag", "fx_screening"):
        statements += [
            *forced_rls(f"{FX}.{table}"),
            tenant_policy(f"{FX}.{table}"),
            classification_policy(f"{FX}.{table}"),
        ]
    statements += [
        *forced_rls(f"{FX}.fx_payment"),
        tenant_policy(f"{FX}.fx_payment"),
        engagement_policy(f"{FX}.fx_payment", "payment", "period_date"),
        f"GRANT USAGE ON SCHEMA {FX} TO spa_app",
        f"GRANT SELECT, INSERT ON ALL TABLES IN SCHEMA {FX} TO spa_app",
    ]
    async with connect(cluster, "spa_migrator") as migrator, migrator.begin():
        for statement in statements:
            await migrator.exec_driver_sql(statement)
    seed = f"""
        INSERT INTO {FX}.fx_case VALUES ('{CASE_STD}', '{TENANT_A}', 'STANDARD'),
            ('{CASE_SCR}', '{TENANT_A}', 'SCREENING'), ('{CASE_B}', '{TENANT_B}', 'STANDARD');
        INSERT INTO {FX}.fx_flag VALUES (gen_random_uuid(), '{TENANT_A}', '{CASE_SCR}',
            'SCREENING');
        INSERT INTO {FX}.fx_screening VALUES ('{SCREENING_FIRST}', '{TENANT_A}', 'SCREENING');
        INSERT INTO {FX}.fx_payment VALUES (gen_random_uuid(), '{TENANT_A}', '{JAN}'),
            (gen_random_uuid(), '{TENANT_A}', '{MAY}'), (gen_random_uuid(), '{TENANT_B}', '{JAN}')
    """
    async with connect(cluster, "admin") as admin, admin.begin():
        for statement in seed.split(";"):
            await admin.exec_driver_sql(statement)
    try:
        yield
    finally:
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql(f"DROP SCHEMA {FX} CASCADE")
            await admin.commit()


def _ctx(
    mode: AuthMode = AuthMode.MEMBER, *, screening: bool = False, tenant: UUID = TENANT_A
) -> TenantContext:
    engagement = ENGAGEMENT if mode is AuthMode.AUDITOR else None
    return TenantContext(tenant, mode, perm_screening=screening, engagement=engagement)


async def _cases(cluster: Cluster, context: TenantContext) -> set[UUID]:
    async with transaction(cluster, "spa_app", context) as connection:
        return {r[0] for r in await rows(connection, f"SELECT id FROM {FX}.fx_case")}


async def test_screening_rows_need_the_permission(cluster: Cluster, fx: None) -> None:
    assert await _cases(cluster, _ctx()) == {CASE_STD}
    assert await _cases(cluster, _ctx(screening=True)) == {CASE_STD, CASE_SCR}


async def test_restrictions_stay_conjunctive_with_tenancy(cluster: Cluster, fx: None) -> None:
    # The screening permission never widens past the tenant.
    assert await _cases(cluster, _ctx(screening=True, tenant=TENANT_B)) == {CASE_B}


async def test_a_child_cannot_carry_a_weaker_class(cluster: Cluster, fx: None) -> None:
    async with transaction(cluster, "spa_app", _ctx(screening=True)) as connection:
        await expect_error(
            lambda: rows(
                connection,
                f"INSERT INTO {FX}.fx_flag VALUES (gen_random_uuid(), :a, :c, 'STANDARD')",
                a=TENANT_A,
                c=CASE_SCR,
            ),
            "23503",
        )
        # Refused by the restrictive policy or by NOT NULL, whichever PostgreSQL checks first.
        with pytest.raises(DBAPIError) as caught:
            await rows(
                connection,
                f"INSERT INTO {FX}.fx_flag VALUES (gen_random_uuid(), :a, :c, NULL)",
                a=TENANT_A,
                c=CASE_SCR,
            )
        assert sqlstate(caught.value) in {"23502", "42501"}


async def test_screening_rows_cannot_be_written_without_the_permission(
    cluster: Cluster, fx: None
) -> None:
    async with transaction(cluster, "spa_app", _ctx()) as connection:
        await expect_error(
            lambda: rows(
                connection,
                f"INSERT INTO {FX}.fx_screening VALUES (gen_random_uuid(), :a, 'SCREENING')",
                a=TENANT_A,
            ),
            "42501",
            "row-level security",
        )


async def test_a_screening_result_needs_no_case(cluster: Cluster, fx: None) -> None:
    async with transaction(cluster, "spa_app", _ctx(screening=True)) as connection:
        assert await rows(connection, f"SELECT id FROM {FX}.fx_screening") == [(SCREENING_FIRST,)]


async def _payments(cluster: Cluster, settings: dict[str, str]) -> list[date]:
    async with transaction(cluster, "spa_app") as connection:
        for key, value in settings.items():
            await rows(connection, "SELECT set_config(:k, :v, true)", k=key, v=value)
        return sorted(
            r[0] for r in await rows(connection, f"SELECT period_date FROM {FX}.fx_payment")
        )


async def test_members_and_service_see_all_periods(cluster: Cluster, fx: None) -> None:
    for mode in (AuthMode.MEMBER, AuthMode.SERVICE):
        async with transaction(cluster, "spa_app", _ctx(mode)) as connection:
            found = await rows(connection, f"SELECT period_date FROM {FX}.fx_payment")
        assert sorted(r[0] for r in found) == [JAN, MAY]


async def test_an_auditor_sees_only_the_engagement_period(cluster: Cluster, fx: None) -> None:
    async with transaction(cluster, "spa_app", _ctx(AuthMode.AUDITOR)) as connection:
        found = await rows(connection, f"SELECT period_date FROM {FX}.fx_payment")
    assert [r[0] for r in found] == [JAN]


@pytest.mark.parametrize(
    "settings",
    [
        {},  # no mode at all
        {"app.auth_mode": "superuser"},  # unknown mode
        {"app.auth_mode": "auditor"},  # auditor with no engagement
        {  # incomplete engagement: no classes
            "app.auth_mode": "auditor",
            "app.engagement_id": str(uuid4()),
            "app.eng_from": "2026-01-01",
            "app.eng_to": "2026-12-31",
        },
        {  # complete engagement, wrong class
            "app.auth_mode": "auditor",
            "app.engagement_id": str(uuid4()),
            "app.eng_from": "2026-01-01",
            "app.eng_to": "2026-12-31",
            "app.eng_classes": "invoice",
        },
    ],
)
async def test_missing_unknown_or_incomplete_modes_see_nothing(
    cluster: Cluster, fx: None, settings: dict[str, str]
) -> None:
    assert await _payments(cluster, {"app.tenant_id": str(TENANT_A), **settings}) == []


_ROOTS = frozenset({f"{FX}.fx_case", f"{FX}.fx_screening"})


async def test_fixture_provenance_passes_the_classification_check(
    cluster: Cluster, fx: None
) -> None:
    tables = {
        f"{FX}.fx_case": Table("tenant", classification="root"),
        f"{FX}.fx_screening": Table("tenant", classification="root"),
        f"{FX}.fx_flag": Table("tenant", classification="dependent", class_parent=f"{FX}.fx_case"),
    }
    async with connect(cluster, "spa_migrator") as connection:
        assert await catalog.classification_report(connection, [FX], tables, _ROOTS) == []


@pytest.mark.parametrize(
    ("flag", "expected"),
    [
        # Declared under a parent it has no class-carrying key to.
        (
            Table("tenant", classification="dependent", class_parent=f"{FX}.fx_screening"),
            f"{FX}.fx_flag: no key carrying tenant_id and restricted_class to {FX}.fx_screening",
        ),
        # Declared a dependent without naming its parent.
        (
            Table("tenant", classification="dependent"),
            f"{FX}.fx_flag: dependent needs a classified parent in the registry",
        ),
        # Promoted to a root without approval.
        (
            Table("tenant", classification="root"),
            f"{FX}.fx_flag: not an approved classification root",
        ),
        # Left out of the registry's classification entirely.
        (
            Table("tenant"),
            f"{FX}.fx_flag: restricted_class on a table not registered as classified",
        ),
    ],
)
async def test_a_registry_entry_cannot_drop_the_trusted_parent(
    cluster: Cluster, fx: None, flag: Table, expected: str
) -> None:
    tables = {
        f"{FX}.fx_case": Table("tenant", classification="root"),
        f"{FX}.fx_screening": Table("tenant", classification="root"),
        f"{FX}.fx_flag": flag,
    }
    async with connect(cluster, "spa_migrator") as connection:
        assert expected in await catalog.classification_report(connection, [FX], tables, _ROOTS)
