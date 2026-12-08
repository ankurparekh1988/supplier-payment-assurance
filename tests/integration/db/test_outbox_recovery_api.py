"""Admin replay and fail through the real API, as ``spa_app``, with the queue emulator.

Tokens are minted locally, as in the sign-in tests; these prove the server's rules.
"""

import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.storage_queue import StorageQueue
from spa.api.app import create_app
from spa.app.dispatch import FastPath
from spa.app.identity import IdentityService, Pseudonyms
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, UnconfiguredWindow
from spa.app.ops import RecoveryService
from spa.app.rate_limit import StepUpLimiter
from spa.db.auth_store import PostgresAuthStore
from spa.domain.envelope import open_envelope
from tests.integration.db.support import (
    Cluster,
    migrate,
    provision_database,
    recreate_database,
    require_database,
    run,
)
from tests.integration.db.test_auth_api import (
    ADMIN,
    ADMIN_B,
    CLERK,
    DATABASE,
    KEY,
    TENANT_A,
    TENANT_B,
    Env,
    Person,
    _seed,
    assert_problem,
    person,
)
from tests.integration.queue_support import require_queue, scratch_queue
from tests.tokens import DIRECTORY, OTHER_DIRECTORY, Issuer, verifier

require_database()
require_queue()
pytestmark = pytest.mark.integration


class _Probe:
    async def check(self) -> None:
        return None


class RecoveryEnv(Env):
    queue: StorageQueue
    envelope_key: bytes

    async def task(self, tenant: UUID = TENANT_A, **state: Any) -> UUID:
        outbox_id = uuid4()
        await self.sql(
            "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
            "actor_service) VALUES (:id, :t, 'it_effect', :d, 'SERVICE', 'it_service')",
            id=outbox_id,
            t=tenant,
            d=f"it:{outbox_id}",
        )
        if state:
            assignments = ", ".join(f"{name} = :{name}" for name in state)
            await self.sql(
                f"UPDATE spa.outbox SET {assignments} WHERE id = :id", id=outbox_id, **state
            )
        return outbox_id

    async def dead(self, tenant: UUID = TENANT_A) -> UUID:
        outbox_id = await self.task(tenant)
        await self.sql(
            "UPDATE spa.outbox SET status = 'DEAD', failure_count = 5, "
            "terminal_at = clock_timestamp() WHERE id = :id",
            id=outbox_id,
        )
        return outbox_id

    async def outbox(self, outbox_id: UUID) -> Any:
        return (await self.sql("SELECT * FROM spa.outbox WHERE id = :id", id=outbox_id))[0]


@asynccontextmanager
async def _recovery_env(
    cluster: Cluster, gate: Gate, fast_path: bool = True
) -> AsyncIterator[RecoveryEnv]:
    provider = Issuer()
    provider.add_key(DIRECTORY)
    provider.add_key(OTHER_DIRECTORY)
    envelope_key = secrets.token_bytes(32)

    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        engine = create_async_engine(cluster.url("spa_app", DATABASE), poolclass=NullPool)
        try:
            yield IdentityService(
                verifier(provider, DIRECTORY, OTHER_DIRECTORY),
                PostgresAuthStore(engine),
                Pseudonyms(KEY),
                # These tests step up many times in seconds; limits are tested on their own.
                StepUpLimiter(burst=1_000, global_burst=1_000),
            )
        finally:
            await engine.dispose()

    async with scratch_queue("work") as queue:

        @asynccontextmanager
        async def recovery(service: IdentityService) -> AsyncIterator[RecoveryService]:
            yield RecoveryService(
                service, gate, FastPath(queue, envelope_key) if fast_path else None
            )

        app = create_app(
            probe,
            readiness_timeout_seconds=1,
            identity_provider=identity,
            recovery_provider=recovery,
        )
        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                env = RecoveryEnv(client, provider, cluster)
                env.queue = queue
                env.envelope_key = envelope_key
                yield env


@pytest.fixture(scope="module")
def recovery_db(cluster: Cluster) -> Iterator[str]:
    """The sign-in tests' database and people, created afresh for this module."""
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    result = migrate(cluster, "upgrade", "head", database=DATABASE)
    assert result.returncode == 0, result.stderr
    run(_seed(cluster))
    yield DATABASE


@pytest.fixture
async def env(cluster: Cluster, recovery_db: str) -> AsyncIterator[RecoveryEnv]:
    async with _recovery_env(cluster, Gate(LocalOpenWindow(), RunMode.NORMAL)) as created:
        yield created


async def _admin(env: RecoveryEnv, oid: UUID = ADMIN) -> Person:
    admin = person(env, oid)
    await admin.sign_in(TENANT_A if oid == ADMIN else TENANT_B)
    return admin


async def _post(
    who: Person, outbox_id: UUID, action: str, tenant: UUID = TENANT_A, **body: Any
) -> httpx.Response:
    return await who.env.client.post(
        f"/api/v1/outbox/{outbox_id}/{action}",
        headers=who.headers(tenant),
        json={"reason": "operator_check", **body},
    )


async def test_an_admin_replays_a_dead_task_as_a_new_generation(env: RecoveryEnv) -> None:
    outbox_id = await env.dead()
    admin = await _admin(env)
    response = await _post(admin, outbox_id, "replay", expected_replay_count=0)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "id": str(outbox_id),
        "event_type": "it_effect",
        "status": "PENDING",
        "replay_count": 1,
        "failure_count": 0,
        "lease_gen": 0,
    }
    row = await env.outbox(outbox_id)
    assert (row.replayed_by, row.replayed_by_tid) == (ADMIN, DIRECTORY)
    assert (row.terminal_at, row.lease_owner, row.last_published_at) == (None, None, None)
    audit = await env.sql(
        "SELECT actor_kind, action, outcome, reason, before_state, after_state "
        "FROM spa.audit_event WHERE object_id = :id",
        id=outbox_id,
    )
    assert audit == [("HUMAN", "outbox.replayed", "SUCCEEDED", "operator_check", "DEAD", "PENDING")]
    # The wake-up went out after commit, signed for the new generation.
    [message] = await env.queue.receive(32, timedelta(seconds=30))
    assert open_envelope(message.body, env.envelope_key).replay_count == 1


async def test_a_repeated_or_stale_replay_is_a_conflict(env: RecoveryEnv) -> None:
    outbox_id = await env.dead()
    admin = await _admin(env)
    assert (await _post(admin, outbox_id, "replay", expected_replay_count=0)).status_code == 200
    before = await env.outbox(outbox_id)
    assert_problem(
        await _post(admin, outbox_id, "replay", expected_replay_count=0), 409, "conflict"
    )
    assert_problem(
        await _post(admin, outbox_id, "replay", expected_replay_count=1), 409, "conflict"
    )
    assert await env.outbox(outbox_id) == before


async def test_replay_after_success_is_refused(env: RecoveryEnv) -> None:
    outbox_id = await env.dead()
    await env.sql(
        "INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) VALUES (:t, :d, :o)",
        t=TENANT_A,
        d=f"it:{outbox_id}",
        o=outbox_id,
    )
    admin = await _admin(env)
    assert_problem(
        await _post(admin, outbox_id, "replay", expected_replay_count=0), 409, "conflict"
    )
    assert (await env.outbox(outbox_id)).status == "DEAD"


async def test_another_tenants_task_is_not_found(env: RecoveryEnv) -> None:
    outbox_id = await env.dead(TENANT_B)
    admin = await _admin(env)
    assert_problem(
        await _post(admin, outbox_id, "replay", expected_replay_count=0), 404, "not_found"
    )
    assert_problem(await _post(admin, uuid4(), "replay", expected_replay_count=0), 404, "not_found")
    assert (await env.outbox(outbox_id)).status == "DEAD"


async def test_only_admins_with_a_fresh_sign_in_may_recover(env: RecoveryEnv) -> None:
    outbox_id = await env.dead()
    clerk = person(env, CLERK)
    await clerk.sign_in(TENANT_A)
    assert_problem(
        await _post(clerk, outbox_id, "replay", expected_replay_count=0), 403, "forbidden"
    )
    admin = await _admin(env)
    await env.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - interval '20 minutes' "
        "WHERE subject_oid = :s",
        s=ADMIN,
    )
    response = await _post(admin, outbox_id, "replay", expected_replay_count=0)
    assert_problem(response, 401, "step_up_required")
    assert (await env.outbox(outbox_id)).status == "DEAD"


async def _fail(admin: Person, outbox_id: UUID, failures: int, gen: int = 0) -> httpx.Response:
    return await _post(
        admin,
        outbox_id,
        "fail",
        expected_replay_count=0,
        expected_failure_count=failures,
        expected_lease_gen=gen,
    )


async def test_fail_counts_once_per_expected_count_and_reaches_dead(env: RecoveryEnv) -> None:
    outbox_id = await env.task(failure_count=3)
    admin = await _admin(env)
    first = await _fail(admin, outbox_id, 3)
    assert first.status_code == 200 and first.json()["failure_count"] == 4
    assert_problem(await _fail(admin, outbox_id, 3), 409, "conflict")
    last = await _fail(admin, outbox_id, 4)
    assert last.json()["status"] == "DEAD"
    row = await env.outbox(outbox_id)
    assert row.terminal_at is not None
    assert await env.sql(
        "SELECT replay_count FROM spa.poison_obligation WHERE outbox_id = :id", id=outbox_id
    ) == [(0,)]


async def test_fail_never_touches_a_live_lease(env: RecoveryEnv) -> None:
    outbox_id = await env.task()
    await env.sql(
        "UPDATE spa.outbox SET lease_owner = 'w', lease_gen = 1, "
        "lease_until = clock_timestamp() + interval '5 minutes' WHERE id = :id",
        id=outbox_id,
    )
    admin = await _admin(env)
    assert_problem(await _fail(admin, outbox_id, 0, gen=1), 409, "conflict")
    assert (await env.outbox(outbox_id)).failure_count == 0


async def test_a_fail_from_before_a_takeover_is_stale(env: RecoveryEnv) -> None:
    # The admin saw generation 0. A worker then took a lease and it expired without a
    # recorded failure: the counts are unchanged, but the admin's view is not current.
    outbox_id = await env.task()
    await env.sql(
        "UPDATE spa.outbox SET lease_owner = 'w', lease_gen = 1, "
        "lease_until = clock_timestamp() - interval '1 second' WHERE id = :id",
        id=outbox_id,
    )
    admin = await _admin(env)
    before = await env.outbox(outbox_id)
    assert_problem(await _fail(admin, outbox_id, 0, gen=0), 409, "conflict")
    assert await env.outbox(outbox_id) == before
    current = await _fail(admin, outbox_id, 0, gen=1)
    assert current.status_code == 200, current.text
    assert (current.json()["failure_count"], current.json()["lease_gen"]) == (1, 1)


@pytest.mark.parametrize("bad", [True, "0", 0.0, -1, 2**53])
async def test_counts_are_strict_integers(env: RecoveryEnv, bad: object) -> None:
    outbox_id = await env.task()
    admin = await _admin(env)
    for field in ("expected_replay_count", "expected_failure_count", "expected_lease_gen"):
        body: dict[str, object] = {
            "expected_replay_count": 0,
            "expected_failure_count": 0,
            "expected_lease_gen": 0,
            "reason": "operator_check",
            field: bad,
        }
        response = await admin.env.client.post(
            f"/api/v1/outbox/{outbox_id}/fail", headers=admin.headers(TENANT_A), json=body
        )
        assert_problem(response, 422, "invalid_request")
    assert (await env.outbox(outbox_id)).failure_count == 0


async def test_a_bad_reason_is_an_invalid_request(env: RecoveryEnv) -> None:
    outbox_id = await env.dead()
    admin = await _admin(env)
    response = await admin.env.client.post(
        f"/api/v1/outbox/{outbox_id}/replay",
        headers=admin.headers(TENANT_A),
        json={"expected_replay_count": 0, "reason": "Free text <script>"},
    )
    assert_problem(response, 422, "invalid_request")
    assert "script" not in response.text


async def test_a_revoked_admin_can_no_longer_recover(env: RecoveryEnv) -> None:
    outbox_id = await env.dead(TENANT_B)
    admin = await _admin(env, ADMIN_B)
    await env.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=ADMIN_B)
    response = await _post(admin, outbox_id, "replay", TENANT_B, expected_replay_count=0)
    assert response.status_code in (403, 404)
    assert (await env.outbox(outbox_id)).status == "DEAD"


async def test_a_closed_window_refuses_recovery(cluster: Cluster, recovery_db: str) -> None:
    async with _recovery_env(cluster, Gate(UnconfiguredWindow(), RunMode.NORMAL)) as closed:
        outbox_id = await closed.dead()
        admin = await _admin(closed)
        response = await _post(admin, outbox_id, "replay", expected_replay_count=0)
        assert_problem(response, 503, "service_unavailable")
        assert (await closed.outbox(outbox_id)).status == "DEAD"
