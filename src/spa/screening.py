"""Composition root for on-demand screening, as the worker (``spa_worker``).

Run one of::

    python -m spa.screening company search --tenant <uuid> (--supplier <uuid> | --all)
                                           [--capture DIR]
    python -m spa.screening company verify --tenant <uuid> --supplier <uuid> --number N
                                           [--capture DIR]
    python -m spa.screening company unlink --tenant <uuid> --supplier <uuid>
    python -m spa.screening pending --tenant <uuid>

``search`` records candidates and links only a unique exact current active name from a
complete search. ``--all`` searches every supplier whose spellings have a company legal
form and no link yet. ``verify`` prints the profile and links only when the operator
answers ``y`` at the prompt; there is no way to skip it. A supplier without a company
legal form is refused by both, before any request. ``pending`` lists every supplier
whose applicable identity check is not screened, with its reason, then the counts.

No retries, schedule or follow-up. After a 429 nothing more is sent: ``--all`` stops,
says how many suppliers it didn't search, and exits 3. ``--capture`` keeps each
Companies House exchange under DIR for an operator's local development session; scrub
before committing any of it. Output names suppliers and companies for the operator
only: never paste it into public material.

Exit status: 0 when the command ran, including outcomes that leave identity not
screened; 1 on a failure, an unknown or non-company supplier, or a refused write; 2 on
bad arguments; 3 when Companies House throttled the run (429) and it stopped.
"""

import argparse
import asyncio
import logging
import sys
from pathlib import Path
from uuid import UUID

from spa.adapters.companies_house import Capture, CompaniesHouse, Limits, RequestBudget
from spa.app.lifecycle import Gate, Job, RunMode, window_provider
from spa.app.screening import (
    METHOD_LABEL,
    CompanyResolver,
    ConcurrentLinkError,
    Confirm,
    NotApplicableError,
    Outcome,
    Profile,
    SearchResult,
    SupplierNotFoundError,
    VerifyResult,
)
from spa.db.engine import identity_engine, require_identity
from spa.db.screening import PostgresCompanyStore
from spa.db.window_state import Admission, DatabaseWindow
from spa.domain.screening import applies, canonical_number
from spa.settings import DatabaseJobSettings, ScreeningSettings

logger = logging.getLogger("spa.screening")


def log_to_stderr() -> None:
    """Send refusal and failure lines to stderr (not ``spa.main``: it builds the API)."""
    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        logger.addHandler(handler)
        logger.setLevel(logging.INFO)


def _uuid(value: str) -> UUID:
    try:
        parsed = UUID(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a UUID") from None
    if str(parsed) != value:
        raise argparse.ArgumentTypeError("expected a lower-case hyphenated UUID")
    return parsed


THROTTLED = 3
"""Exit status when Companies House answered 429 and the run stopped."""


def _number(value: str) -> str:
    number = canonical_number(value)
    if number is None:
        raise argparse.ArgumentTypeError("expected a company number")
    return number


def parse_args(argv: list[str]) -> argparse.Namespace:
    """Parse a screening command line.

    Args:
        argv (list[str]): The arguments, without the program name.

    Returns:
        argparse.Namespace: The command and its options.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.screening")
    commands = parser.add_subparsers(dest="command", required=True)
    company = commands.add_parser("company", help="supplier identity").add_subparsers(
        dest="action", required=True
    )
    search = company.add_parser("search")
    search.add_argument("--tenant", type=_uuid, required=True)
    which = search.add_mutually_exclusive_group(required=True)
    which.add_argument("--supplier", type=_uuid)
    which.add_argument("--all", action="store_true")
    search.add_argument("--capture", type=Path)
    verify = company.add_parser("verify")
    verify.add_argument("--tenant", type=_uuid, required=True)
    verify.add_argument("--supplier", type=_uuid, required=True)
    verify.add_argument("--number", type=_number, required=True)
    verify.add_argument("--capture", type=Path)
    unlink = company.add_parser("unlink")
    unlink.add_argument("--tenant", type=_uuid, required=True)
    unlink.add_argument("--supplier", type=_uuid, required=True)
    pending = commands.add_parser("pending")
    pending.add_argument("--tenant", type=_uuid, required=True)
    return parser.parse_args(argv)


def registry(settings: ScreeningSettings, capture: Path | None) -> CompaniesHouse:
    """Build the Companies House client with the configured limits.

    Args:
        settings (ScreeningSettings): Limits, origin and key.
        capture (Path | None): Keep exchanges here, for a local development session.

    Returns:
        CompaniesHouse: The registry port.
    """
    limits = Limits(
        settings.window_requests, settings.window_seconds, settings.supplier_requests,
        settings.pages, settings.page_size, settings.timeout_seconds,
    )  # fmt: skip
    key = settings.companies_house_api_key
    return CompaniesHouse(
        key.get_secret_value() if key else None, RequestBudget(limits), limits,
        settings.companies_house_url, capture=Capture(capture) if capture else None,
    )  # fmt: skip


def show_search(result: SearchResult) -> None:
    """Print one search's outcome for the operator.

    Args:
        result (SearchResult): The outcome.
    """
    state = result.identity
    print(
        f"supplier {result.supplier_id}: search {result.outcome.value}"
        f"{' (incomplete)' if result.incomplete else ''}; identity {state.state.value}"
        f"{' ' + state.reason.value if state.reason else ''}"
    )
    for c in result.candidates:
        mark = " exact" if c.exact else ""
        print(f"  {c.number}  {c.score:6.2f}{mark}  {c.status}  {c.name}")
    if result.linked is not None and result.linked.method is not None:
        print(f"  linked {result.linked.number}: {METHOD_LABEL[result.linked.method]}")


def show_profile(profile: Profile) -> None:
    """Print a profile for the operator to confirm against.

    Args:
        profile (Profile): The profile.
    """
    print(f"  {profile.number}  {profile.name}")
    print(f"  status {profile.status}; postcode {profile.postcode or '-'}")
    print(
        f"  incorporated {profile.incorporated_on or 'unknown'}; "
        f"dissolved {profile.dissolved_on or '-'}"
    )
    for name in profile.previous_names:
        print(f"  previously {name}")


def show_verify(result: VerifyResult) -> None:
    """Print a verification's outcome.

    Args:
        result (VerifyResult): The outcome.
    """
    state = result.identity
    linked = f"; linked {result.linked.number}" if result.linked else "; not linked"
    print(
        f"verify {result.outcome.value}{linked}; identity {state.state.value}"
        f"{' ' + state.reason.value if state.reason else ''}"
    )


def confirmer(supplier: UUID) -> Confirm:
    """Return the confirmation step: show the profile, then ask the operator.

    Only ``y`` links; anything else, or no input at all, refuses.

    Args:
        supplier (UUID): The supplier being linked.

    Returns:
        Confirm: The step.
    """

    async def confirm(profile: Profile) -> bool:
        show_profile(profile)
        prompt = f"Link supplier {supplier} to company {profile.number}? [y/N] "
        try:
            answer = await asyncio.to_thread(input, prompt)
        except EOFError:
            return False
        return answer.strip().lower() == "y"

    return confirm


async def run(args: argparse.Namespace, resolver: CompanyResolver) -> int:
    """Run one command against the resolver.

    Args:
        args (argparse.Namespace): The parsed command.
        resolver (CompanyResolver): The use cases.

    Returns:
        int: The exit status.
    """
    try:
        if args.command == "pending":
            for item in await resolver.pending(args.tenant):
                print(f"{item.supplier_id}  {item.reason.value}")
            c = await resolver.counts(args.tenant)
            linked = ", ".join(f"{k} {v}" for k, v in sorted(c.linked.items())) or "none"
            screened = ", ".join(f"{k} {v}" for k, v in sorted(c.not_screened.items())) or "none"
            print(
                f"suppliers {c.suppliers}; not applicable {c.not_applicable}; "
                f"linked: {linked}; not screened: {screened}"
            )
            return 0
        if args.action == "search":
            if args.supplier is not None:
                result = await resolver.search(args.tenant, args.supplier)
                show_search(result)
                return THROTTLED if result.throttled else 0
            queue = [
                supplier.id
                for supplier, state in await resolver.states(args.tenant)
                if applies(supplier.aliases) and state.link is None
            ]
            for done, supplier_id in enumerate(queue, start=1):
                result = await resolver.search(args.tenant, supplier_id)
                show_search(result)
                if result.throttled:
                    print(
                        f"stopped: Companies House answered 429; {len(queue) - done} "
                        "suppliers not searched, nothing retried"
                    )
                    return THROTTLED
            return 0
        if args.action == "verify":
            confirm = confirmer(args.supplier)
            verified = await resolver.verify(args.tenant, args.supplier, args.number, confirm)
            show_verify(verified)
            return THROTTLED if verified.outcome is Outcome.CH_RATE_LIMITED else 0
        unlinked = await resolver.unlink(args.tenant, args.supplier)
        print("unlinked" if unlinked else "not linked: nothing to reverse")
        return 0
    except SupplierNotFoundError:
        logger.error("screening.refused reason=supplier_not_found")
        return 1
    except NotApplicableError:
        logger.error("screening.refused reason=not_applicable no company legal form")
        return 1
    except ConcurrentLinkError:
        logger.error("screening.refused reason=concurrent_link")
        return 1


async def _main(args: argparse.Namespace) -> int:
    settings = DatabaseJobSettings()
    database = settings.window_state == "database"
    async with identity_engine(
        settings.database_url.get_secret_value(),
        settings.auth(),
        admission=Admission.NORMAL if database else None,
    ) as engine:
        provider = DatabaseWindow(engine) if database else window_provider(settings.window_state)
        await Gate(provider, RunMode.NORMAL).check(Job.INGEST)
        await require_identity(engine, "spa_worker")
        capture = getattr(args, "capture", None)
        resolver = CompanyResolver(
            PostgresCompanyStore(engine), registry(ScreeningSettings(), capture)
        )
        return await run(args, resolver)


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run one screening command.

    Args:
        argv (list[str] | None): Arguments; defaults to the process arguments.

    Returns:
        int: The exit status.
    """
    args = parse_args(sys.argv[1:] if argv is None else argv)
    log_to_stderr()
    try:
        return asyncio.run(_main(args))
    except Exception as exc:
        # Only the class name: messages can carry connection details.
        logger.error("screening.failed command=%s error=%s", args.command, type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
