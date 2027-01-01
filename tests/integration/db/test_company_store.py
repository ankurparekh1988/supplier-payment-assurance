"""Supplier identity evidence against real PostgreSQL, as the real worker login (SPA-15).

The use cases run on the Postgres store with a scripted Companies House; the schema's
own guards are then tried directly as the worker, and the app login's reads checked.
"""

from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.screening import (
    CheckState,
    CompanyResolver,
    ConcurrentLinkError,
    Link,
    Method,
    Outcome,
    Pending,
    Profile,
    Reason,
)
from spa.app.suppliers import Resolver
from spa.db import context
from spa.db.screening import PostgresCompanyStore
from spa.db.suppliers import PostgresSupplierStore
from spa.domain.supplier_names import fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database
from tests.unit.test_company_resolution import Registry

require_database()
pytestmark = pytest.mark.integration

GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)


async def suppliers(env: Env, names: list[str], tenant: UUID = TENANT_A) -> dict[str, UUID]:
    """Publish one month with these beneficiaries; return each spelling's supplier."""
    rows = [row(i + 1, beneficiary=name) for i, name in enumerate(names)]
    staged = await env.ingestor(download(csv_bytes(rows))).run(tenant, SEPTEMBER)
    assert staged.manifest_id is not None
    assert (await env.normalizer().run(tenant, staged.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, fingerprint())
    assert (await resolver.run(tenant, staged.manifest_id)).ok
    found = await env.sql(
        "SELECT a.exact_name, s.id FROM spa.supplier_alias a JOIN spa.supplier s "
        "ON s.tenant_id = a.tenant_id AND s.origin_key = a.name_key WHERE a.tenant_id = :t",
        t=tenant,
    )
    return {r.exact_name: r.id for r in found}


def resolver(env: Env, registry: Registry) -> CompanyResolver:
    return CompanyResolver(PostgresCompanyStore(env.worker), registry)


async def yes(_: Profile) -> bool:
    return True


async def refused(env: Env, statement: str, tenant: UUID = TENANT_A, **params: Any) -> str:
    with pytest.raises(DBAPIError) as caught:
        await env.as_worker(statement, tenant, **params)
    return str(getattr(caught.value.orig, "sqlstate", ""))


async def test_search_verify_and_unlink_persist_as_immutable_versions(env: Env) -> None:
    ids = await suppliers(env, ["Acme Widgets Ltd", "Beta Paving Ltd", "J Smith"])
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED", incorporated=date(2010, 1, 4))
    registry.company("07654321", "BETA PAVING LIMITED")
    r = resolver(env, registry)
    auto = await r.search(TENANT_A, ids["Acme Widgets Ltd"])
    assert auto.linked is not None and auto.linked.method is Method.AUTO_EXACT_CURRENT
    confirmed = await r.verify(TENANT_A, ids["Beta Paving Ltd"], "07654321", yes)
    assert confirmed.linked is not None
    [profile] = await env.sql(
        "SELECT company_number, company_name, raw_status, incorporated_on, previous_names, "
        "response_sha256, candidates, incomplete FROM spa.company_check "
        "WHERE supplier_id = :s AND kind = 'PROFILE'",
        s=ids["Acme Widgets Ltd"],
    )
    assert (profile.company_number, profile.raw_status, profile.incorporated_on) == (
        "01234567",
        "active",
        date(2010, 1, 4),
    )
    assert profile.previous_names == [] and profile.candidates == [] and not profile.incomplete
    [search] = await env.sql(
        "SELECT outcome, candidates FROM spa.company_check WHERE supplier_id = :s "
        "AND kind = 'SEARCH'",
        s=ids["Acme Widgets Ltd"],
    )
    assert search.outcome == "FOUND"
    assert search.candidates[0]["number"] == "01234567" and search.candidates[0]["exact"]
    assert await r.unlink(TENANT_A, ids["Acme Widgets Ltd"]) == Link(2, False)
    history = await env.sql(
        "SELECT version, action, method FROM spa.supplier_company WHERE supplier_id = :s "
        "ORDER BY version",
        s=ids["Acme Widgets Ltd"],
    )
    assert [tuple(h) for h in history] == [(1, "LINK", "AUTO_EXACT_CURRENT"), (2, "UNLINK", None)]
    # The non-company supplier is never pending; the unlinked one is.
    assert await r.pending(TENANT_A) == [
        Pending(ids["Acme Widgets Ltd"], Reason.COMPANY_UNVERIFIED)
    ]
    counts = await r.counts(TENANT_A)
    assert (counts.suppliers, counts.not_applicable, counts.linked) == (
        3,
        1,
        {"OPERATOR_CONFIRMED": 1},
    )
    for table in ("company_check", "supplier_company"):
        assert await refused(env, f"DELETE FROM spa.{table}") == "42501"
        assert await refused(env, f"UPDATE spa.{table} SET tenant_id = tenant_id") == "42501"
        with pytest.raises(DBAPIError) as caught:
            await env.sql(f"DELETE FROM spa.{table}")
        assert "is immutable" in str(caught.value)


async def test_failures_are_recorded_without_a_digest_and_stay_pending(env: Env) -> None:
    ids = await suppliers(env, ["Acme Widgets Ltd"])
    registry = Registry(failure=Reason.CH_RATE_LIMITED)
    r = resolver(env, registry)
    result = await r.search(TENANT_A, ids["Acme Widgets Ltd"])
    assert result.outcome is Outcome.CH_RATE_LIMITED
    [check] = await env.sql("SELECT outcome, response_sha256 FROM spa.company_check")
    assert (check.outcome, check.response_sha256) == ("CH_RATE_LIMITED", None)
    assert await r.pending(TENANT_A) == [Pending(ids["Acme Widgets Ltd"], Reason.CH_RATE_LIMITED)]


async def test_identical_names_in_two_tenants_stay_apart(env: Env) -> None:
    a = (await suppliers(env, ["Acme Widgets Ltd"]))["Acme Widgets Ltd"]
    b = (await suppliers(env, ["Acme Widgets Ltd"], TENANT_B))["Acme Widgets Ltd"]
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(env, registry)
    await r.search(TENANT_A, a)
    assert (await r.identity(TENANT_A, a)).state is CheckState.COMPLETE
    assert (await r.identity(TENANT_B, b)).reason is Reason.COMPANY_UNVERIFIED
    # Tenant B's worker context sees none of tenant A's evidence, by id or count.
    async with env.worker_transaction(TENANT_B) as worker:
        for table in ("company_check", "supplier_company"):
            seen = await worker.execute(text(f"SELECT count(*) FROM spa.{table}"))
            assert seen.scalar_one() == 0
    # And can't cite it: a link to tenant A's profile check from tenant B is refused.
    [check] = await env.sql("SELECT id FROM spa.company_check WHERE kind = 'PROFILE'")
    insert = (
        "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, method, "
        "company_number, profile_check_id, rule_version, restricted_class) VALUES (:t, :s, 1, "
        "'LINK', 'OPERATOR_CONFIRMED', '01234567', :c, 'screen-name/1', 'STANDARD')"
    )
    assert await refused(env, insert, TENANT_B, t=TENANT_B, s=b, c=check.id) == "23503"


async def test_the_schema_refuses_links_the_rules_forbid(env: Env) -> None:
    ids = await suppliers(env, ["Acme Widgets Ltd", "Beta Paving Ltd"])
    acme, beta = ids["Acme Widgets Ltd"], ids["Beta Paving Ltd"]
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED")
    r = resolver(env, registry)
    await r.verify(TENANT_A, acme, "01234567", lambda _: _false())
    [check] = await env.sql("SELECT id FROM spa.company_check WHERE kind = 'PROFILE'")
    search_id = uuid4()
    await env.as_worker(
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "query, candidates, incomplete, response_sha256, restricted_class) VALUES (:t, :id, :s, "
        "'SEARCH', 'NOT_FOUND', 'screen-name/1', 'Acme', '[]', false, repeat('a', 64), "
        "'STANDARD')",
        t=TENANT_A, id=search_id, s=acme,
    )  # fmt: skip
    insert = (
        "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, method, "
        "company_number, profile_check_id, rule_version, restricted_class) VALUES (:t, :s, :v, "
        ":a, :m, :n, :c, 'screen-name/1', :class)"
    )
    base = {"t": TENANT_A, "s": acme, "v": 1, "a": "LINK", "m": "OPERATOR_CONFIRMED",
            "n": "01234567", "c": check.id, "class": "STANDARD"}  # fmt: skip
    # Company evidence is fixed STANDARD: SCREENING is refused, by the screening policy
    # (the worker holds no screening permission) or the fixed-class check.
    assert await refused(env, insert, **{**base, "class": "SCREENING"}) in {"42501", "23514"}
    # Another supplier's profile, a search instead of a profile, or another number.
    assert await refused(env, insert, **{**base, "s": beta}) == "23503"
    assert await refused(env, insert, **{**base, "c": search_id}) == "23503"
    assert await refused(env, insert, **{**base, "n": "07654321"}) == "23503"
    # An unlink first, a gap in versions, an automatic link after version 1.
    unlink = {**base, "a": "UNLINK", "m": None, "n": None, "c": None}
    assert await refused(env, insert, **unlink) == "P0001"
    assert await refused(env, insert, **{**base, "v": 2}) == "23503"
    await env.as_worker(insert, **base)
    assert await refused(env, insert, **{**base, "v": 3}) == "23503"  # skips version 2
    await env.as_worker(insert, **{**unlink, "v": 2})
    assert await refused(env, insert, **{**base, "v": 3, "m": "AUTO_EXACT_CURRENT"}) == "23514"
    # An unlink after an unlink.
    assert await refused(env, insert, **{**unlink, "v": 3}) == "P0001"
    # A found profile carries its facts; a search carries no profile facts.
    profile_without_number = (
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "candidates, incomplete, response_sha256, restricted_class) VALUES (:t, :id, :s, "
        "'PROFILE', 'FOUND', 'screen-name/1', '[]', false, repeat('a', 64), 'STANDARD')"
    )
    assert await refused(env, profile_without_number, t=TENANT_A, id=uuid4(), s=acme) == "23514"
    failed_with_digest = (
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "candidates, incomplete, response_sha256, restricted_class) VALUES (:t, :id, :s, "
        "'SEARCH', 'CH_UNAVAILABLE', 'screen-name/1', '[]', false, repeat('a', 64), 'STANDARD')"
    )
    assert await refused(env, failed_with_digest, t=TENANT_A, id=uuid4(), s=acme) == "23514"


async def test_a_racing_link_writer_is_refused_with_nothing_written(env: Env) -> None:
    ids = await suppliers(env, ["Acme Widgets Ltd"])
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED")
    store = PostgresCompanyStore(env.worker)
    first = await resolver(env, registry).verify(TENANT_A, ids["Acme Widgets Ltd"], "01234567", yes)
    assert first.linked is not None
    with pytest.raises(ConcurrentLinkError):
        await store.write_link(TENANT_A, ids["Acme Widgets Ltd"], first.linked)
    assert len(await env.sql("SELECT 1 FROM spa.supplier_company")) == 1


async def test_the_app_reads_company_evidence_but_never_writes_it(env: Env) -> None:
    ids = await suppliers(env, ["Acme Widgets Ltd"])
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED")
    await resolver(env, registry).search(TENANT_A, ids["Acme Widgets Ltd"])
    member = context.TenantContext(TENANT_A, context.AuthMode.MEMBER)
    async with connect(env.cluster, "spa_app", database=DATABASE) as app:
        async with app.begin():
            await context.apply(app, member)
            for table in ("company_check", "supplier_company"):
                n = (await app.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar_one()
                assert n > 0
            # Only the spelling-to-supplier path of the supplier tables.
            spelled = await app.execute(text("SELECT exact_name, name_key FROM spa.supplier_alias"))
            assert [r.exact_name for r in spelled] == ["Acme Widgets Ltd"]
        for statement in (
            "SELECT first_manifest_id FROM spa.supplier_alias",
            "SELECT created_at FROM spa.supplier",
            "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, "
            "rule_version, restricted_class) VALUES (gen_random_uuid(), gen_random_uuid(), 1, "
            "'UNLINK', 'screen-name/1', 'STANDARD')",
            "DELETE FROM spa.company_check",
        ):
            with pytest.raises(DBAPIError) as caught:
                async with app.begin():
                    await context.apply(app, member)
                    await app.execute(text(statement))
            assert getattr(caught.value.orig, "sqlstate", "") == "42501", statement


async def _false() -> bool:
    return False
