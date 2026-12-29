"""Ledger wiring: settings and the jobs' first step."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import ValidationError

from spa.app.ledger_store import LedgerStore, SnapshotStore
from spa.app.spend_runs import Claimed, Runs
from spa.domain.ledger import Run, RunState
from spa.jobs import ledger_first
from spa.settings import LedgerSettings
from tests.unit.ledger.support import INVESTIGATION, OUTBOX, TENANT, WORKER, World, opened

ACCOUNT = "https://spaledger1.table.core.windows.net"
CONTAINER = "https://spaledger1.blob.core.windows.net/ledger-snapshots"
CLIENT = "00000000-0000-4000-8000-000000000001"


def opener(world: World) -> Any:
    @asynccontextmanager
    async def open_stores() -> AsyncIterator[tuple[LedgerStore, SnapshotStore, str]]:
        yield world.store, world.snaps, WORKER

    return open_stores


def test_ledger_unset_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPA_LEDGER_TABLE_ENDPOINT", raising=False)
    assert not LedgerSettings().configured


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("table_endpoint", "http://spaledger1.table.core.windows.net"),
        ("table_endpoint", "https://spaledger1.blob.core.windows.net"),
        ("table_endpoint", "https://spaledger1.table.core.windows.net/spendledger"),
        ("table_endpoint", "https://evil.example/table.core.windows.net"),
        ("snapshot_container_url", "https://spaledger1.blob.core.windows.net"),
        ("snapshot_container_url", "https://spaledger1.table.core.windows.net/c"),
    ],
)
def test_settings_refuse_non_table_endpoint(field: str, value: str) -> None:
    good = {
        "table_endpoint": ACCOUNT,
        "snapshot_container_url": CONTAINER,
        "azure_client_id": CLIENT,
    }
    with pytest.raises(ValidationError):
        LedgerSettings.model_validate({**good, field: value})
    assert LedgerSettings.model_validate(good).configured


def test_owner_cli_needs_no_client_id() -> None:
    settings = LedgerSettings.model_validate(
        {"table_endpoint": ACCOUNT, "snapshot_container_url": CONTAINER, "auth": "entra-cli"}
    )
    assert settings.auth == "entra-cli"


async def test_prune_and_consume_run_reconciler_first() -> None:
    world = await opened()
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    world.clock.advance(minutes=16)
    assert await ledger_first(opener(world), clock=world.clock) == "OK"
    assert Run.from_doc(world.docs()[f"devrun:{claim.run_id}"]).state is RunState.CLOSED


async def test_ledger_first_is_a_noop_without_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPA_LEDGER_TABLE_ENDPOINT", raising=False)
    assert await ledger_first() is None


async def test_ledger_first_never_stops_the_job() -> None:
    @asynccontextmanager
    async def broken() -> AsyncIterator[tuple[LedgerStore, SnapshotStore, str]]:
        raise RuntimeError("unreachable")
        yield  # pragma: no cover

    assert await ledger_first(broken) is None


def test_table_sdk_only_in_adapters() -> None:
    """L9: the ledger's table SDK is imported only by adapters (metered clients keep 0)."""
    from pathlib import Path

    import spa

    root = Path(spa.__file__).parent
    users = sorted(
        str(path.relative_to(root)).replace("\\", "/")
        for path in root.rglob("*.py")
        if "azure.data.tables" in path.read_text(encoding="utf-8")
    )
    assert users == ["adapters/ledger_table.py"]
