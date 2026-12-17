"""The API's case-level provenance rule is the migration's, word for word."""

import importlib

from spa.db.cases import PROVENANCE_COMBINE


def test_case_queries_combine_provenance_exactly_as_the_migration_does() -> None:
    migration = importlib.import_module("spa.db.migrations.versions.0012_case_provenance")
    assert migration.COMBINE == PROVENANCE_COMBINE
