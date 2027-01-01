"""``python -m spa.ledger``: the owner's spend-ledger commands and the snapshot run.

Owner commands sign in with the owner's Azure CLI identity and refuse any other.
``set-limits`` changes an open month's limits at once, from its arguments: every change is
recorded with the limits before and after, so it needs no new budget file.
Budget files are read from one resolved ``origin/main`` commit (reviewed in a PR) and
bound by their git blob hash, whose exact bytes are the ones parsed; the working tree is
never trusted. Output is amounts and codes only, and identities are masked. A check that
isn't OK exits non-zero.
"""

import argparse
import asyncio
import re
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
    LimitChange,
    NotOwnerError,
    OwnerOps,
    Snapshotter,
    maintain,
    micro_usd,
    parse_budget,
)
from spa.domain.ledger import Allocation, BudgetError, Month
from spa.main import ledger_stores
from spa.settings import LedgerSettings

Runner = Callable[[Sequence[str]], str]
_MONTH = re.compile(r"\d{4}-(0[1-9]|1[0-2])")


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


def reviewed_revision(run: Runner = _git) -> str:
    """The commit ``origin/main`` points at now, resolved once per command."""
    revision = run(["rev-parse", "--verify", "origin/main^{commit}"]).strip()
    if not revision:
        raise CommittedFileError("origin/main can't be resolved")
    return revision


def committed(path: str, revision: str, run: Runner = _git) -> tuple[dict[str, Any], str]:
    """A budget file as committed at ``revision``, and its blob hash.

    The bytes parsed are the blob's own (``git cat-file``), so the recorded hash is
    always of what was used, even if ``origin/main`` moves meanwhile.

    Args:
        path (str): Repository path, e.g. ``ops/budget/2026-12.yaml``.
        revision (str): The commit from :func:`reviewed_revision`.
        run (Runner): Tests only; runs git and returns its output.

    Returns:
        tuple[dict[str, Any], str]: The parsed YAML and the blob hash.

    Raises:
        CommittedFileError: If the file isn't in that commit, or isn't a mapping.
    """
    blob = run(["rev-parse", "--verify", f"{revision}:{path}"]).strip()
    if not blob:
        raise CommittedFileError("not committed on origin/main")
    data = yaml.safe_load(run(["cat-file", "blob", blob]))
    if not isinstance(data, dict):
        raise CommittedFileError("not a budget file")
    return data, blob


def budget_file(month: str, n: int, revision: str, run: Runner = _git) -> BudgetFile:
    """The opening file (n = 0) or top-up ``n`` of ``month``, from ``revision``.

    Raises:
        CommittedFileError: If the file's own month or top-up number isn't the one asked for.
    """
    if not _MONTH.fullmatch(month) or n < 0:
        raise CommittedFileError("month must be YYYY-MM and n non-negative")
    name = f"{month}.yaml" if n == 0 else f"{month}-topup-{n}.yaml"
    data, blob = committed(f"ops/budget/{name}", revision, run)
    file = parse_budget(data, blob=blob)
    if (file.month, file.n) != (month, n):
        raise CommittedFileError(f"{name} is not {month} file {n}")
    return file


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
    for name in ("open-month", "enable", "reprice", "status", "close-month", "selftest"):
        commands.add_parser(name).add_argument("month")
    for name in ("disable", "reconcile", "snapshot"):
        commands.add_parser(name)
    billing = commands.add_parser("record-billing")
    billing.add_argument("month")
    billing.add_argument("usd", type=Decimal)
    write_off = commands.add_parser("write-off")
    write_off.add_argument("month")
    write_off.add_argument("n", type=int)
    limits = commands.add_parser("set-limits", help="change an open month's limits now")
    limits.add_argument("month")
    limits.add_argument("--runs-per-day", type=int)
    limits.add_argument("--cap-total-usd")
    for flag, what in (
        ("--cap", "ALLOCATION=USD"), ("--direct", "PURPOSE=USD"),
        ("--f0-per-day", "SERVICE=RECORDS"), ("--f0-per-month", "SERVICE=RECORDS"),
    ):  # fmt: skip
        limits.add_argument(flag, action="append", default=[], metavar=what)
    return parser


def _pairs(values: Sequence[str], flag: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for value in values:
        name, sep, amount = value.partition("=")
        if not sep or not name or not amount:
            raise BudgetError(f"{flag} takes NAME=VALUE")
        found[name] = amount
    return found


def _count(value: str, name: str) -> int:
    if not value.isdigit():
        raise BudgetError(f"{name} must be a whole number")
    return int(value)


def limit_change(args: argparse.Namespace) -> LimitChange:
    """The ``set-limits`` arguments as a change: only the limits named are changed."""
    total = args.cap_total_usd
    return LimitChange(
        runs_per_day=args.runs_per_day,
        cap_total=None if total is None else micro_usd(total, "--cap-total-usd"),
        caps={k: micro_usd(v, f"--cap {k}") for k, v in _pairs(args.cap, "--cap").items()},
        direct_purposes={
            k: micro_usd(v, f"--direct {k}") for k, v in _pairs(args.direct, "--direct").items()
        },
        f0_per_day={
            k: _count(v, f"--f0-per-day {k}")
            for k, v in _pairs(args.f0_per_day, "--f0-per-day").items()
        },
        f0_per_month={
            k: _count(v, f"--f0-per-month {k}")
            for k, v in _pairs(args.f0_per_month, "--f0-per-month").items()
        },
    )


async def run(args: argparse.Namespace, settings: LedgerSettings) -> tuple[str, bool]:
    """Run one command; returns what to print and whether every check was OK."""
    async with ledger_stores(settings) as (store, snapshots, caller):
        if args.command == "snapshot":
            verdict = await Snapshotter(store, snapshots).run()
            return f"snapshot: {verdict.status}", verdict.status == "OK"
        ledger = Ledger(store, snapshots, caller=caller)
        if args.command == "reconcile":
            verdict = await maintain(ledger)
            return f"maintained: {verdict.status}", verdict.status == "OK"
        owner = OwnerOps(ledger, owner=settings.owner_object_id or "")
        if args.command == "open-month":
            await owner.open_month(budget_file(args.month, 0, reviewed_revision()))
        elif args.command == "enable":
            await owner.enable(args.month)
        elif args.command == "reprice":
            await owner.reprice(args.month)
        elif args.command == "disable":
            totals = await owner.disable()
            sent, unknown = _usd(totals["sent"]), _usd(totals["unknown"])
            return f"disabled; outstanding sent {sent}, unknown {unknown}", True
        elif args.command == "close-month":
            await owner.close_month(args.month)
        elif args.command == "record-billing":
            await owner.record_billing(args.month, int(args.usd * 1_000_000))
        elif args.command == "write-off":
            revision = reviewed_revision()
            chain = [budget_file(args.month, i, revision) for i in range(args.n)]
            await owner.write_off(chain, budget_file(args.month, args.n, revision))
        elif args.command == "set-limits":
            await owner.set_limits(args.month, limit_change(args))
        elif args.command == "selftest":
            report = await owner.selftest(args.month)
            return "\n".join(f"{k}: {v}" for k, v in report.items()), report["result"] == "ok"
        found = await ledger.read_month(args.month)
        status = describe(found[0]) if found else f"month {args.month}: no row"
        return f"{status}\ncaller {_mask(caller)}", True


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point: 0 when done and every check OK, 1 when refused or a check failed."""
    args = _parser().parse_args(argv)
    settings = LedgerSettings()
    if not settings.configured:
        print("SPA_LEDGER_TABLE_ENDPOINT is not set", file=sys.stderr)
        return 2
    try:
        text, ok = asyncio.run(run(args, settings))
    except (Refused, BudgetError, CommittedFileError, NotOwnerError) as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 1
    print(text)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
