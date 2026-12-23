"""The test-only e2e launcher: real API rules, test sign-in, routes absent from the product."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from spa.api.app import create_app
from tests.e2e.launcher import build_app
from tests.integration.db.ingest_env import ingest_db  # noqa: F401
from tests.integration.db.people import seed_people
from tests.integration.db.support import Cluster, require_database

require_database()
pytestmark = pytest.mark.integration

COLUMNS = json.loads(
    (Path(__file__).parents[3] / "web" / "src" / "api" / "columns.json").read_text("utf-8")
)


@pytest.fixture
async def launcher(
    cluster: Cluster,
    ingest_db: str,  # noqa: F811
    tmp_path: Path,
) -> AsyncIterator[httpx.AsyncClient]:
    await seed_people(cluster)
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    app = build_app(cluster, tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://e2e") as client:
            yield client


async def _signed_in(
    client: httpx.AsyncClient, person: str, state: str = "fresh"
) -> dict[str, str]:
    response = await client.post("/__e2e/session", json={"person": person, "state": state})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


class _Probe:
    async def check(self) -> None:
        return None


async def test_the_product_app_has_no_test_routes(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html>", encoding="utf-8")

    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    app: FastAPI = create_app(probe, readiness_timeout_seconds=1, web_dist_dir=tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://p") as client:
        assert (await client.get("/__e2e/token", params={"person": "analyst"})).status_code == 404
        assert (await client.post("/__e2e/reset", json={})).status_code in (404, 405)


async def test_a_signed_in_analyst_lists_the_two_seeded_cases(launcher: httpx.AsyncClient) -> None:
    reset = await launcher.post("/__e2e/reset", json={"world": "two-cases"})
    assert reset.status_code == 200, reset.text
    assert [c["tenant"] for c in reset.json()["cases"]] == ["a", "a"]
    headers = await _signed_in(launcher, "analyst")
    listed = await launcher.get("/api/v1/cases", headers=headers)
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 2
    # The UI and static headers are the real ones too.
    assert "content-security-policy" in (await launcher.get("/")).headers


async def test_row_columns_match_the_ui_contract(launcher: httpx.AsyncClient) -> None:
    [case, _] = (await launcher.post("/__e2e/reset", json={"world": "two-cases"})).json()["cases"]
    headers = await _signed_in(launcher, "analyst")
    for kind in ("members", "flags"):
        page = await launcher.get(f"/api/v1/cases/{case['id']}/{kind}", headers=headers)
        assert page.status_code == 200, page.text
        [first, *_] = page.json()["items"]
        assert list(first) == COLUMNS[kind], kind


async def test_session_states_reach_the_real_freshness_and_idle_rules(
    launcher: httpx.AsyncClient,
) -> None:
    [case, _] = (await launcher.post("/__e2e/reset", json={"world": "two-cases"})).json()["cases"]
    body = {"decision": "BUDGET_HOLDER_QUERY", "expected_version": case["version"],
            "revision_no": case["revision_no"]}  # fmt: skip
    stale = await _signed_in(launcher, "analyst", "stale")
    refused = await launcher.post(
        f"/api/v1/cases/{case['id']}/decisions", json=body,
        headers={**stale, "Idempotency-Key": "00000000-0000-4000-8000-0000000000e1"},
    )  # fmt: skip
    assert (refused.status_code, refused.json()["code"]) == (401, "step_up_required")
    expired = await _signed_in(launcher, "analyst2", "expired")
    me = await launcher.get("/api/v1/me", headers=expired)
    assert (me.status_code, me.json()["code"]) == (401, "reauth_required")
    counted = await launcher.get("/__e2e/decisions", params={"case": case["id"]})
    assert counted.json() == {"count": 0}


async def test_the_other_tenants_case_is_built_on_request(launcher: httpx.AsyncClient) -> None:
    built = await launcher.post("/__e2e/reset", json={"world": "none", "other_tenant": True})
    assert [c["tenant"] for c in built.json()["cases"]] == ["b"]


async def _requested(launcher: httpx.AsyncClient, case_id: str) -> dict[str, str]:
    headers = await _signed_in(launcher, "analyst")
    asked = await launcher.post(
        f"/api/v1/cases/{case_id}/investigation",
        headers={**headers, "Idempotency-Key": "00000000-0000-4000-8000-0000000000a1"},
    )
    assert (asked.status_code, asked.json()["state"]) == (202, "QUEUED"), asked.text
    return headers


async def test_the_offline_worker_publishes_a_validated_draft(
    launcher: httpx.AsyncClient,
) -> None:
    [case, _] = (await launcher.post("/__e2e/reset", json={"world": "two-cases"})).json()["cases"]
    headers = await _requested(launcher, case["id"])
    worked = await launcher.post("/__e2e/work", json={})
    assert worked.json() == {"handled": ["done", "done"]}, worked.text  # claimed, then run
    url = f"/api/v1/cases/{case['id']}"
    read = (await launcher.get(f"{url}/investigation", headers=headers)).json()
    assert (read["state"], read["content"]) == ("DRAFTED", "available"), read
    draft = read["draft"]
    assert (draft["assessment"], draft["model"]) == ("possible_duplicate", "offline-fixture")
    # The flag claim names a real flag of the case, the last one listed.
    flags = (await launcher.get(f"{url}/flags", headers=headers)).json()["items"]
    flagged = next(c for c in draft["claims"] if c["target"] == "flag")
    ends = [flags[-1]["earlier_payment_id"], flags[-1]["later_payment_id"]]
    assert flagged["payments"] == ends
    after = (await launcher.get(url, headers=headers)).json()["case"]
    assert (after["status"], after["version"]) == ("REVIEW_REQUIRED", case["version"])


async def test_without_an_agent_the_worker_ends_the_run_incomplete(
    launcher: httpx.AsyncClient,
) -> None:
    [case, _] = (await launcher.post("/__e2e/reset", json={"world": "two-cases"})).json()["cases"]
    headers = await _requested(launcher, case["id"])
    await launcher.post("/__e2e/work", json={"agent": False})
    read = await launcher.get(f"/api/v1/cases/{case['id']}/investigation", headers=headers)
    body = read.json()
    assert (body["state"], body["reason_code"]) == ("INCOMPLETE", "agent_not_available")
