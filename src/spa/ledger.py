"""``python -m spa.ledger``: the owner's spend-ledger commands and the snapshot run.

Owner commands sign in with the owner's Azure CLI identity and refuse any other.
Budget files are read from ``origin/main`` (reviewed in a PR) and bound by their git
blob hash; the working tree is never trusted. Output is amounts and codes only, and
identities are masked.
"""

import argparse
import asyncio
import shutil
import subprocess
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal
from typing import Any

import yaml

from spa.app.spend import Ledger, Refused
from spa.app.spend_owner import (
    BudgetFile,
    NotOwnerError,
    OwnerOps,
    Snapshotter,
    maintain,
    parse_budget,
)
from spa.domain.ledger import Allocation, BudgetError, Month
from spa.main import ledger_stores
from spa.settings import LedgerSettings

Runner = Callable[[Sequence[str]], str]


class CommittedFileError(RuntimeError):
    """A budget file isn't committed on ``origin/main``."""


def _git(arguments: Sequence[str]) -> str:
    git = shutil.which("git")
    if git is None:
        raise CommittedFileError("git is not available")
    result = subprocess.run(  # noqa: S603 - fixed git arguments, no shell
        [git, *arguments], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise CommittedFileError("not committed on origin/main")
    return result.stdout


def committed(path: str, run: Runner = _git) -> tuple[dict[str, Any], str]:
    """A budget file as committed on ``origin/main``, and its blob hash.

    Args:
        path (str): Repository path, e.g. ``ops/budget/2026-12.yaml``.
        run (Runner): Tests only; runs git and returns its output.

    Returns:
        tuple[dict[str, Any], str]: The parsed YAML and the blob hash.

    Raises:
        CommittedFileError: If the file isn't on ``origin/main``, or isn't a mapping.
    """
    blob = run(["rev-parse", f"origin/main:{path}"]).strip()
    data = yaml.safe_load(run(["show", f"origin/main:{path}"]))
    if not isinstance(data, dict) or not blob:
        raise CommittedFileError("not a budget file")
    return data, blob


def budget_file(month: str, n: int, run: Runner = _git) -> BudgetFile:
    """The opening file (n = 0) or top-up ``n`` of ``month``, from ``origin/main``."""
    name = f"{month}.yaml" if n == 0 else f"{month}-topup-{n}.yaml"
    data, blob = committed(f"ops/budget/{name}", run)
    return parse_budget(data, blob=blob)


def _usd(micro: int) -> str:
    return f"${Decimal(micro) / 1_000_000:.6f}"


def _mask(identity: str) -> str:
    return identity[:4] + "…" if len(identity) > 4 else "…"


def describe(month: Month) -> str:
    """One month's state as amounts and codes only."""
    dev = month.counters(Allocation.DEV)
    lines = [
        f"month {month.key}: state={month.state} enabled={month.enabled} "
        f"reason={month.disabled_reason or '-'} generation={month.generation}",
        f"  total cap {_usd(month.cap_total)}, used {_usd(month.total_used())}",
        f"  dev cap {_usd(dev.cap)}: open {_usd(dev.direct_open)}, unknown {_usd(dev.unknown)}, "
        f"settled {_usd(dev.settled)}, encumbered {_usd(dev.encumbered)}, "
        f"written off {_usd(dev.written_off)}, late excess {_usd(dev.late_excess)}",
        f"  today {month.day}: runs {month.day_agent_runs}/{month.day_agent_max}",
    ]
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m spa.ledger", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("open-month", "enable", "status", "close-month", "selftest"):
        commands.add_parser(name).add_argument("month")
    for name in ("disable", "reconcile", "snapshot"):
        commands.add_parser(name)
    billing = commands.add_parser("record-billing")
    billing.add_argument("month")
    billing.add_argument("usd", type=Decimal)
    write_off = commands.add_parser("write-off")
    write_off.add_argument("month")
    write_off.add_argument("n", type=int)
    return parser


async def run(args: argparse.Namespace, settings: LedgerSettings) -> str:
    """Run one command; returns what to print."""
    async with ledger_stores(settings) as (store, snapshots, caller):
        if args.command == "snapshot":
            return f"snapshot: {(await Snapshotter(store, snapshots).run()).status}"
        ledger = Ledger(store, snapshots, caller=caller)
        if args.command == "reconcile":
            return f"maintained: {(await maintain(ledger)).status}"
        owner = OwnerOps(ledger, owner=settings.owner_object_id or "")
        if args.command == "open-month":
            await owner.open_month(budget_file(args.month, 0))
        elif args.command == "enable":
            await owner.enable(args.month)
        elif args.command == "disable":
            totals = await owner.disable()
            sent, unknown = _usd(totals["sent"]), _usd(totals["unknown"])
            return f"disabled; outstanding sent {sent}, unknown {unknown}"
        elif args.command == "close-month":
            await owner.close_month(args.month)
        elif args.command == "record-billing":
            await owner.record_billing(args.month, int(args.usd * 1_000_000))
        elif args.command == "write-off":
            chain = [budget_file(args.month, i) for i in range(args.n)]
            await owner.write_off(chain, budget_file(args.month, args.n))
        elif args.command == "selftest":
            report = await owner.selftest(args.month)
            return "\n".join(f"{k}: {v}" for k, v in report.items())
        found = await ledger.read_month(args.month)
        status = describe(found[0]) if found else f"month {args.month}: no row"
        return f"{status}\ncaller {_mask(caller)}"


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point."""
    args = _parser().parse_args(argv)
    settings = LedgerSettings()
    if not settings.configured:
        print("SPA_LEDGER_TABLE_ENDPOINT is not set", file=sys.stderr)
        return 2
    try:
        print(asyncio.run(run(args, settings)))
    except (Refused, BudgetError, CommittedFileError, NotOwnerError) as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
