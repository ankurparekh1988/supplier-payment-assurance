import pytest

from spa.db.auth import DatabaseAuth, DatabaseAuthMode
from spa.db.migrate import alembic_config, main


@pytest.mark.parametrize("argv", [[], ["upgrade"], ["sideways", "head"], ["upgrade", "head", "x"]])
def test_bad_arguments_are_refused_before_connecting(argv: list[str]) -> None:
    assert main(argv) == 2


def test_the_password_never_becomes_a_string_option() -> None:
    auth = DatabaseAuth(DatabaseAuthMode.PASSWORD, "s3cret")
    config = alembic_config("postgresql+asyncpg://spa_migrator@db/spa", auth)
    assert config.attributes["url"].password == "s3cret"
    assert config.attributes["auth"] is auth
    assert "s3cret" not in repr(config.attributes["url"])
    assert config.get_main_option("script_location") == "spa.db:migrations"
