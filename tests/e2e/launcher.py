"""Test-only e2e server: the real API and UI on a disposable database, with test sign-in.

Never part of the image (the Dockerfile copies ``src/`` only) and never part of
``create_app``: the ``/__e2e`` routes exist only on the app this module composes around
it. It binds loopback only and refuses to start unless the disposable test cluster is
opted in. Tokens are minted locally by ``tests.tokens.Issuer``; every server rule
(sessions, step-up, freshness, roles, versions, idempotency) is the real one.

Run: ``uv run python -m tests.e2e.launcher --port 8765 --dist web/dist-e2e``

``--entra`` is the owner's local sign-in check instead: the product build (built with
real ``VITE_ENTRA_*`` values), real Microsoft sign-in verified against the real keys, the
same disposable database with the two-case world, and the person named by
``SPA_E2E_MEMBER_OID`` as an assurance analyst. No ``/__e2e`` routes in that mode.
"""

import argparse
import os
import secrets
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from uuid import UUID, uuid4

import httpx
import uvicorn
from fastapi import APIRouter, FastAPI, HTTPException
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.entra import (
    FETCH_BUDGET_SECONDS,
    EntraConfig,
    EntraVerifier,
    https_fetch,
    issuer,
)
from spa.adapters.uksl import parse_file
from spa.api.app import create_app
from spa.app.anomaly_cases import AnomalyCaseService
from spa.app.cases import CaseService
from spa.app.identity import IDLE_LIMIT, IdentityService, Pseudonyms
from spa.app.investigations import InvestigationService
from spa.app.rate_limit import StepUpLimiter
from spa.app.sanctions import ListLoader, Screener
from spa.app.screening import CompanyResolver
from spa.db.auth_store import PostgresAuthStore
from spa.db.sanctions import PostgresSanctionStore, PostgresScreeningStore
from spa.db.screening import PostgresCompanyStore
from tests.e2e.worker import work
from tests.integration.db.anomaly_env import link, profile, runner, supplier_of
from tests.integration.db.anomaly_env import world as anomaly_months
from tests.integration.db.case_env import GATE, THREE, TWO_CASES, builder, covered_world, line
from tests.integration.db.case_env import published as publish
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    open_env,
    prepare_ingest_db,
)
from tests.integration.db.people import (
    ADMIN,
    ANALYST,
    ANALYST_2,
    ANALYST_B,
    APPROVER,
    AUDITOR,
    CLERK,
    REVIEWER,
    seed_member,
    seed_people,
)
from tests.integration.db.support import (
    Cluster,
    connect,
    new_passwords,
    require_disposable_cluster,
    run,
)
from tests.tokens import DIRECTORY, Issuer, access_claims, id_claims, verifier
from tests.unit.test_company_resolution import Registry
from tests.unit.uksl_xml import sample

# Not ...0009: that is the tenant B compliance reviewer in the shared people seed.
MOVER = UUID("22000000-0000-4000-8000-00000000000a")
"""An analyst whose one live membership a test can move from tenant A to tenant B."""

PEOPLE: dict[str, UUID] = {
    "analyst": ANALYST,
    "analyst2": ANALYST_2,
    "approver": APPROVER,
    "auditor": AUDITOR,
    "admin": ADMIN,
    "clerk": CLERK,
    "reviewer": REVIEWER,
    "analyst_b": ANALYST_B,
    "mover": MOVER,
}
"""The seeded people a test can sign in as, by name; each has one live membership."""

World = Literal["two-cases", "stale", "partial", "none", "screening", "anomalies"]


class ResetRequest(BaseModel):
    """Which world to rebuild; ``other_tenant`` also builds one case in tenant B."""

    world: World = "two-cases"
    other_tenant: bool = False


class SessionRequest(BaseModel):
    """Sign a person in server-side; ``stale`` is past the fresh window, ``expired`` idle."""

    person: str
    state: Literal["fresh", "stale", "expired"] = "fresh"


class WorkRequest(BaseModel):
    """Run the worker once; without ``agent`` it has none, as the deployed worker does."""

    agent: bool = True


class QueriesRequest(BaseModel):
    """Record ``count`` budget-holder queries on one case, as a second analyst."""

    case: UUID
    count: int = 25


class StepUpRequest(BaseModel):
    """The interactive sign-in carrying the server's nonce."""

    person: str
    nonce: str


@dataclass
class Signer:
    """Mints tokens the way Entra would, one sign-in session per person."""

    provider: Issuer
    sids: dict[str, str] = field(default_factory=dict)
    signed_in_at: dict[str, int] = field(default_factory=dict)

    def _own(self, name: str) -> dict[str, Any]:
        if name not in PEOPLE:
            raise HTTPException(404, "no such person")
        sid = self.sids.setdefault(name, f"sid-{uuid4()}")
        return {"oid": str(PEOPLE[name]), "sid": sid, "tid": str(DIRECTORY),
                "iss": issuer(DIRECTORY)}  # fmt: skip

    def access(self, name: str) -> str:
        """Return an access token from the person's latest sign-in."""
        own = self._own(name)
        at = self.signed_in_at.setdefault(name, int(time.time()) - 10)
        claims = access_claims(**own, auth_time=at, iat=at - 299, nbf=at - 299)
        return self.provider.sign(claims)

    def sign_in(self, name: str, nonce: str) -> tuple[str, str]:
        """Record a new interactive sign-in and return its access and ID tokens."""
        own = self._own(name)
        # Strictly newer than the last one: the server only moves a session forward.
        at = max(int(time.time()) - 5, self.signed_in_at.get(name, 0) + 1)
        self.signed_in_at[name] = at
        return self.access(name), self.provider.sign(id_claims(nonce, at, **own))


_KEY = secrets.token_bytes(40)
"""A per-run pseudonym key: audit pseudonyms from this disposable run mean nothing later."""


class _Probe:
    async def check(self) -> None:
        return None


# The representative demo tenants' names (owner mapping, 2026-12-15). Each is set on the
# tenant itself, as an operator would; the UI reads it from /me, never from a source.
# Kent (Representative Demo) arrives with its own tenant when Kent's data does.
DEMO_TENANT_NAMES = {
    TENANT_A: "Leeds (Representative Demo)",
    TENANT_B: "Camden (Representative Demo)",
}


async def name_tenant(cluster: Cluster) -> None:
    """Give each demo tenant its organisation name, as an operator would."""
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for tenant, name in DEMO_TENANT_NAMES.items():
            await admin.execute(
                text("UPDATE spa.tenant SET display_name = :n WHERE id = :t"),
                {"n": name, "t": tenant},
            )


# PostgreSQL's "deadlock detected".
_DEADLOCK = "40P01"


async def retry_deadlock[T](step: Callable[[], Awaitable[T]], attempts: int = 3) -> T:
    """Run a step again when the database broke a deadlock by cancelling it.

    The reset's TRUNCATE takes exclusive locks; a page closed by the previous test may
    still be finishing a read, and the database cancels one of the two. The read ends in
    milliseconds, so a fresh attempt succeeds.

    Args:
        step (Callable[[], Awaitable[T]]): One whole transaction, safe to repeat.
        attempts (int): How many times to try in all.

    Returns:
        T: What the step returned.

    Raises:
        DBAPIError: Any other database error, or a deadlock on every attempt.
    """
    for attempt in range(1, attempts + 1):
        try:
            return await step()
        except DBAPIError as error:
            if getattr(error.orig, "sqlstate", None) != _DEADLOCK or attempt == attempts:
                raise
    raise AssertionError("unreachable")


async def seed_mover(cluster: Cluster) -> None:
    """Give the mover a live membership in tenant A and a revoked one in tenant B, once."""
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        found = await admin.execute(
            text("SELECT 1 FROM spa.membership WHERE subject_oid = :s"), {"s": MOVER}
        )
        if found.first():
            return
        for tenant, revoked in ((TENANT_A, False), (TENANT_B, True)):
            await admin.execute(
                text(
                    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                    "VALUES (:t, :s, 'MEMBER') ON CONFLICT DO NOTHING"
                ),
                {"t": tenant, "s": MOVER},
            )
            await admin.execute(
                text(
                    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, "
                    "kind, role, revoked_at) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', "
                    "'assurance_analyst', CASE WHEN :r THEN now() END)"
                ),
                {"t": tenant, "s": MOVER, "d": DIRECTORY, "r": revoked},
            )


async def place_mover(env: Env, tenant: UUID) -> None:
    """Make the mover's membership in ``tenant`` the only live one."""
    await env.sql(
        "UPDATE spa.membership SET revoked_at = CASE WHEN tenant_id = :t THEN NULL "
        "ELSE greatest(granted_at, clock_timestamp()) END WHERE subject_oid = :s",
        t=tenant, s=MOVER,
    )  # fmt: skip


# Acme's company is incorporated on 4 September 2026, between its payments on the 2nd
# and the 5th; Beta's long before. Numbers and names are synthetic.
_COMPANIES = {
    "Acme Widgets Ltd": ("01500001", "ACME WIDGETS LIMITED", date(2026, 9, 4)),
    "Beta Gadgets Ltd": ("01500002", "BETA GADGETS LIMITED", date(2010, 1, 4)),
}


async def link_companies_in(env: Env) -> int:
    """Link tenant A's company suppliers through the real resolver, offline.

    Args:
        env (Env): The ingestion environment.

    Returns:
        int: The links written.
    """
    registry = Registry()
    for number, name, incorporated in _COMPANIES.values():
        registry.company(number, name, incorporated=incorporated)
    resolver = CompanyResolver(PostgresCompanyStore(env.worker), registry)

    async def confirmed(_: object) -> bool:
        return True

    linked = 0
    for spelling, (number, _, _) in _COMPANIES.items():
        [supplier] = await env.sql(
            "SELECT s.id FROM spa.supplier s JOIN spa.supplier_alias a "
            "ON a.tenant_id = s.tenant_id AND a.name_key = s.origin_key "
            "WHERE s.tenant_id = :t AND a.exact_name = :n",
            t=TENANT_A, n=spelling,
        )  # fmt: skip
        result = await resolver.verify(TENANT_A, supplier.id, number, confirmed)
        linked += result.linked is not None
    return linked


SANCTIONED = "Synthetic Sanctioned Trading Ltd"
"""Tenant A's one supplier whose name is on the synthetic list (entry SYN0001)."""
SCREENED_AT = datetime(2026, 12, 30, 12, tzinfo=UTC)
"""Two days after the synthetic list's DateGenerated, as in the integration tests."""


async def screening_world(env: Env) -> None:
    """Publish one month naming the synthetic sanctioned supplier, load the synthetic list
    and screen tenant A with the real use cases: one Possible case on SYN0001."""
    await publish(env, [line(1, SANCTIONED, "1250.00", "02/09/2026")])
    loaded = await ListLoader(PostgresSanctionStore(env.worker), parse_file).load(
        sample("28/12/2026").xml(), None
    )
    assert loaded.list_id is not None, loaded
    companies = PostgresCompanyStore(env.worker)
    screener = Screener(
        PostgresSanctionStore(env.worker), PostgresScreeningStore(env.worker), companies,
        CompanyResolver(companies, Registry()), lambda: SCREENED_AT, None,
    )  # fmt: skip
    summary = await screener.screen(TENANT_A, None)
    assert summary.new_cases == 1, summary


async def anomalies_world(env: Env) -> None:
    """June 2026 to January 2027 published and detected, Acme's company dissolved on 1 September,
    then the anomaly rules run for every month: Acme's 6,000.00 is unusual and paid after
    dissolution, Beta's credit is unmatched, and unlinked suppliers are counted as gaps."""
    await anomaly_months(env)
    acme = await supplier_of(env, "Acme Widgets Ltd")
    await link(env, acme, await profile(env, acme, "dissolved", date(2026, 9, 1)))
    results = await runner(env).backlog(TENANT_A, 24)
    assert results and all(r.ok for r in results), results


async def anomaly_cases(env: Env) -> list[dict[str, object]]:
    """Tenant A's anomaly cases, largest amount first."""
    found = await env.sql(
        "SELECT c.id, c.version, p.amount FROM spa.anomaly_case c JOIN spa.payment p "
        "ON p.tenant_id = c.tenant_id AND p.id = c.payment_id ORDER BY p.amount DESC"
    )
    return [{"id": str(r.id), "version": r.version, "amount": str(r.amount)} for r in found]


async def reset(env: Env, world: World, other_tenant: bool) -> list[dict[str, object]]:
    """Clear every case and ingestion row, then build the named world.

    Args:
        env (Env): The ingestion environment.
        world (World): ``two-cases`` (two decidable cases), ``stale`` (the same, then a
            later month so the evidence is no longer current), ``partial`` (one month only:
            an incomplete case), ``none`` (no evidence), ``screening`` (no review cases;
            one open screening case in tenant A) or ``anomalies`` (two anomaly cases).
        other_tenant (bool): Also build one decidable case in tenant B.

    Returns:
        list[dict[str, object]]: The cases built, with tenant ``a`` or ``b``.
    """
    await retry_deadlock(env.clear)
    await place_mover(env, TENANT_A)
    if world in ("two-cases", "stale"):
        await covered_world(env, TWO_CASES)
    elif world == "partial":
        await publish(env, THREE)
    elif world == "screening":
        await screening_world(env)
    elif world == "anomalies":
        await anomalies_world(env)  # anomaly cases only: no case build
    if world not in ("none", "screening", "anomalies"):
        await builder(env).run(TENANT_A)
    if world == "stale":
        await publish(env, [line(1, "Late Ltd", "10.00", "03/02/2027")], date(2027, 2, 1))
    if other_tenant:
        await covered_world(env, THREE, TENANT_B)
        await builder(env).run(TENANT_B)
    found = await env.sql(
        "SELECT id, tenant_id, version, revision_no FROM spa.review_case ORDER BY created_at, id"
    )
    return [
        {"id": str(r.id), "tenant": "a" if r.tenant_id == TENANT_A else "b",
         "version": r.version, "revision_no": r.revision_no}
        for r in found
    ]  # fmt: skip


def build_app(
    cluster: Cluster,
    dist: Path,
    provider: Issuer | None = None,
    entra: EntraConfig | None = None,
    idle: timedelta = IDLE_LIMIT,
) -> FastAPI:
    """Compose the real app with the test-only ``/__e2e`` routes in front of it.

    Args:
        cluster (Cluster): The disposable cluster holding the ingestion test database.
        dist (Path): The UI build to serve at ``/``.
        provider (Issuer | None): The token issuer; a fresh one when None.
        entra (EntraConfig | None): Real Microsoft sign-in instead (the owner's check):
            real keys, the two-case world built at start, and no ``/__e2e`` routes.
        idle (timedelta): The session idle limit.

    Returns:
        FastAPI: The outer app: ``/__e2e`` first, then the real app mounted at ``/``.
    """
    issuer_ = provider or Issuer()
    if DIRECTORY not in issuer_.keys:
        issuer_.add_key(DIRECTORY)
    signer = Signer(issuer_)

    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        engine = create_async_engine(cluster.url("spa_app", DATABASE), poolclass=NullPool)
        # No redirects: keys come only from the fixed authority URL, as in production.
        client = httpx.AsyncClient(timeout=FETCH_BUDGET_SECONDS, follow_redirects=False)
        try:
            if entra is not None:
                checked = EntraVerifier(entra, https_fetch(client))
                yield IdentityService(
                    checked, PostgresAuthStore(engine), Pseudonyms(_KEY), idle=idle
                )
            else:
                yield IdentityService(
                    verifier(issuer_, DIRECTORY),
                    PostgresAuthStore(engine),
                    Pseudonyms(_KEY),
                    StepUpLimiter(burst=1_000, global_burst=1_000),
                    idle=idle,
                )
        finally:
            await client.aclose()
            await engine.dispose()

    @asynccontextmanager
    async def investigations(service: IdentityService) -> AsyncIterator[InvestigationService]:
        yield InvestigationService(service, GATE)

    inner = create_app(
        probe,
        readiness_timeout_seconds=1,
        web_dist_dir=dist,
        identity_provider=identity,
        case_provider=lambda service: CaseService(service, GATE),
        investigation_provider=investigations,
        anomaly_provider=lambda service: AnomalyCaseService(service, GATE),
    )
    state: dict[str, Env] = {}

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with inner.router.lifespan_context(inner), open_env(cluster) as env:
            state["env"] = env
            if entra is not None:
                await reset(env, "two-cases", other_tenant=False)
            yield

    outer = FastAPI(lifespan=lifespan, openapi_url=None, docs_url=None, redoc_url=None)
    router = APIRouter(prefix="/__e2e")

    async def call(method: str, path: str, token: str, body: object = None) -> httpx.Response:
        transport = httpx.ASGITransport(app=inner)
        async with httpx.AsyncClient(transport=transport, base_url="http://e2e") as client:
            return await client.request(
                method, path, json=body, headers={"Authorization": f"Bearer {token}"}
            )

    @router.post("/reset")
    async def reset_world(body: ResetRequest) -> dict[str, object]:
        cases = await reset(state["env"], body.world, body.other_tenant)
        return {"cases": cases, "anomalies": await anomaly_cases(state["env"])}

    @router.post("/rebuild")
    async def rebuild() -> dict[str, int | None]:
        # A later month, then a new build: the next generation, the same cases' rows.
        env = state["env"]
        await publish(env, [line(1, "Late Ltd", "10.00", "03/02/2027")], date(2027, 2, 1))
        result = await builder(env).run(TENANT_A)
        return {"generation": result.generation}

    @router.post("/work")
    async def run_worker(body: WorkRequest) -> dict[str, list[str]]:
        # The real consumer over a scripted model: nothing leaves this machine.
        return {"handled": await work(state["env"], agent=body.agent)}

    @router.get("/token")
    async def token(person: str) -> dict[str, str]:
        return {"access_token": signer.access(person), "account": person}

    @router.post("/step-up")
    async def step_up(body: StepUpRequest) -> dict[str, str]:
        access, id_token = signer.sign_in(body.person, body.nonce)
        return {"access_token": access, "id_token": id_token}

    @router.post("/link-companies")
    async def link_companies() -> dict[str, int]:
        # Tenant A's two company suppliers, operator-confirmed to synthetic companies.
        return {"linked": await link_companies_in(state["env"])}

    @router.post("/move")
    async def move() -> dict[str, str]:
        # The mover's only live membership becomes tenant B's; reset moves it back.
        await place_mover(state["env"], TENANT_B)
        return {"tenant": "b"}

    @router.post("/queries")
    async def queries(body: QueriesRequest) -> dict[str, int]:
        # Real decisions through the API: a long history for one case.
        access = (await session(SessionRequest(person="analyst2")))["access_token"]
        for n in range(body.count):
            read = await call("GET", f"/api/v1/cases/{body.case}", access)
            case = read.json()["case"]
            decision = {"decision": "BUDGET_HOLDER_QUERY", "expected_version": case["version"],
                        "revision_no": case["revision_no"]}  # fmt: skip
            transport = httpx.ASGITransport(app=inner)
            async with httpx.AsyncClient(transport=transport, base_url="http://e2e") as client:
                done = await client.post(
                    f"/api/v1/cases/{body.case}/decisions", json=decision,
                    headers={"Authorization": f"Bearer {access}", "Idempotency-Key": str(uuid4())},
                )  # fmt: skip
            if done.status_code != 200:
                raise HTTPException(409, f"decision {n} {done.status_code}")
        return {"count": body.count}

    @router.post("/session")
    async def session(body: SessionRequest) -> dict[str, str]:
        # The real step-up, in process: challenge, an interactive sign-in, complete.
        first = await call("POST", "/api/v1/step-up/challenge", signer.access(body.person))
        if first.status_code != 200:
            raise HTTPException(409, f"challenge {first.status_code}")
        access, id_token = signer.sign_in(body.person, first.json()["nonce"])
        done = await call("POST", "/api/v1/step-up/complete", access, {"id_token": id_token})
        if done.status_code != 204:
            raise HTTPException(409, f"complete {done.status_code}")
        oid = PEOPLE[body.person]
        if body.state == "stale":
            await state["env"].sql(
                "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - interval "
                "'20 minutes' WHERE subject_oid = :o", o=oid,
            )  # fmt: skip
        elif body.state == "expired":
            await state["env"].sql(
                "UPDATE spa.user_session SET last_seen_at = clock_timestamp() - interval "
                "'16 minutes' WHERE subject_oid = :o", o=oid,
            )  # fmt: skip
        return {"access_token": access}

    @router.get("/decisions")
    async def decisions(case: UUID) -> dict[str, int]:
        [row] = await state["env"].sql(
            "SELECT count(*) AS n FROM spa.review_decision WHERE case_id = :c", c=case
        )
        return {"count": int(row.n)}

    if entra is None:
        outer.include_router(router)
    outer.mount("/", inner)
    return outer


def main() -> None:
    """Prepare the disposable database and serve on loopback until interrupted."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--dist", type=Path, required=True)
    parser.add_argument("--entra", action="store_true", help="real Microsoft sign-in")
    # The product's own setting, so a demo can shorten the wait without a code change.
    parser.add_argument(
        "--idle-minutes",
        type=int,
        choices=range(1, 61),
        metavar="1-60",
        default=int(os.environ.get("SPA_SESSION_IDLE_MINUTES", "15")),
    )
    args = parser.parse_args()
    if not (args.dist / "index.html").is_file():
        raise SystemExit(f"no UI build at {args.dist}: run npm run build:e2e first")
    run(require_disposable_cluster())
    cluster = Cluster(database=DATABASE, passwords=new_passwords())
    prepare_ingest_db(cluster)
    run(seed_people(cluster))
    run(seed_mover(cluster))
    run(name_tenant(cluster))
    entra = _entra_config() if args.entra else None
    if entra is not None:
        [tid] = sorted(entra.tenants)
        run(seed_member(cluster, UUID(os.environ["SPA_E2E_MEMBER_OID"]), tid, "assurance_analyst"))
    host = "localhost" if entra is not None else "127.0.0.1"
    print(f"e2e launcher on http://{host}:{args.port}", flush=True)
    app = build_app(cluster, args.dist, entra=entra, idle=timedelta(minutes=args.idle_minutes))
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


def _entra_config() -> EntraConfig:
    # Public identifiers only; the owner sets them in this shell, never in a file here.
    names = ("SPA_ENTRA_API_CLIENT_ID", "SPA_ENTRA_SPA_CLIENT_ID", "SPA_ENTRA_ALLOWED_TENANTS",
             "SPA_E2E_MEMBER_OID")  # fmt: skip
    missing = [n for n in names if not os.environ.get(n)]
    if missing:
        raise SystemExit(f"--entra needs {', '.join(missing)}")
    tenants = frozenset(UUID(t.strip()) for t in os.environ["SPA_ENTRA_ALLOWED_TENANTS"].split(","))
    if len(tenants) != 1:
        raise SystemExit("--entra takes exactly one directory in SPA_ENTRA_ALLOWED_TENANTS")
    return EntraConfig(
        api_client_id=os.environ["SPA_ENTRA_API_CLIENT_ID"],
        spa_client_id=os.environ["SPA_ENTRA_SPA_CLIENT_ID"],
        tenants=tenants,
    )


if __name__ == "__main__":
    main()
