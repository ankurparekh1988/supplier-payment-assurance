"""A re-run open resumes from what the database and the window's records show, or refuses."""

import pytest
from scripts.window.phase import PhaseError, Records, decide

E = "019b0000-0000-7000-8000-00000000000e"
PRIOR = "019b0000-0000-7000-8000-000000000001"
SOURCE = Records(source={"source": "restored", "epoch": PRIOR}, verified=None)
VERIFIED = Records(source=SOURCE.source, verified={"epoch": E})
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
    ],
)
def test_anything_else_refuses(relations: int, state: str | None, records: Records) -> None:
    with pytest.raises(PhaseError):
        decide(E, relations, state, records)
