import pytest

from spa.db.window import main

EPOCH = "01900000-0000-7000-8000-000000000000"


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["sideways"],
        ["advance", "--to", "RESTORING", "--epoch", EPOCH],  # a restore begins elsewhere
        ["advance", "--to", "OPEN"],
        ["begin-restore", "--epoch", "not-a-uuid"],
        ["logins", "--enable"],
        ["logins", "--enable", "spa_app", "--disable", "spa_app"],
        ["obligations"],
    ],
)
def test_bad_arguments_are_refused_before_connecting(argv: list[str]) -> None:
    assert main(argv) == 2


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["dump", "--epoch", EPOCH],
        ["restore", "--archive", "a.dump", "--manifest", "m.json"],
        ["verify", "--manifest", "m.json"],
    ],
)
def test_checkpoint_steps_refuse_bad_arguments_before_connecting(argv: list[str]) -> None:
    from spa.db.checkpoint import main as checkpoint

    assert checkpoint(argv) == 2
