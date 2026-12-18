"""Ledger wiring: settings, the AI provider's gate, the jobs' first step, budget files."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
import yaml
from pydantic import ValidationError

from spa.app.ai import Refusal, RefusalReason, Stage
from spa.app.ledger_store import LedgerStore, SnapshotStore
from spa.app.spend import DirectScope, spend_scope
from spa.app.spend_runs import Claimed, Runs
from spa.domain.ledger import Run, RunState
from spa.jobs import ledger_first
from spa.ledger import CommittedFileError, budget_file, committed
from spa.main import ai_provider
from spa.settings import AiSettings, LedgerSettings
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.support import BUDGET, INVESTIGATION, OUTBOX, TENANT, WORKER, World, opened

ACCOUNT = "https://spaledger1.table.core.windows.net"
CONTAINER = "https://spaledger1.blob.core.windows.net/ledger-snapshots"
CLIENT = "00000000-0000-4000-8000-000000000001"
AZURE: dict[str, Any] = {
    "mode": "azure",
    "openai_endpoint": "https://synthetic-aoai.openai.azure.com",
    "safety_endpoint": "https://synthetic-safety.cognitiveservices.azure.com",
    "language_endpoint": "https://synthetic-lang.cognitiveservices.azure.com",
    "chat_deployment": "chat",
    "embedding_deployment": "embed",
    "azure_client_id": CLIENT,
}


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


async def test_fake_mode_never_builds_ledger() -> None:
    def never() -> Any:
        raise AssertionError("ledger opened in fake mode")

    async with ai_provider(AiSettings(mode="fake"), ledger=never)() as ports:
        assert ports.chat is not None


async def test_azure_without_ledger_keeps_noledger() -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider called")

    provide = ai_provider(
        AiSettings.model_validate(AZURE),
        credential=FakeCredential([]),
        transport=httpx.MockTransport(never),
    )
    async with provide() as ports:
        refused = await ports.embedder.embed(["hello"])
    assert refused == Refusal(RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT)


async def test_azure_with_ledger_uses_the_ledger_gate() -> None:
    world = await opened()
    statuses: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        from tests.unit.ai import fixtures

        statuses.append(request.url.path)
        return httpx.Response(200, content=fixtures.body(fixtures.embedding_body(1)))

    provide = ai_provider(
        AiSettings.model_validate(AZURE),
        credential=FakeCredential([]),
        transport=httpx.MockTransport(answer),
        ledger=opener(world),
    )
    async with provide() as ports, spend_scope(DirectScope("query_embedding")):
        assert not isinstance(await ports.embedder.embed(["hello"]), Refusal)
    settled = [d for k, d in world.docs().items() if k.startswith("res:")]
    assert [d["state"] for d in settled] == ["SETTLED"]
    assert len(statuses) == 1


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


def test_budget_file_must_match_origin_main() -> None:
    calls: list[Sequence[str]] = []

    def git(arguments: Sequence[str]) -> str:
        calls.append(list(arguments))
        if arguments[0] == "rev-parse":
            return "abc123\n"
        return str(yaml.safe_dump(BUDGET))

    file = budget_file("2026-12", 0, git)
    assert (file.blob, file.cap_total) == ("abc123", 10_000_000)
    assert calls == [
        ["rev-parse", "origin/main:ops/budget/2026-12.yaml"],
        ["show", "origin/main:ops/budget/2026-12.yaml"],
    ]

    def missing(arguments: Sequence[str]) -> str:
        raise CommittedFileError("not committed on origin/main")

    with pytest.raises(CommittedFileError):
        committed("ops/budget/2026-12-topup-1.yaml", missing)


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
