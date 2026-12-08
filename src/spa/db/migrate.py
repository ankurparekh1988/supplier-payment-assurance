"""Run Alembic migrations as ``spa_migrator``.

Run with ``python -m spa.db.migrate upgrade head`` (or ``downgrade base``), with
``SPA_MIGRATOR_DATABASE_URL`` and ``SPA_MIGRATOR_DATABASE_PASSWORD``. No ``alembic.ini``
is needed: the configuration is built here, so the same command works from a checkout
and from the image.
"""

import sys

from alembic import command
from alembic.config import Config

from spa.db.auth import DatabaseAuth, database_url_with_password
from spa.db.preflight import PreflightError
from spa.settings import MigratorSettings

VERSION_SCHEMA = "spa"
"""Alembic's version table lives in the application schema, owned by the migrator."""


def alembic_config(database_url: str, auth: DatabaseAuth) -> Config:
    """Build the Alembic configuration for one database.

    Args:
        database_url (str): Async PostgreSQL URL for ``spa_migrator``.
        auth (DatabaseAuth): How the migrator authenticates.

    Returns:
        Config: The configuration. The URL object and the authentication travel in
            ``attributes``, so a password is never rendered into a string setting.
    """
    config = Config()
    config.set_main_option("script_location", "spa.db:migrations")
    config.attributes["url"] = database_url_with_password(database_url, auth.password)
    config.attributes["auth"] = auth
    return config


def main(argv: list[str] | None = None) -> int:
    """Upgrade or downgrade to a revision.

    Args:
        argv (list[str] | None): ``["upgrade" | "downgrade", revision]``; defaults to
            the process arguments.

    Returns:
        int: 0 on success, 1 when the preflight check refuses, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 2 or args[0] not in {"upgrade", "downgrade"}:
        print("usage: python -m spa.db.migrate upgrade|downgrade <revision>", file=sys.stderr)
        return 2
    settings = MigratorSettings()
    config = alembic_config(settings.database_url.get_secret_value(), settings.auth())
    try:
        if args[0] == "upgrade":
            command.upgrade(config, args[1])
        else:
            command.downgrade(config, args[1])
    except PreflightError as exc:
        print(f"migration refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
