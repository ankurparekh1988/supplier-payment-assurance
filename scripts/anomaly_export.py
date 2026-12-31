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
import csv
import gzip
import io
from datetime import date
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from spa.db.duplicates import PostgresDuplicateStore
from spa.db.engine import identity_engine, require_identity
from spa.db.outbox import bounded
from spa.db.source_scope import use_tenant
from spa.domain import duplicates as dup
from spa.settings import DatabaseJobSettings

SOURCE = "leeds-spending"
_SOURCE_ROWS = text("SELECT count(*) FROM spa.payment WHERE tenant_id = :t AND manifest_id = :m")


def _months(first: date, last: date) -> list[date]:
    out, m = [], first
    while m <= last:
        out.append(m)
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


async def read(
    tenant: UUID, first: date, last: date
) -> tuple[list[dup.Row], list[dup.Slot], dict[date, int]]:
    """Read every current resolved version's rows, the month slots and source counts."""
    settings = DatabaseJobSettings()
    async with identity_engine(settings.database_url.get_secret_value(), settings.auth()) as engine:
        await require_identity(engine, "spa_worker")
        store = PostgresDuplicateStore(engine)
        slots = await store.snapshot(tenant, SOURCE, _months(first, last))
        rows: list[dup.Row] = []
        source: dict[date, int] = {}
        for s in slots:
            source[s.period] = 0
            if s.state is dup.SlotState.CURRENT_RESOLVED and s.manifest_id is not None:
                rows.extend((await store.read_version(tenant, s.manifest_id, None)).rows)
                async with bounded(engine) as connection:
                    await use_tenant(connection, tenant)
                    key = {"t": tenant, "m": s.manifest_id}
                    source[s.period] = int(
                        (await connection.execute(_SOURCE_ROWS, key)).scalar() or 0
                    )
    return rows, slots, source


def write(
    tenant: UUID, rows: list[dup.Row], slots: list[dup.Slot], source: dict[date, int], out: Path
) -> int:
    """Write ``payments.csv.gz`` and ``slots.csv``; return the months current."""
    out.mkdir(parents=True, exist_ok=True)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(
        ["tenant", "id", "manifest_id", "period", "record", "date", "amount", "supplier"]
    )
    for r in sorted(rows, key=lambda r: r.order):
        writer.writerow(
            [tenant, r.id, r.manifest_id, r.period, r.record, r.date, f"{r.amount:.2f}", r.supplier]
        )
    (out / "payments.csv.gz").write_bytes(gzip.compress(buffer.getvalue().encode(), mtime=0))
    with (out / "slots.csv").open("w", encoding="utf-8", newline="\n") as f:
        f.write("period,state,source_rows\n")
        for s in slots:
            f.write(f"{s.period.isoformat()[:7]},{s.state.value},{source[s.period]}\n")
    return sum(1 for s in slots if s.state is dup.SlotState.CURRENT_RESOLVED)


def _month(value: str) -> date:
    return date.fromisoformat(f"{value}-01")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m scripts.anomaly_export")
    parser.add_argument("--tenant", type=UUID, required=True)
    parser.add_argument("--first", type=_month, required=True)
    parser.add_argument("--last", type=_month, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    rows, slots, source = asyncio.run(read(args.tenant, args.first, args.last))
    current = write(args.tenant, rows, slots, source, args.out)
    print(f"exported rows {len(rows)}, current months {current}")


if __name__ == "__main__":
    main()
