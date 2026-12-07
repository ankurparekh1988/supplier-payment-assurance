"""The statistics precondition of the worker's writes, and the relations it covers.

A relation whose statistics record no live rows on nonzero pages (``reltuples = 0`` with
``relpages > 0``) looks empty to the planner, and a write's key probes can then match the
tenant alone instead of one row and run past the statement limit (the known adverse
state). It follows an ANALYZE while the table held only dead rows, or one that overlapped
another transaction's uncommitted insert, whose rows ANALYZE doesn't count; both are
reproduced in tests. The state doesn't prove dead rows exist.

Each write transaction reads these catalog columns for its stage's relations, after its
locks and checks and before its first write, and refuses with ``MaintenanceRequiredError``
instead of starting the write. The owner's ``maintain`` command (``spa.db.maintain``)
clears the state for the same relations.

This is a precondition of the supported sequential workflow, read at each write boundary:
not a guarantee about plans, and not atomic against a later statistics change.
"""

from typing import Literal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.ingest import MaintenanceRequiredError

Stage = Literal["normalize", "resolve", "detect", "cases"]

# Each stage's relations: every relation its write transactions read, or probe through
# foreign keys and guard triggers. Exempt everywhere: ``tenant`` (keyed by its id alone,
# so a tenant-only match can't stand in for a key probe), ``audit_event`` (append-only,
# referencing only ``tenant``, never read by a write) and ``normalized_version`` (one row
# per version, inserted by a trigger, never read by a write). Pinned against the catalog
# by tests/integration/db/test_statistics.py.
_SUPPLIERS = ("supplier_key", "supplier", "supplier_alias", "supplier_resolution")
_RUNS = ("duplicate_run", "duplicate_run_slot", "duplicate_reversal", "duplicate_flag",
         "duplicate_run_seal")  # fmt: skip
STAGES: dict[Stage, tuple[str, ...]] = {
    "normalize": ("payment", "payment_rejection", "raw_row", "source_manifest"),
    "resolve": ("payment", "source_manifest", *_SUPPLIERS),
    "detect": ("payment", "source_manifest", "import_run", *_SUPPLIERS, *_RUNS),
    "cases": (
        "payment", "source_manifest", "import_run", "supplier_resolution", *_RUNS,
        "case_build", "case_build_target", "case_build_batch_plan", "review_case",
        "case_revision", "case_revision_seal", "case_flag", "case_payment", "case_build_case",
        "case_link", "case_build_supersede", "case_build_batch", "case_build_seal",
        "review_decision",
    ),
}  # fmt: skip

# The cast to regclass refuses a missing relation; the caller checks the rest.
_STATE = text(
    "SELECT n.nspname, c.relname, CAST(c.relkind AS text) AS relkind, c.reltuples, c.relpages "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE c.oid = ANY(CAST(:relations AS regclass[]))"
)


class StatisticsUnverifiedError(Exception):
    """The catalog read didn't return exactly the stage's tables: readiness is unknown."""


async def require_statistics(connection: AsyncConnection, stage: Stage) -> None:
    """Refuse the write unless none of the stage's relations is in the known adverse state.

    Run inside the write's own transaction, after its locks and checks and immediately
    before its first write; it reads only the catalog and writes nothing.

    Args:
        connection (AsyncConnection): The write's transaction.
        stage (Stage): The stage whose relations the write probes.

    Raises:
        MaintenanceRequiredError: A relation has ``reltuples = 0`` and ``relpages > 0``.
        StatisticsUnverifiedError: A relation is missing, duplicated or not a table.
    """
    names = STAGES[stage]
    rows = (
        await connection.execute(_STATE, {"relations": [f"spa.{name}" for name in names]})
    ).all()
    if (
        len(rows) != len(names)
        or {r.relname for r in rows} != set(names)
        or any(r.nspname != "spa" or r.relkind != "r" for r in rows)
    ):
        raise StatisticsUnverifiedError(stage)
    adverse = sorted(r.relname for r in rows if r.reltuples == 0 and r.relpages > 0)
    if adverse:
        raise MaintenanceRequiredError(stage, adverse)
