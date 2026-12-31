"""The anomaly migration pins the frozen rule the domain runs."""

import importlib

from spa.domain import anomalies as anom


def test_the_migration_accepts_only_the_frozen_anomaly_rule() -> None:
    migration = importlib.import_module("spa.db.migrations.versions.0020_anomalies")
    assert migration.FINGERPRINT == anom.EXPECTED_FINGERPRINT == anom.fingerprint()
