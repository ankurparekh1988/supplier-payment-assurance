"""The UK Sanctions List and direct screening against real PostgreSQL (SPA-17, SPA-18).

Loads run through the real parser into the shared list tables as the worker login;
screening runs write the tenant's restricted rows. The schema's own guards are then
tried directly, and the restricted rows checked from every side.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.adapters.uksl import parse_file
from spa.app.sanctions import (
    ConcurrentWorkError,
    Invalid,
    ListLoader,
    RelatedParties,
    SchemaFile,
    Screener,
    SupersededRunError,
)
from spa.app.screening import CheckState, CompanyResolver, Pending, Reason
from spa.db import context
from spa.db.sanctions import (
    _LOAD_LOCK,
    BulkLimits,
    PostgresSanctionStore,
    PostgresScreeningStore,
    bulk,
)
from spa.db.screening import PostgresCompanyStore
from spa.domain.sanctions import Action, Result
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_company_store import suppliers, yes
from tests.unit.test_company_resolution import Registry
from tests.unit.test_rescreen import Paused
from tests.unit.uksl_xml import SCHEMA, Designation, ListFile, sample

require_database()
pytestmark = pytest.mark.integration

A_28 = sample("28/12/2026").xml()
C_27 = sample("27/12/2026").xml()
D_30 = sample("30/12/2026").xml()
B_29 = sample("29/12/2026").xml().replace(b"<DesignationSource>UK</DesignationSource>", b"", 1)
# D's date with SYN0001 redesignated: changed evidence for the same entry.
E_30 = D_30.replace(
    b"<DateDesignated>01/03/2022</DateDesignated>",
    b"<DateDesignated>15/06/2023</DateDesignated>",
    1,
)
TRADING = "Synthetic Sanctioned Trading Ltd"
PAVING = "Northern Paving Ltd"


def loader(env: Env) -> ListLoader:
    return ListLoader(PostgresSanctionStore(env.worker), parse_file)


XSD = SchemaFile(SCHEMA.name, SCHEMA.read_bytes())
REJECTING = SchemaFile(
    "rejecting.xsd",
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="Other"/>'
    b"</xs:schema>",
)


def screener(
    env: Env, screening: Any = None, registry: Registry | None = None, related: Any = None
) -> Screener:
    companies = PostgresCompanyStore(env.worker)
    return Screener(
        PostgresSanctionStore(env.worker), screening or PostgresScreeningStore(env.worker),
        companies, CompanyResolver(companies, registry or Registry()),
        lambda: datetime(2026, 12, 30, 12, tzinfo=UTC), related,
    )  # fmt: skip


@asynccontextmanager
async def restricted(env: Env, tenant: UUID = TENANT_A) -> AsyncIterator[AsyncConnection]:
    """One worker transaction allowed to see the tenant's screening rows."""
    async with (
        connect(env.cluster, "spa_worker", database=DATABASE) as connection,
        connection.begin(),
    ):
        await context.apply(
            connection,
            context.TenantContext(tenant, context.AuthMode.SERVICE, perm_screening=True),
        )
        yield connection


async def count(env: Env, table: str) -> int:
    return int((await env.sql(f"SELECT count(*) FROM spa.{table}"))[0][0])


async def test_loads_follow_the_activation_rule_with_no_rollback(env: Env) -> None:
    assert (await PostgresSanctionStore(env.worker).active()).reason is Reason.NO_ACTIVE_LIST
    a = await loader(env).load(A_28, XSD)
    assert (a.action, a.sequence, a.entries) == (Action.ACTIVATED, 1, 3)
    assert (await loader(env).load(A_28, XSD)).action is Action.NOOP
    assert (await loader(env).load(B_29, XSD)).action is Action.FAILED
    store = PostgresSanctionStore(env.worker)
    assert (await store.active()).reason is Reason.LIST_INVALID
    stale = await loader(env).load(C_27, XSD)
    assert (stale.action, stale.sequence) == (Action.REFUSED_STALE, None)
    again = await loader(env).load(A_28, XSD)
    assert (again.action, again.list_id, again.sequence) == (Action.REACTIVATED, a.list_id, 3)
    assert (await store.active()).list_id == a.list_id
    newer = await loader(env).load(D_30, None)
    assert newer.action is Action.ACTIVATED
    loads = await env.sql(
        "SELECT sequence, previous_sequence, outcome, reason, validation, schema_path "
        "FROM spa.sanction_load ORDER BY sequence"
    )
    assert [tuple(r) for r in loads] == [
        (1, None, "SUCCEEDED", None, "PUBLISHED_SCHEMA", SCHEMA.name),
        (2, 1, "FAILED", "SCHEMA", "PUBLISHED_SCHEMA", SCHEMA.name),
        (3, 2, "SUCCEEDED", None, "PUBLISHED_SCHEMA", SCHEMA.name),
        (4, 3, "SUCCEEDED", None, "FIELDS_ONLY", None),
    ]
    assert (await count(env, "sanction_list"), await count(env, "sanction_entry")) == (2, 6)
    assert newer.list_id is not None
    entry = await store.entries(newer.list_id)
    assert [e.unique_id for e in entry] == ["SYN0001", "SYN0002", "SYN0003"]
    assert entry[0].registration_numbers == ("01234567",) and entry[1].designated_on is None


async def test_the_active_file_failing_its_schema_fails_then_revalidation_reactivates(
    env: Env,
) -> None:
    a = await loader(env).load(A_28, XSD)
    failed = await loader(env).load(A_28, REJECTING)
    assert (failed.action, failed.sequence, failed.reason) == (Action.FAILED, 2, Invalid.SCHEMA)
    store = PostgresSanctionStore(env.worker)
    assert (await store.active()).reason is Reason.LIST_INVALID
    again = await loader(env).load(A_28, XSD)
    assert (again.action, again.list_id, again.sequence) == (Action.REACTIVATED, a.list_id, 3)
    assert (await count(env, "sanction_list"), await count(env, "sanction_entry")) == (1, 3)
    loads = await env.sql("SELECT outcome, reason, schema_path FROM spa.sanction_load ORDER BY 1")
    assert sorted(tuple(r) for r in loads) == [
        ("FAILED", "SCHEMA", "rejecting.xsd"), ("SUCCEEDED", None, SCHEMA.name),
        ("SUCCEEDED", None, SCHEMA.name),
    ]  # fmt: skip


async def test_a_concurrent_load_is_refused_with_nothing_written(env: Env) -> None:
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOAD_LOCK})
        with pytest.raises(ConcurrentWorkError):
            await loader(env).load(A_28, None)
    assert await count(env, "sanction_load") == 0 and await count(env, "sanction_list") == 0


async def test_a_run_writes_results_cases_and_hits_and_a_replay_adds_none(env: Env) -> None:
    ids = await suppliers(env, [TRADING, PAVING])
    await loader(env).load(A_28, None)
    first = await screener(env).screen(TENANT_A, None)
    assert {r.supplier_id: r.result for r in first.results} == {
        ids[TRADING]: Result.POSSIBLE, ids[PAVING]: Result.NOT_SCREENED,
    }  # fmt: skip
    assert (first.new_cases, first.new_hits) == (1, 1)
    again = await screener(env).screen(TENANT_A, None)
    assert (again.new_cases, again.new_hits, again.moved) == (0, 0, 0)
    newer = await loader(env).load(D_30, None)
    third = await screener(env).screen(TENANT_A, None)
    assert (third.new_cases, third.new_hits, third.moved) == (0, 1, 0)
    async with restricted(env) as connection:
        runs = await connection.execute(
            text("SELECT suppliers, possible, not_screened FROM spa.screening_run")
        )
        assert [tuple(r) for r in runs] == [(2, 1, 1)] * 3
        hits = await connection.execute(
            text("SELECT h.list_id, h.score, h.result, h.corroboration, c.version, "
                 "c.head_hit_id = h.id FROM spa.screening_hit h JOIN spa.screening_case c "
                 "ON c.tenant_id = h.tenant_id AND c.id = h.case_id ORDER BY h.created_at")
        )  # fmt: skip
        found = [tuple(r) for r in hits]
    assert [(r[1], r[2], r[3], r[4]) for r in found] == [(Decimal("100.00"), "POSSIBLE", [], 1)] * 2
    assert found[1][0] == newer.list_id and [r[5] for r in found] == [True, False]
    # Identity is pending for both (unlinked); a completed direct check adds nothing.
    expected = [Pending(i, Reason.COMPANY_UNVERIFIED) for i in sorted(ids.values(), key=str)]
    assert await screener(env).pending(TENANT_A) == expected


async def test_a_new_link_on_the_same_list_moves_the_case_to_the_strong_hit(env: Env) -> None:
    ids = await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    await screener(env).screen(TENANT_A, None)
    registry = Registry()
    registry.company("01234567", "SYNTHETIC SANCTIONED TRADING LIMITED")
    companies = PostgresCompanyStore(env.worker)
    linked = await CompanyResolver(companies, registry).verify(
        TENANT_A, ids[TRADING], "01234567", yes
    )
    assert linked.linked is not None
    summary = await screener(env).screen(TENANT_A, None)
    assert (summary.new_hits, summary.moved) == (1, 1)
    async with restricted(env) as connection:
        found = await connection.execute(
            text("SELECT c.version, h.result FROM spa.screening_case c JOIN spa.screening_hit h "
                 "ON h.tenant_id = c.tenant_id AND h.id = c.head_hit_id")
        )  # fmt: skip
        assert [tuple(r) for r in found] == [(2, "STRONG")]
    assert await count(env, "screening_hit") == 2


async def test_related_hits_keep_their_subject_and_standing_and_the_result_its_company(
    env: Env,
) -> None:
    from tests.unit.test_related_screening import DIRECTOR, OWNER, Related

    ids = await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    registry = Registry()
    registry.company("01234567", "SYNTHETIC SANCTIONED TRADING LIMITED")
    companies = PostgresCompanyStore(env.worker)
    await CompanyResolver(companies, registry).verify(TENANT_A, ids[TRADING], "01234567", yes)
    related = Related({"01234567": RelatedParties((DIRECTOR, OWNER), False)})
    summary = await screener(env, registry=registry, related=related).screen(TENANT_A, None)
    [result] = summary.results
    assert (result.result, result.related, result.company_number) == (
        Result.STRONG, (CheckState.COMPLETE, None), "01234567",
    )  # fmt: skip
    async with restricted(env) as connection:
        hits = await connection.execute(
            text("SELECT h.subject_kind, h.subject_key, h.unique_id, h.result, h.relationship, "
                 "h.control_band, h.source_date, c.subject_kind = h.subject_kind "
                 "FROM spa.screening_hit h JOIN spa.screening_case c "
                 "ON c.tenant_id = h.tenant_id AND c.id = h.case_id ORDER BY h.subject_kind")
        )  # fmt: skip
        found = [tuple(r) for r in hits]
        stored = await connection.execute(text("SELECT company_number FROM spa.screening_result"))
        assert [r[0] for r in stored] == ["01234567"]
    assert found == [
        ("OFFICER", DIRECTOR.key, "SYN0003", "STRONG", "director", [], date(2020, 1, 6), True),
        ("PSC", OWNER.key, "SYN0002", "POSSIBLE", OWNER.role, list(OWNER.band),
         date(2021, 4, 6), True),
        ("SUPPLIER", str(ids[TRADING]), "SYN0001", "STRONG", None, [], None, True),
    ]  # fmt: skip
    assert await screener(env, registry=registry, related=related).pending(TENANT_A) == []


async def test_two_appointments_of_one_officer_are_two_cases_and_a_repeat_adds_none(
    env: Env,
) -> None:
    from dataclasses import replace

    from tests.unit.test_related_screening import DIRECTOR, Related

    secretary = replace(DIRECTOR, key="01234567:officer:syn-appt-9", role="secretary")
    ids = await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    registry = Registry()
    registry.company("01234567", "SYNTHETIC SANCTIONED TRADING LIMITED")
    companies = PostgresCompanyStore(env.worker)
    await CompanyResolver(companies, registry).verify(TENANT_A, ids[TRADING], "01234567", yes)
    # The same appointment twice, from a register that repeated it: one case, not a clash.
    related = Related({"01234567": RelatedParties((DIRECTOR, secretary, DIRECTOR), False)})
    first = await screener(env, registry=registry, related=related).screen(TENANT_A, None)
    assert first.new_cases == 3  # the supplier's own, the director's and the secretary's
    async with restricted(env) as connection:
        rows = await connection.execute(
            text("SELECT h.relationship FROM spa.screening_hit h "
                 "WHERE h.subject_kind = 'OFFICER' ORDER BY h.relationship")
        )  # fmt: skip
        assert [r[0] for r in rows] == ["director", "secretary"]
    again = await screener(env, registry=registry, related=related).screen(TENANT_A, None)
    assert (again.new_cases, again.new_hits) == (0, 0)
    assert await count(env, "screening_case") == 3


async def test_a_different_agreeing_number_is_kept_and_moves_the_case_once(env: Env) -> None:
    ids = await suppliers(env, [TRADING])
    listed = Designation(
        "SYN1", ("SYNTHETIC SANCTIONED TRADING",), registration_numbers=("01234567", "07654321")
    )
    await loader(env).load(ListFile("28/12/2026", [listed]).xml(), None)
    registry = Registry()
    for number in ("01234567", "07654321"):
        registry.company(number, "SYNTHETIC SANCTIONED TRADING LIMITED")
    resolver = CompanyResolver(PostgresCompanyStore(env.worker), registry)
    await resolver.verify(TENANT_A, ids[TRADING], "01234567", yes)
    await screener(env).screen(TENANT_A, None)
    await resolver.verify(TENANT_A, ids[TRADING], "07654321", yes)
    moved = await screener(env).screen(TENANT_A, None)
    again = await screener(env).screen(TENANT_A, None)
    assert ((moved.new_hits, moved.moved), (again.new_hits, again.moved)) == ((1, 1), (0, 0))
    async with restricted(env) as connection:
        found = await connection.execute(
            text("SELECT h.result, h.agreed, c.version, c.head_hit_id = h.id "
                 "FROM spa.screening_hit h JOIN spa.screening_case c "
                 "ON c.tenant_id = h.tenant_id AND c.id = h.case_id ORDER BY h.created_at")
        )  # fmt: skip
        assert [tuple(r) for r in found] == [
            ("STRONG", [["COMPANY_NUMBER", "01234567"]], 2, False),
            ("STRONG", [["COMPANY_NUMBER", "07654321"]], 2, True),
        ]


@pytest.mark.parametrize("replaced", ["valid", "failed"])
async def test_a_run_against_a_replaced_list_writes_nothing(env: Env, replaced: str) -> None:
    await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    await screener(env).screen(TENANT_A, None)

    async def meanwhile() -> None:
        if replaced == "valid":
            await loader(env).load(E_30, None)
            await screener(env).screen(TENANT_A, None)
        else:
            await loader(env).load(B_29, XSD)

    stale = screener(env, Paused(PostgresScreeningStore(env.worker), meanwhile))
    with pytest.raises(SupersededRunError):
        await stale.screen(TENANT_A, None)
    runs = 2 if replaced == "valid" else 1
    assert (await count(env, "screening_run"), await count(env, "screening_hit")) == (runs, runs)
    async with restricted(env) as connection:
        head = await connection.execute(
            text("SELECT c.version, h.list_id = (SELECT list_id FROM spa.sanction_load "
                 "WHERE list_id IS NOT NULL ORDER BY sequence DESC LIMIT 1) "
                 "FROM spa.screening_case c JOIN spa.screening_hit h "
                 "ON h.tenant_id = c.tenant_id AND h.id = c.head_hit_id")
        )  # fmt: skip
        assert [tuple(r) for r in head] == [(runs, True)]  # the newest list's hit stays head


async def test_a_run_cannot_publish_while_a_load_holds_the_lock(env: Env) -> None:
    await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOAD_LOCK})
        with pytest.raises(ConcurrentWorkError):
            await screener(env).screen(TENANT_A, None)
    assert await count(env, "screening_run") == 0


async def test_pending_moves_from_the_old_failure_to_the_active_list(env: Env) -> None:
    ids = await suppliers(env, [TRADING])
    await screener(env).screen(TENANT_A, None)  # NO_ACTIVE_LIST
    await loader(env).load(A_28, None)
    unverified = Pending(ids[TRADING], Reason.COMPANY_UNVERIFIED)
    assert await screener(env).pending(TENANT_A) == [
        unverified, Pending(ids[TRADING], Reason.DIRECT_NOT_RUN),
    ]  # fmt: skip
    await screener(env).screen(TENANT_A, None)
    assert await screener(env).pending(TENANT_A) == [unverified]


async def test_a_run_with_no_active_list_records_not_screened_and_opens_no_case(env: Env) -> None:
    ids = await suppliers(env, [TRADING])
    summary = await screener(env).screen(TENANT_A, None)
    [result] = summary.results
    assert (result.result, result.direct[1]) == (Result.NOT_SCREENED, Reason.NO_ACTIVE_LIST)
    assert await count(env, "screening_case") == 0 and await count(env, "screening_run") == 1
    assert Pending(ids[TRADING], Reason.NO_ACTIVE_LIST) in await screener(env).pending(TENANT_A)


async def test_screening_rows_need_the_permission_and_stay_in_their_tenant(env: Env) -> None:
    await suppliers(env, [TRADING])
    await suppliers(env, [TRADING], tenant=TENANT_B)
    await loader(env).load(A_28, None)
    await screener(env).screen(TENANT_A, None)
    tables = ("screening_run", "screening_result", "screening_case", "screening_hit")
    async with env.worker_transaction(TENANT_A) as plain:
        for table in tables:
            n = (await plain.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar_one()
            assert n == 0, f"{table} visible without the screening permission"
    async with restricted(env, TENANT_B) as other:
        for table in tables:
            n = (await other.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar_one()
            assert n == 0, f"{table} visible to another tenant"
    async with restricted(env, TENANT_A) as mine:
        n = (await mine.execute(text("SELECT count(*) FROM spa.screening_case"))).scalar_one()
        assert n == 1
    # The app reads them for review, but only with the screening permission.
    reviewer = context.TenantContext(TENANT_A, context.AuthMode.MEMBER, perm_screening=True)
    member = context.TenantContext(TENANT_A, context.AuthMode.MEMBER, perm_screening=False)
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        await context.apply(app, reviewer)
        listed = await app.execute(text("SELECT count(*) FROM spa.sanction_entry"))
        assert listed.scalar_one() == 3  # the shared list is readable
        seen = await app.execute(text("SELECT count(*) FROM spa.screening_case"))
        assert seen.scalar_one() == 1
        await context.apply(app, member)
        for table in tables:
            n = (await app.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar_one()
            assert n == 0, f"{table} visible to the app without the screening permission"


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE spa.screening_hit SET score = 90",
        "DELETE FROM spa.screening_hit",
        "UPDATE spa.screening_result SET hits = 0",
        "UPDATE spa.screening_run SET suppliers = 0",
        "DELETE FROM spa.screening_case",
        "UPDATE spa.screening_case SET version = version + 2",
        "UPDATE spa.screening_case SET version = version - 1",
        "UPDATE spa.screening_case SET restricted_class = 'STANDARD'",
        # A status changes only with the decision recorded for that version.
        "UPDATE spa.screening_case SET status = 'CONFIRMED'",
        "UPDATE spa.screening_case SET status = 'FALSE_POSITIVE'",
    ],
)
async def test_the_schema_refuses_rewrites_of_screening_evidence(env: Env, statement: str) -> None:
    await suppliers(env, [TRADING])
    await loader(env).load(A_28, None)
    await screener(env).screen(TENANT_A, None)
    with pytest.raises(DBAPIError):
        async with restricted(env) as connection:
            await connection.execute(text(statement))
    assert await count(env, "screening_hit") == 1


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE spa.sanction_entry SET names = ARRAY['X']",
        "DELETE FROM spa.sanction_entry",
        "UPDATE spa.sanction_list SET entries = 1",
        "UPDATE spa.sanction_load SET outcome = 'FAILED', reason = 'FIELDS', list_id = NULL",
        "DELETE FROM spa.sanction_load",
    ],
)
async def test_the_shared_list_is_immutable(env: Env, statement: str) -> None:
    await loader(env).load(A_28, None)
    with pytest.raises(DBAPIError):
        async with env.worker_transaction(TENANT_A) as connection:
            await connection.execute(text(statement))
    assert await count(env, "sanction_entry") == 3


async def test_payments_on_or_after_designation_are_summed_for_the_supplier(env: Env) -> None:
    ids = await suppliers(env, [TRADING])
    store = PostgresScreeningStore(env.worker)
    paid = await store.paid_since(TENANT_A, ids[TRADING], date(2022, 3, 1))
    assert (paid.payments, paid.total) == (1, Decimal("1250.00"))
    later = await store.paid_since(TENANT_A, ids[TRADING], date(2026, 9, 3))
    assert (later.payments, later.total) == (0, Decimal(0))
    elsewhere = await store.paid_since(TENANT_B, ids[TRADING], date(2022, 3, 1))
    assert elsewhere.payments == 0


async def test_the_configured_statement_limit_applies_to_bulk_work(env: Env) -> None:
    with pytest.raises(DBAPIError) as caught:
        async with bulk(env.worker, BulkLimits(overall=10, statement=0.2)) as connection:
            await connection.execute(text("SELECT pg_sleep(2)"))
    assert getattr(caught.value.orig, "sqlstate", "") == "57014"  # statement timeout
