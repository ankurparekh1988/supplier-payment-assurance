"""The one-request approval (design §9.4): its digest, settings and run number."""

import hashlib
import json
import typing
from dataclasses import replace
from uuid import UUID

import pytest
from pydantic import ValidationError

from spa.agent.prompts import A5, DIRECT, PROMPTS
from spa.app.investigations import RunRequest
from spa.live import EveryRun, FixedApproval, approval_digest, next_run_no
from spa.settings import MAX_APPROVALS, AgentPrompt, AgentSettings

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
            "prompt": "dup-investigate-a5/5",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    expected = hashlib.sha256(canonical.encode()).hexdigest()
    assert approval_digest(REQUEST, "dup-investigate-a5/5") == expected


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


def test_approval_run_number_is_current_plus_one_with_zero_when_absent() -> None:
    assert (next_run_no(None), next_run_no(0), next_run_no(3)) == (1, 1, 4)


def test_fixed_approval_matches_only_its_request() -> None:
    approval = FixedApproval((approval_digest(REQUEST, A5.version),), A5)
    assert approval.prompt is A5
    assert approval.digest(REQUEST) == approval_digest(REQUEST, A5.version)
    assert approval.digest(replace(REQUEST, run_no=4)) is None
    assert FixedApproval((approval_digest(REQUEST, A5.version),), DIRECT).digest(REQUEST) is None


def test_a_batch_approval_matches_each_listed_request_and_no_other() -> None:
    later = replace(REQUEST, run_no=REQUEST.run_no + 1)
    listed = (approval_digest(REQUEST, DIRECT.version), approval_digest(later, DIRECT.version))
    approval = FixedApproval(listed, DIRECT)
    assert (approval.digest(REQUEST), approval.digest(later)) == listed
    assert approval.digest(replace(REQUEST, run_no=REQUEST.run_no + 2)) is None


def test_settings_take_up_to_four_distinct_digests(monkeypatch: pytest.MonkeyPatch) -> None:
    four = tuple(c * 64 for c in "abcd")
    monkeypatch.setenv("SPA_AGENT_APPROVAL", ",".join(four))
    monkeypatch.setenv("SPA_AGENT_PROMPT", "dup-investigate/5")
    assert AgentSettings().approvals == four
    assert MAX_APPROVALS == 4


def test_every_run_approves_each_request_with_its_own_digest() -> None:
    approval = EveryRun(DIRECT)
    assert approval.digest(REQUEST) == approval_digest(REQUEST, DIRECT.version)


def test_settings_prompts_are_exactly_the_fixed_prompts() -> None:
    assert set(typing.get_args(AgentPrompt)) == set(PROMPTS)


def test_settings_unset_are_not_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPA_AGENT_APPROVAL", raising=False)
    monkeypatch.delenv("SPA_AGENT_PROMPT", raising=False)
    assert not AgentSettings().approved


def test_settings_with_both_are_approved(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_AGENT_APPROVAL", "a" * 64)
    monkeypatch.setenv("SPA_AGENT_PROMPT", "dup-investigate/5")
    settings = AgentSettings()
    assert settings.approved and settings.prompt == "dup-investigate/5"


@pytest.mark.parametrize(
    ("approval", "prompt"),
    [
        ("a" * 64, None),
        (None, "dup-investigate/5"),
        ("A" * 64, "dup-investigate/5"),
        ("a" * 63, "dup-investigate/5"),
        ("a" * 64, "dup-investigate/1"),
        ("a" * 64 + "," + "a" * 64, "dup-investigate/5"),  # the same run twice
        (",".join(c * 64 for c in "abcde"), "dup-investigate/5"),  # beyond a day's claims
        ("a" * 64 + ",", "dup-investigate/5"),
        ("a" * 64 + ", " + "b" * 64, "dup-investigate/5"),
    ],
)
def test_malformed_approval_settings_fail_before_any_receive(
    monkeypatch: pytest.MonkeyPatch, approval: str | None, prompt: str | None
) -> None:
    for name, value in (("SPA_AGENT_APPROVAL", approval), ("SPA_AGENT_PROMPT", prompt)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        AgentSettings()
