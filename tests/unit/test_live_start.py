"""A run's start digest, and the prompt setting."""

import hashlib
import json
import typing
from dataclasses import replace
from uuid import UUID

import pytest
from pydantic import ValidationError

from spa.agent.prompts import A5, DIRECT, PROMPTS
from spa.app.investigations import RunRequest
from spa.live import approval_digest
from spa.settings import AgentPrompt, AgentSettings

REQUEST = RunRequest(
    UUID("11111111-1111-4111-8111-111111111111"),
    UUID("22222222-2222-4222-8222-222222222222"),
    3,
    UUID("33333333-3333-4333-8333-333333333333"),
    UUID("44444444-4444-4444-8444-444444444444"),
)


def test_digest_is_sha256_of_canonical_json() -> None:
    canonical = json.dumps(
        {
            "kind": "spa24.live-approval/1",
            "tenant": str(REQUEST.tenant_id),
            "case": str(REQUEST.case_id),
            "run_no": 3,
            "requester_directory": str(REQUEST.requester_directory),
            "requester_oid": str(REQUEST.requester_oid),
            "prompt": "dup-investigate-a5/6",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    expected = hashlib.sha256(canonical.encode()).hexdigest()
    assert approval_digest(REQUEST, "dup-investigate-a5/6") == expected


def test_digest_uses_lowercase_hyphenated_uuids() -> None:
    upper = UUID(str(REQUEST.tenant_id).upper())
    assert approval_digest(replace(REQUEST, tenant_id=upper), DIRECT.version) == approval_digest(
        REQUEST, DIRECT.version
    )


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": UUID(int=1)},
        {"case_id": UUID(int=2)},
        {"run_no": 4},
        {"requester_directory": UUID(int=3)},
        {"requester_oid": UUID(int=4)},
    ],
)
def test_any_field_or_prompt_change_changes_the_digest(change: dict[str, object]) -> None:
    base = approval_digest(REQUEST, A5.version)
    assert approval_digest(replace(REQUEST, **change), A5.version) != base  # type: ignore[arg-type]
    assert approval_digest(REQUEST, DIRECT.version) != base


def test_settings_prompts_are_exactly_the_fixed_prompts() -> None:
    assert set(typing.get_args(AgentPrompt)) == set(PROMPTS)


@pytest.mark.parametrize("env", [None, ""])
def test_the_prompt_setting_defaults_to_the_direct_route(
    monkeypatch: pytest.MonkeyPatch, env: str | None
) -> None:
    monkeypatch.delenv("SPA_AGENT_PROMPT", raising=False)
    if env is not None:
        monkeypatch.setenv("SPA_AGENT_PROMPT", env)  # Compose passes an unset variable as empty
    assert AgentSettings().prompt == DIRECT.version


def test_the_prompt_setting_names_a_fixed_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_AGENT_PROMPT", A5.version)
    assert AgentSettings().prompt == A5.version
    monkeypatch.setenv("SPA_AGENT_PROMPT", "dup-investigate/1")
    with pytest.raises(ValidationError):
        AgentSettings()
