"""The live agent's composition: one approved, bounded, metered run per consume execution.

``spa.jobs`` composes this only in azure mode with the ledger configured and an approval
set (design §9.3 and §9.4). It sits outside ``spa.agent`` because it wires the database reads,
the case-file steps and the metered adapters together.
"""

import hashlib
import json
from typing import Final, Protocol

from spa.app.ai import Instructions
from spa.app.investigations import RunRequest

APPROVAL_KIND: Final = "spa24.live-approval/1"


def approval_digest(request: RunRequest, prompt: str) -> str:
    """The owner's approval digest for one request and prompt (design §9.4).

    Args:
        request (RunRequest): The intended fresh request: tenant, case, run number and
            requester.
        prompt (str): The prompt version the run will use.

    Returns:
        str: SHA-256 hex over the compact, key-sorted canonical JSON.
    """
    canonical = json.dumps(
        {
            "kind": APPROVAL_KIND,
            "tenant": str(request.tenant_id),
            "case": str(request.case_id),
            "run_no": request.run_no,
            "requester_directory": str(request.requester_directory),
            "requester_oid": str(request.requester_oid),
            "prompt": prompt,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def next_run_no(current: int | None) -> int:
    """The run number the next request for a case creates, for the owner's digest.

    Args:
        current (int | None): The case's current run number; None or 0 when never requested.

    Returns:
        int: One more than the current run, or 1.
    """
    return (current or 0) + 1


class Approval(Protocol):
    """Whether a started run is approved, and the digest its start step consumes."""

    @property
    def prompt(self) -> Instructions:
        """The prompt an approved run uses."""
        ...

    def digest(self, request: RunRequest) -> str | None:
        """The approval digest this request consumes, or None when it isn't approved."""
        ...


class FixedApproval:
    """The configured approval: exactly one request, under exactly one prompt."""

    def __init__(self, digest: str, prompt: Instructions) -> None:
        """Keep the owner's digest and the prompt it names.

        Args:
            digest (str): ``SPA_AGENT_APPROVAL``.
            prompt (Instructions): The prompt ``SPA_AGENT_PROMPT`` names.
        """
        self._digest = digest
        self._prompt = prompt

    @property
    def prompt(self) -> Instructions:
        """The approved prompt.

        Returns:
            Instructions: As configured.
        """
        return self._prompt

    def digest(self, request: RunRequest) -> str | None:
        """The digest when this request and prompt are the approved ones.

        Args:
            request (RunRequest): The started run's locked request fields.

        Returns:
            str | None: The digest, or None for any other request.
        """
        computed = approval_digest(request, self._prompt.version)
        return computed if computed == self._digest else None


class EveryRun:
    """Tests only: every request is approved with its own digest, so each starts once."""

    def __init__(self, prompt: Instructions) -> None:
        """Keep the prompt.

        Args:
            prompt (Instructions): The prompt every run uses.
        """
        self._prompt = prompt

    @property
    def prompt(self) -> Instructions:
        """The prompt.

        Returns:
            Instructions: As given.
        """
        return self._prompt

    def digest(self, request: RunRequest) -> str | None:
        """This request's own digest.

        Args:
            request (RunRequest): The started run's locked request fields.

        Returns:
            str | None: Always the computed digest.
        """
        return approval_digest(request, self._prompt.version)
