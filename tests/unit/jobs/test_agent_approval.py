"""The consume job composes the live runner only for one valid approval (design §9.4)."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any, Final

import pytest
from pydantic import SecretStr

from spa import jobs
from spa.agent.prompts import PROMPTS
from spa.live import FixedApproval, LiveRunner
from spa.settings import AgentSettings, AiSettings

DIGEST = "a" * 64
PROMPT: Final = "dup-investigate/2"


def _ai(mode: str) -> AiSettings:
    return AiSettings.model_construct(mode=mode)  # type: ignore[arg-type]


def _ledger(configured: bool) -> Any:
    return type("L", (), {"configured": configured})()


@pytest.mark.parametrize(
    ("mode", "ledger", "approved", "enabled"),
    [("fake", True, False, False), ("azure", True, False, False), ("azure", False, False, False),
     ("azure", True, True, True)],
)  # fmt: skip
def test_fake_mode_or_no_approval_composes_no_runner(
    mode: str, ledger: bool, approved: bool, enabled: bool
) -> None:
    agent = (
        AgentSettings(approval=DIGEST, prompt="dup-investigate/2") if approved else AgentSettings()
    )
    assert jobs.live_runner_enabled(_ai(mode), _ledger(ledger), agent) is enabled


@pytest.mark.parametrize(("mode", "ledger"), [("fake", True), ("azure", False)])
def test_an_approval_without_azure_and_the_ledger_is_refused(mode: str, ledger: bool) -> None:
    agent = AgentSettings(approval=DIGEST, prompt=PROMPT)
    with pytest.raises(ValueError, match="approval"):
        jobs.live_runner_enabled(_ai(mode), _ledger(ledger), agent)


@pytest.mark.parametrize(
    "env",
    [
        {"SPA_AGENT_APPROVAL": DIGEST},
        {"SPA_AGENT_APPROVAL": "A" * 64, "SPA_AGENT_PROMPT": PROMPT},
        {"SPA_AGENT_APPROVAL": DIGEST, "SPA_AGENT_PROMPT": PROMPT, "SPA_AI_MODE": "fake"},
    ],
)  # fmt: skip
def test_malformed_approval_settings_fail_before_any_receive(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    for name in ("SPA_AGENT_APPROVAL", "SPA_AGENT_PROMPT", "SPA_AI_MODE"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("opened the database or the queue")

    monkeypatch.setattr(jobs, "identity_engine", never)
    monkeypatch.setattr(jobs, "queue_opener", never)
    status = asyncio.run(jobs._queue_job(jobs.parse_args(["consume", "--once"])))
    assert status == 2


class _Settings:
    """The job's settings, as the consume path reads them; nothing real behind them."""

    queue_connection = None
    queue_account_url = "https://queue.example"
    azure_client_id = "worker"
    queue_work = "work"
    queue_poison = "poison"
    window_state = "open"
    database_url = SecretStr("postgresql+asyncpg://worker@localhost/spa")

    def envelope_key_bytes(self) -> bytes:
        return b"k" * 32

    def auth(self) -> object:
        return object()


@asynccontextmanager
async def _yielding(value: object) -> AsyncIterator[object]:
    yield value


class _Engine:
    async def dispose(self) -> None:
        return None


@pytest.fixture
def composed(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Stub every outside dependency of consume; keep what it composed."""
    seen: dict[str, Any] = {}
    env = {
        "SPA_AGENT_APPROVAL": DIGEST, "SPA_AGENT_PROMPT": "dup-investigate-a5/2",
        "SPA_AI_MODE": "azure", "SPA_AI_OPENAI_ENDPOINT": "https://synthetic-aoai.openai.azure.com",
        "SPA_AI_SAFETY_ENDPOINT": "https://synthetic-safety.cognitiveservices.azure.com",
        "SPA_AI_LANGUAGE_ENDPOINT": "https://synthetic-lang.cognitiveservices.azure.com",
        "SPA_AI_CHAT_DEPLOYMENT": "chat-synthetic",
        "SPA_AI_EMBEDDING_DEPLOYMENT": "embed-synthetic",
        "SPA_AI_AZURE_CLIENT_ID": "00000000-0000-4000-8000-000000000001",
    }  # fmt: skip
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(jobs, "JobSettings", _Settings)
    monkeypatch.setattr(jobs, "LedgerSettings", lambda: _ledger(True))
    monkeypatch.setattr(jobs, "identity_engine", lambda *a, **k: _yielding(_Engine()))
    monkeypatch.setattr(jobs, "queue_opener", lambda *a, **k: _yielding(lambda q: _yielding(q)))
    monkeypatch.setattr(jobs, "_window", lambda *a: object())

    async def nothing(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(jobs, "require_identity", nothing)
    monkeypatch.setattr(jobs, "ledger_first", nothing)
    monkeypatch.setattr(jobs, "ledger_runs", lambda: None)
    monkeypatch.setattr(jobs, "database_target", lambda *a, **k: _yielding(object()))
    monkeypatch.setattr(jobs, "agent_engine", lambda *a, **k: _Engine())
    monkeypatch.setattr(jobs, "managed_identity", lambda client_id: object())
    monkeypatch.setattr(jobs, "azure_clients", lambda *a, **k: _yielding(lambda gate: object()))

    def handlers(*args: Any, runner: Any = None, **kwargs: Any) -> dict[str, Any]:
        seen["runner"] = runner
        return {}

    def consumer(*args: Any, admit: Any = None, **kwargs: Any) -> object:
        seen["admit"] = admit
        return object()

    async def consume(
        consumer: object, work: object, stop: asyncio.Event, *a: Any, **k: Any
    ) -> int:
        seen["stop"] = stop
        if seen.get("unverified"):
            seen["runner"]._bound.stop_unverified = True
        return 0

    monkeypatch.setattr(jobs, "investigation_handlers", handlers)
    monkeypatch.setattr(jobs, "Consumer", consumer)
    monkeypatch.setattr(jobs, "consume", consume)
    return seen


def _consume() -> int:
    return asyncio.run(jobs._queue_job(jobs.parse_args(["consume", "--drain"])))


def test_consume_composes_the_approved_runner_with_its_bound(composed: dict[str, Any]) -> None:
    assert _consume() == 0
    runner = composed["runner"]
    assert isinstance(runner, LiveRunner)
    assert isinstance(runner._approval, FixedApproval)
    assert runner._approval.prompt is PROMPTS["dup-investigate-a5/2"]
    bound = runner._bound
    assert composed["admit"] == bound.admits  # the consumer asks the bound before leasing
    assert bound._stop is composed["stop"]  # entering a run stops this loop


def test_the_bound_counts_from_the_start_of_the_job(
    composed: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "monotonic", lambda: 1000.0)
    assert _consume() == 0
    assert composed["runner"]._bound._started == 1000.0  # read before anything was opened


def test_consume_exits_non_zero_after_an_unverified_stop(composed: dict[str, Any]) -> None:
    composed["unverified"] = True
    assert _consume() == 1


def test_without_an_approval_ai_settings_are_never_read(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SPA_AGENT_APPROVAL", "SPA_AGENT_PROMPT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPA_AI_MODE", "not-a-mode")  # an unrelated, broken AI setting

    class ReachedError(Exception):
        pass

    def opened(*args: Any, **kwargs: Any) -> Any:
        raise ReachedError

    monkeypatch.setattr(jobs, "JobSettings", _Settings)
    monkeypatch.setattr(jobs, "identity_engine", opened)
    with pytest.raises(ReachedError):  # past the approval check, into the ordinary fake path
        _consume()
