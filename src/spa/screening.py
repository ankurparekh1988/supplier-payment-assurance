"""Composition root for on-demand screening, as the worker (``spa_worker``).

Run one of::

    python -m spa.screening company search --tenant <uuid> (--supplier <uuid> | --all)
                                           [--capture DIR]
    python -m spa.screening company verify --tenant <uuid> --supplier <uuid> --number N
                                           [--capture DIR]
    python -m spa.screening company unlink --tenant <uuid> --supplier <uuid>
    python -m spa.screening pending --tenant <uuid>
    python -m spa.screening list load --file PATH (--schema XSD | --no-published-schema)
    python -m spa.screening screen --tenant <uuid> (--supplier <uuid> | --all)
                                   [--capture DIR]

``search`` records candidates and links only a unique exact current active name, even
from a search that stopped at its page limit (recorded as incomplete). ``--all``
searches every supplier whose spellings have a company legal form and no link yet.
``verify`` prints the profile and links only when the operator answers ``y`` at the
prompt; there is no way to skip it. A supplier without a company legal form is refused
by both, before any request. ``pending`` lists every supplier with an applicable check
not screened (identity, or its latest direct or related screening), with the reason,
then the identity counts.

``list load`` validates one UK Sanctions List XML file, against the XSD published for
it unless ``--no-published-schema`` says none is, and records the attempt: a valid file
becomes the active list, a failed one leaves none, and a file not later than the last
version is refused. ``screen`` scores supplier spellings against the active list, and
for each verified company its active officers and PSCs (one read of each, through the
same request limits), and records the results and restricted cases. Only a supplier
whose every applicable check completed with no hit is ``NO_MATCH``.

No retries, schedule or follow-up. After a 429 nothing more is sent: ``--all`` stops,
says how many suppliers it didn't search, and exits 3; ``screen`` finishes the run with
the rest of the related checks not screened, says how many, and exits 3. ``--capture`` keeps each
Companies House exchange under DIR for an operator's local development session; scrub
before committing any of it. Output names suppliers and companies for the operator
only: never paste it into public material.

Exit status: 0 when the command ran, including outcomes that leave identity not
screened; 1 on a failure, an unknown or non-company supplier, a refused write (such as
a run whose list was replaced while it scored) or a list file that failed or was
refused; 2 on bad arguments; 3 when Companies House throttled the run (429) and it
stopped.
"""

import argparse
import asyncio
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from spa.adapters.companies_house import Capture, CompaniesHouse, Limits, RequestBudget
from spa.adapters.uksl import SchemaUnreadableError, parse_file
from spa.app.lifecycle import Gate, Job, RunMode, window_provider
from spa.app.sanctions import (
    ConcurrentWorkError,
    ListLoader,
    LoadOutcome,
    RunSummary,
    SchemaFile,
    Screener,
    SupersededRunError,
    summary_lines,
)
from spa.app.screening import (
    METHOD_LABEL,
    CompanyResolver,
    ConcurrentLinkError,
    Confirm,
    NotApplicableError,
    Outcome,
    Profile,
    Reason,
    SearchResult,
    Supplier,
    SupplierNotFoundError,
    VerifyResult,
)
from spa.db.engine import identity_engine, require_identity
from spa.db.sanctions import BulkLimits, PostgresSanctionStore, PostgresScreeningStore
from spa.db.screening import PostgresCompanyStore
from spa.db.window_state import Admission, DatabaseWindow
from spa.domain.sanctions import Action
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
    lists = commands.add_parser("list", help="the UK Sanctions List").add_subparsers(
        dest="action", required=True
    )
    load = lists.add_parser("load")
    load.add_argument("--file", type=Path, required=True)
    validation = load.add_mutually_exclusive_group(required=True)
    validation.add_argument("--schema", type=Path, help="the XSD published for this file")
    validation.add_argument(
        "--no-published-schema", action="store_true",
        help="only when GOV.UK publishes no XSD for this file: required fields only",
    )  # fmt: skip
    screen = commands.add_parser("screen", help="screen suppliers against the active list")
    screen.add_argument("--tenant", type=_uuid, required=True)
    scope = screen.add_mutually_exclusive_group(required=True)
    scope.add_argument("--supplier", type=_uuid)
    scope.add_argument("--all", action="store_true")
    screen.add_argument("--capture", type=Path)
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


def _spellings(supplier: Supplier) -> str:
    return " | ".join(supplier.aliases)


def show_search(result: SearchResult, supplier: Supplier | None = None) -> None:
    """Print one search's outcome for the operator.

    Args:
        result (SearchResult): The outcome.
        supplier (Supplier | None): The supplier, to show how it was published.
    """
    state = result.identity
    print(
        f"supplier {result.supplier_id}: search {result.outcome.value}"
        f"{' (incomplete)' if result.incomplete else ''}; identity {state.state.value}"
        f"{' ' + state.reason.value if state.reason else ''}"
    )
    if supplier is not None:
        print(f"  paid as: {_spellings(supplier)}")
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


def confirmer(supplier: Supplier) -> Confirm:
    """Return the confirmation step: show the supplier and profile, then ask.

    The operator compares the names the council paid with the company's profile. Only
    ``y`` links; anything else, or no input at all, refuses.

    Args:
        supplier (Supplier): The supplier being linked, with its published spellings.

    Returns:
        Confirm: The step.
    """

    async def confirm(profile: Profile) -> bool:
        print(f"supplier {supplier.id}, paid as: {_spellings(supplier)}")
        print("Companies House profile:")
        show_profile(profile)
        prompt = (
            f"Is {profile.name} ({profile.number}) the company paid as "
            f"{_spellings(supplier)}? Link it [y/N] "
        )
        try:
            answer = await asyncio.to_thread(input, prompt)
        except EOFError:
            return False
        return answer.strip().lower() == "y"

    return confirm


def show_load(outcome: LoadOutcome) -> None:
    """Print what a list load did.

    Args:
        outcome (LoadOutcome): The outcome.
    """
    generated = outcome.generated.isoformat() if outcome.generated else "unreadable"
    detail = {
        Action.ACTIVATED: f"active: {outcome.entries} entries",
        Action.REACTIVATED: f"active again: {outcome.entries} entries, no new entries",
        Action.NOOP: "already the active list: nothing written",
        Action.FAILED: f"failed ({outcome.reason.value if outcome.reason else '-'}): "
        "no list is active until a valid file loads",
        Action.REFUSED_STALE: "refused: not later than the last version; nothing written",
    }[outcome.action]
    attempt = f"attempt {outcome.sequence}" if outcome.sequence else "no attempt recorded"
    print(f"list {outcome.action.value}: dated {generated}; {attempt}; {detail}")


async def show_run(summary: RunSummary, screener: Screener, tenant: UUID, one: bool) -> None:
    """Print a run's counts, and for one supplier its hits.

    Args:
        summary (RunSummary): The run.
        screener (Screener): For payments after each hit's designation.
        tenant (UUID): The tenant.
        one (bool): A single-supplier run: list its hits.
    """
    for line in summary_lines(summary):
        print(line)
    if not one:
        return
    for result in summary.results:
        print(f"supplier {result.supplier_id}: {result.result.value}")
        for state, reason in (result.direct, result.identity, result.related):
            print(f"  check {state.value}{' ' + reason.value if reason else ''}")
        for hit in result.hits:
            paid = await screener.paid_while_matched(tenant, result.supplier_id, hit)
            since = (
                f"{paid.payments} paid on or after {hit.entry.designated_on}" if paid
                else "undated: payments after designation unknown"
            )  # fmt: skip
            corroboration = ", ".join(c.value for c in hit.corroboration) or "none"
            via = (
                f" {hit.subject_kind.lower()} ({hit.relationship.role})" if hit.relationship else ""
            )
            print(
                f"  {hit.result.value} {hit.entry.unique_id} {hit.score:6.2f}{via} "
                f"'{hit.subject_form}' ~ '{hit.matched_form}'; agrees: {corroboration}; {since}"
            )


async def run(
    args: argparse.Namespace,
    resolver: CompanyResolver,
    screener: Screener | None = None,
    loader: ListLoader | None = None,
) -> int:
    """Run one command against the use cases.

    Args:
        args (argparse.Namespace): The parsed command.
        resolver (CompanyResolver): Supplier identity.
        screener (Screener | None): Direct screening; also the full pending list.
        loader (ListLoader | None): List loads.

    Returns:
        int: The exit status.
    """
    try:
        if args.command == "list":
            if loader is None:
                raise RuntimeError("list load needs a loader")
            schema = None
            if args.schema is not None:
                schema = SchemaFile(str(args.schema), args.schema.read_bytes())
            outcome = await loader.load(args.file.read_bytes(), schema)
            show_load(outcome)
            return 1 if outcome.action in (Action.FAILED, Action.REFUSED_STALE) else 0
        if args.command == "screen":
            if screener is None:
                raise RuntimeError("screen needs a screener")
            summary = await screener.screen(args.tenant, args.supplier)
            await show_run(summary, screener, args.tenant, args.supplier is not None)
            throttled = sum(r.related[1] is Reason.CH_RATE_LIMITED for r in summary.results)
            if throttled:
                print(f"Companies House throttled the run (429): {throttled} related checks "
                      "not screened; run again later")  # fmt: skip
                return THROTTLED
            return 0
        if args.command == "pending":
            pending = screener.pending if screener else resolver.pending
            for item in await pending(args.tenant):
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
                one = await resolver.supplier(args.tenant, args.supplier)
                result = await resolver.search(args.tenant, args.supplier)
                show_search(result, one)
                return THROTTLED if result.throttled else 0
            queue = [
                supplier
                for supplier, state in await resolver.states(args.tenant)
                if applies(supplier.aliases) and state.link is None
            ]
            for done, supplier in enumerate(queue, start=1):
                result = await resolver.search(args.tenant, supplier.id)
                show_search(result, supplier)
                if result.throttled:
                    print(
                        f"stopped: Companies House answered 429; {len(queue) - done} "
                        "suppliers not searched, nothing retried"
                    )
                    return THROTTLED
            return 0
        if args.action == "verify":
            confirm = confirmer(await resolver.supplier(args.tenant, args.supplier))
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
    except ConcurrentWorkError:
        logger.error("screening.refused reason=concurrent_%s", args.command)
        return 1
    except SupersededRunError:
        logger.error("screening.refused reason=superseded_list a load came first; run again")
        return 1
    except SchemaUnreadableError:
        logger.error("screening.refused reason=schema_unreadable")
        return 1
    except OSError:
        logger.error("screening.refused reason=file_unreadable")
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
        limits = ScreeningSettings()
        bulk = BulkLimits(limits.bulk_seconds, limits.statement_seconds)
        companies = PostgresCompanyStore(engine)
        # One client, so identity and related reads share one request budget.
        house = registry(limits, capture)
        resolver = CompanyResolver(companies, house)
        lists = PostgresSanctionStore(engine, bulk)
        screener = Screener(
            lists, PostgresScreeningStore(engine, bulk), companies, resolver,
            lambda: datetime.now(UTC), house,
        )  # fmt: skip
        return await run(args, resolver, screener, ListLoader(lists, parse_file))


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
