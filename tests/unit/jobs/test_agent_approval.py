"""The consume job composes the live runner only for one valid approval (design §9.4)."""

import asyncio
from typing import Any, Final

import pytest

from spa import jobs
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
