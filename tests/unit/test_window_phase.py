"""A re-run open resumes from what the database and the window's records show, or refuses."""

from typing import Any

import pytest
from scripts.window.phase import PhaseError, Records, decide

E = "019b0000-0000-7000-8000-00000000000e"
PRIOR = "019b0000-0000-7000-8000-000000000001"
PINNED: dict[str, Any] = {
    "source": "restored",
    "epoch": PRIOR,
    "generation": "019b0000-0000-7000-8000-0000000000aa",
    "proof_sha256": "a" * 64,
}
PROOF_OF_VERIFY: dict[str, Any] = {
    "epoch": E,
    "source": PINNED,
    "verified_at": "2026-12-20T10:00:00Z",
    "run": "https://github.com/o/r/actions/runs/1/attempts/1",
}
SOURCE = Records(source=PINNED, verified=None)
VERIFIED = Records(source=PINNED, verified=PROOF_OF_VERIFY)
FIRST = Records(source={"source": "first"}, verified=None)
NONE = Records(source=None, verified=None)


@pytest.mark.parametrize(
    ("relations", "state", "records", "phase"),
    [
        (0, None, NONE, "restore"),  # nothing restored yet
        (0, None, SOURCE, "restore"),  # the pinned source, again
        (3, f"window CLOSED epoch={PRIOR} seq=9", SOURCE, "verify"),  # restored, not verified
        (3, f"window CLOSED epoch={PRIOR} seq=9", VERIFIED, "start"),  # verified, not begun
        (3, f"window RESTORING epoch={E} seq=10", VERIFIED, "start"),  # begun: resume, no restore
        (3, "window CLOSED epoch=None seq=0", FIRST, "start"),  # first window, migrated
        (3, f"window RESTORING epoch={E} seq=1", FIRST, "start"),
    ],
)
def test_resumable_phases(relations: int, state: str | None, records: Records, phase: str) -> None:
    assert decide(E, relations, state, records) == phase


def _verified(**change: Any) -> Records:
    return Records(source=PINNED, verified=PROOF_OF_VERIFY | change)


@pytest.mark.parametrize(
    ("relations", "state", "records"),
    [
        (3, f"window OPEN epoch={E} seq=11", VERIFIED),  # already open: close it instead
        (3, f"window CLOSING epoch={E} seq=12", VERIFIED),
        (3, f"window CLOSED epoch={E} seq=13", VERIFIED),
        (3, f"window RESTORING epoch={E} seq=10", SOURCE),  # begun without a verified restore
        (3, f"window RESTORING epoch={PRIOR} seq=10", VERIFIED),  # another epoch's start
        (3, f"window CLOSED epoch={PRIOR} seq=9", NONE),  # data with no record of its source
        (3, "window CLOSED epoch=None seq=0", SOURCE),  # empty-migrated, but a restore was pinned
        (3, None, NONE),  # relations, but no window state: unknown contents
        (0, None, Records(source={"source": "unknown"}, verified=None)),
        (3, "something else", VERIFIED),
        # Evidence that contradicts what is there, or itself, stops the run.
        (0, None, VERIFIED),  # verified, yet the database is empty
        (3, f"window CLOSED epoch={PRIOR} seq=9", _verified(source=PINNED | {"generation": "x"})),
        (
            3,
            f"window CLOSED epoch={PRIOR} seq=9",
            _verified(source=PINNED | {"proof_sha256": "b" * 64}),
        ),
        (3, f"window CLOSED epoch={PRIOR} seq=9", _verified(epoch=PRIOR)),
        (3, f"window CLOSED epoch={PRIOR} seq=9", _verified(verified_at="yesterday")),
        (3, f"window CLOSED epoch={PRIOR} seq=9", _verified(run="")),
        (
            3,
            f"window RESTORING epoch={E} seq=1",
            Records(source={"source": "first"}, verified=PROOF_OF_VERIFY),
        ),
        (3, f"window CLOSED epoch={PRIOR} seq=9", Records(source=None, verified=PROOF_OF_VERIFY)),
        (
            0,
            None,
            Records(source={"source": "restored", "epoch": PRIOR}, verified=None),
        ),  # incomplete pin
        # The pinned source's epoch, but not closed: a new window starts only from CLOSED.
        (3, f"window OPEN epoch={PRIOR} seq=9", SOURCE),
        (3, f"window CLOSING epoch={PRIOR} seq=9", SOURCE),
        (3, f"window OPEN epoch={PRIOR} seq=9", VERIFIED),
        (3, f"window CLOSING epoch={PRIOR} seq=9", VERIFIED),
    ],
)
def test_anything_else_refuses(relations: int, state: str | None, records: Records) -> None:
    with pytest.raises(PhaseError):
        decide(E, relations, state, records)


def test_the_verifying_run_must_be_this_repositorys() -> None:
    state = f"window CLOSED epoch={PRIOR} seq=9"
    ours = "https://github.com/o/r/actions/runs/"
    assert decide(E, 3, state, VERIFIED, run_prefix=ours) == "start"
    with pytest.raises(PhaseError):
        decide(E, 3, state, VERIFIED, run_prefix="https://github.com/other/r/actions/runs/")
