"""Export one tenant's resolved rows for the anomaly comparison: ids, dates and amounts only.

The rows are read the way ``anom/1`` reads them (each current resolved version, through the
duplicate store), so the comparison sees exactly what detection sees. No names, references
or descriptions leave the database. Runs as the worker against a local database:

    SPA_DATABASE_URL=postgresql+asyncpg://spa_worker@127.0.0.1:5436/spa \\
    SPA_DATABASE_PASSWORD=... SPA_WINDOW_STATE=local-open \\
    uv run python -m scripts.anomaly_export --tenant <uuid> --first 2026-04 --last 2026-09 \\
        --out captures/anomaly/data
"""

import argparse
import asyncio
from datetime import date
from pathlib import Path
from uuid import UUID

from spa.db.anomalies import _SOURCE_ROWS
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.engine import identity_engine, require_identity
from spa.db.outbox import bounded
from spa.db.source_scope import use_tenant
from spa.domain import anomalies as anom
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml.data import month, write_data
from spa.settings import DatabaseJobSettings

SOURCE = "leeds-spending"


async def read(
    tenant: UUID, first: date, last: date
) -> tuple[list[dup.Row], list[dup.Slot], dict[date, int]]:
    """Read every current resolved version's rows, the month slots and source counts."""
    settings = DatabaseJobSettings()
    async with identity_engine(settings.database_url.get_secret_value(), settings.auth()) as engine:
        await require_identity(engine, "spa_worker")
        store = PostgresDuplicateStore(engine)
        slots = await store.snapshot(tenant, SOURCE, anom._months(first, last))
        rows: list[dup.Row] = []
        source = {s.period: 0 for s in slots}
        current = [
            (s.period, s.manifest_id)
            for s in slots
            if s.state is dup.SlotState.CURRENT_RESOLVED and s.manifest_id is not None
        ]
        for _, manifest in current:
            rows.extend((await store.read_version(tenant, manifest, None)).rows)
        async with bounded(engine) as connection:
            await use_tenant(connection, tenant)
            for period, manifest in current:
                key = {"t": tenant, "m": manifest}
                source[period] = int((await connection.execute(_SOURCE_ROWS, key)).scalar() or 0)
    return rows, slots, source


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m scripts.anomaly_export")
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--first", type=month, required=True)
    parser.add_argument("--last", type=month, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows, slots, source = asyncio.run(read(args.tenant, args.first, args.last))
    write_data(args.out, [Payment(args.tenant, r) for r in rows], slots, source)
    current = sum(1 for s in slots if s.state is dup.SlotState.CURRENT_RESOLVED)
    print(f"exported rows {len(rows)}, current months {current}")


if __name__ == "__main__":
    main()
