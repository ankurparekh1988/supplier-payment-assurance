"""Evidence provenance through the real API: published, synthetic, mixed and unknown records.

Each payment's class comes from its own pinned manifest's licence (migration 0012), never
from the tenant, the supplier, the source key or the month's current version.
"""

# The API fixture is imported from the case API tests; each test names it as a parameter.
# ruff: noqa: F811

from dataclasses import replace
from datetime import date
from importlib import import_module
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from spa.adapters.councils.leeds import SPEC as LEEDS
from spa.adapters.councils.synthetic import SPEC as SYNTHETIC
from spa.app.ingest import Licence
from spa.db import context
from tests.integration.db.case_env import THREE, builder, cases, covered_world, line, published
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.people import ANALYST
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_cases_api import ApiEnv, api, signed_in  # noqa: F401

require_database()
pytestmark = pytest.mark.integration

OCTOBER = date(2026, 10, 1)
# The migration's module name starts with its number, so it is imported by name.
PUBLISHED_LICENCES = import_module(
    "spa.db.migrations.versions.0012_case_provenance"
).PUBLISHED_LICENCES
# A licence nobody verified: not synthetic, and no https page stating it.
UNVERIFIED = replace(
    LEEDS,
    licence=Licence(
        licence="unverified",
        evidence_url="local:unverified",
        attribution="Unverified test records.",
        publisher_statement="None.",
    ),
)


# A licence nobody recognises, stated at an https page: the page alone proves nothing.
UNRECOGNISED = replace(
    LEEDS,
    licence=Licence(
        licence="unverified",
        evidence_url="https://example.org/licence",
        attribution="Unverified test records.",
        publisher_statement="None.",
    ),
)


async def _built(api: ApiEnv, **world: Any) -> list[Any]:
    await covered_world(api.data, world.pop("september", THREE), **world)
    result = await builder(api.data).run(TENANT_A)
    assert result.outcome.value == "SEALED", result
    return await cases(api.data)


async def _read(api: ApiEnv, case_id: UUID) -> tuple[str, str, list[str], str | None]:
    """The case's class in the list and the detail, its members' classes, the summary's."""
    analyst = await signed_in(api, ANALYST)
    [item] = [
        i for i in (await analyst.get("/api/v1/cases", TENANT_A)).json()["items"]
        if i["id"] == str(case_id)
    ]  # fmt: skip
    detail = (await analyst.get(f"/api/v1/cases/{case_id}", TENANT_A)).json()["case"]
    members = (await analyst.get(f"/api/v1/cases/{case_id}/members", TENANT_A)).json()["items"]
    summary = (await analyst.get("/api/v1/cases/summary", TENANT_A)).json()
    return (
        item["provenance"],
        detail["provenance"],
        [m["provenance"] for m in members],
        summary["provenance"],
    )


async def _as_app(env: Env, sql: str, tenant: UUID | None, **params: Any) -> list[Any]:
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        if tenant is not None:
            await context.apply(app, context.TenantContext(tenant, context.AuthMode.MEMBER))
        return list(await app.execute(text(sql), params))


async def test_synthetic_records_read_as_synthetic_everywhere(api: ApiEnv) -> None:
    [case] = await _built(api)
    item, detail, members, summary = await _read(api, case.id)
    assert (item, detail, summary) == ("SYNTHETIC", "SYNTHETIC", "SYNTHETIC")
    assert members == ["SYNTHETIC"] * 3


async def test_published_records_read_as_published(api: ApiEnv) -> None:
    [case] = await _built(api, spec_of=lambda _: LEEDS)
    item, detail, members, summary = await _read(api, case.id)
    assert (item, detail, summary) == ("PUBLISHED", "PUBLISHED", "PUBLISHED")
    assert members == ["PUBLISHED"] * 3


async def test_a_case_across_a_published_and_a_synthetic_month_is_mixed(api: ApiEnv) -> None:
    # The original is in synthetic September; its copy in published October.
    september = [line(1, "Acme Widgets Ltd", "1250.00", "29/09/2026")]
    october = {OCTOBER: [line(2, "Acme Widgets Ltd", "1250.00", "02/10/2026")]}
    [case] = await _built(
        api, september=september, others=october,
        spec_of=lambda p: LEEDS if p == OCTOBER else SYNTHETIC,
    )  # fmt: skip
    item, detail, members, summary = await _read(api, case.id)
    assert (item, detail, summary) == ("MIXED", "MIXED", "MIXED")
    # Each payment keeps its own class: original first (September), then the copy.
    assert members == ["SYNTHETIC", "PUBLISHED"]


async def test_unverified_provenance_is_unknown_never_published(api: ApiEnv) -> None:
    [case] = await _built(api, spec_of=lambda p: UNVERIFIED if p == SEPTEMBER else LEEDS)
    item, detail, members, summary = await _read(api, case.id)
    assert (item, detail, summary) == ("UNKNOWN", "UNKNOWN", "UNKNOWN")
    assert members == ["UNKNOWN"] * 3


async def test_an_unrecognised_licence_at_an_https_page_is_unknown_never_published(
    api: ApiEnv,
) -> None:
    [case] = await _built(api, spec_of=lambda p: UNRECOGNISED if p == SEPTEMBER else LEEDS)
    item, detail, members, summary = await _read(api, case.id)
    assert (item, detail, summary) == ("UNKNOWN", "UNKNOWN", "UNKNOWN")
    assert members == ["UNKNOWN"] * 3


def test_every_published_source_licence_is_one_the_classifier_recognises() -> None:
    # A new council adapter with another open licence must be added to the migration's
    # list on purpose; until then its records read as UNKNOWN, never PUBLISHED.
    assert LEEDS.licence.licence in PUBLISHED_LICENCES
    assert SYNTHETIC.licence.licence not in PUBLISHED_LICENCES


async def test_a_matched_credit_is_classified_with_the_case(api: ApiEnv) -> None:
    # The original is in synthetic September; the credit that reverses it, and the later
    # copy, are in published October (the credit precedes the copy, so it reverses only
    # the original).
    september = [line(1, "Acme Widgets Ltd", "5000.00", "30/09/2026")]
    october = {
        OCTOBER: [
            line(2, "Acme Widgets Ltd", "-5000.00", "01/10/2026"),
            line(3, "Acme Widgets Ltd", "5000.00", "02/10/2026"),
        ]
    }
    [case] = await _built(
        api, september=september, others=october,
        spec_of=lambda p: LEEDS if p == OCTOBER else SYNTHETIC,
    )  # fmt: skip
    [credit] = await api.sql(
        "SELECT credit_payment_id AS id FROM spa.case_payment WHERE case_id = :c "
        "AND credit_payment_id IS NOT NULL",
        c=case.id,
    )
    rows = await _as_app(
        api.data, "SELECT payment_id, provenance FROM spa.case_provenance(:c, :r)", TENANT_A,
        c=case.id, r=case.revision_no,
    )  # fmt: skip
    classes = {r.payment_id: r.provenance for r in rows}
    assert len(classes) == 3 and classes[credit.id] == "PUBLISHED"
    item, _, members, _ = await _read(api, case.id)
    assert (item, members) == ("MIXED", ["SYNTHETIC", "PUBLISHED"])


async def test_provenance_is_pinned_to_the_evidence_a_case_was_built_from(api: ApiEnv) -> None:
    [case] = await _built(api)
    # September is republished as a council month. The first case is superseded but keeps
    # the synthetic records it was built from; the case built from the new version is
    # published, though both carry the same source key.
    await published(api.data, [*THREE, line(4, "Other Ltd", "5.00", "09/09/2026")], spec=LEEDS)
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    analyst = await signed_in(api, ANALYST)
    old = (await analyst.get(f"/api/v1/cases/{case.id}", TENANT_A)).json()["case"]
    assert (old["status"], old["provenance"]) == ("SUPERSEDED", "SYNTHETIC")
    old_members = (await analyst.get(f"/api/v1/cases/{case.id}/members", TENANT_A)).json()
    assert {m["provenance"] for m in old_members["items"]} == {"SYNTHETIC"}
    [new] = [c for c in await cases(api.data) if c.id != case.id]
    detail = (await analyst.get(f"/api/v1/cases/{new.id}", TENANT_A)).json()["case"]
    assert detail["provenance"] == "PUBLISHED"
    assert {s["code"] for s in detail["sources"]} == {s["code"] for s in old["sources"]}


async def test_another_tenants_case_or_no_context_gives_nothing(api: ApiEnv) -> None:
    [case] = await _built(api)
    sql = "SELECT * FROM spa.case_provenance(:c, :r)"
    params = {"c": case.id, "r": case.revision_no}
    assert len(await _as_app(api.data, sql, TENANT_A, **params)) == 3
    assert await _as_app(api.data, sql, TENANT_B, **params) == []
    assert await _as_app(api.data, sql, None, **params) == []
    [other] = await _as_app(api.data, "SELECT spa.evidence_provenance() AS p", TENANT_B)
    assert other.p is None  # tenant B has no build
    [none] = await _as_app(api.data, "SELECT spa.evidence_provenance() AS p", None)
    assert none.p is None
