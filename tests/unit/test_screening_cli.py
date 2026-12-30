"""The on-demand screening CLI: arguments, operator confirmation and the re-run list."""

from collections.abc import Callable
from pathlib import Path
from uuid import uuid4

import pytest

from spa.adapters.companies_house import RequestBudget
from spa.adapters.uksl import parse_file
from spa.app.sanctions import ListLoader
from spa.app.screening import CompanyResolver, Reason
from spa.screening import THROTTLED, parse_args, registry, run
from spa.settings import ScreeningSettings
from tests.unit.test_company_resolution import TENANT_A, MemoryStore, Registry
from tests.unit.test_direct_screening import World

T = str(TENANT_A)


def setup() -> tuple[MemoryStore, Registry, CompanyResolver]:
    store, registry = MemoryStore(), Registry()
    return store, registry, CompanyResolver(store, registry)


def test_arguments_are_strict() -> None:
    with pytest.raises(SystemExit):
        parse_args(["company", "search", "--tenant", T])  # supplier or --all
    with pytest.raises(SystemExit):
        parse_args(["company", "search", "--tenant", T.upper(), "--all"])
    with pytest.raises(SystemExit):
        parse_args(["company", "verify", "--tenant", T, "--supplier", T, "--number", "12-34"])
    args = parse_args(["company", "verify", "--tenant", T, "--supplier", T, "--number", "1234567"])
    assert args.number == "01234567"
    with pytest.raises(SystemExit):
        parse_args(["company", "verify", "--tenant", T, "--supplier", T, "--number", "sc12"])
    # No way to skip the operator's confirmation on the real command.
    with pytest.raises(SystemExit):
        parse_args(
            ["company", "verify", "--tenant", T, "--supplier", T, "--number", "01234567", "--yes"]
        )


async def test_search_all_skips_non_company_and_linked_suppliers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    store, registry, resolver = setup()
    company = store.add(TENANT_A, "Acme Widgets Ltd")
    store.add(TENANT_A, "J Smith")
    linked = store.add(TENANT_A, "Beta Paving Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    registry.company("07654321", "BETA PAVING LIMITED")

    async def yes(_: object) -> bool:
        return True

    await resolver.verify(TENANT_A, linked, "07654321", yes)
    registry.calls.clear()
    assert await run(parse_args(["company", "search", "--tenant", T, "--all"]), resolver) == 0
    assert registry.calls == ["search:Acme Widgets Ltd", "profile:01234567"]
    out = capsys.readouterr().out
    assert f"supplier {company}: search FOUND; identity COMPLETE" in out
    assert "auto-linked (exact current name)" in out


async def test_verify_asks_and_links_only_on_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, registry, resolver = setup()
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    registry.company("01234567", "ACME WIDGETS LIMITED")
    verify = ["company", "verify", "--tenant", T, "--supplier", str(supplier)]
    monkeypatch.setattr("builtins.input", lambda prompt: "n")
    assert await run(parse_args([*verify, "--number", "01234567"]), resolver) == 0
    assert "not linked; identity NOT_SCREENED COMPANY_UNVERIFIED" in capsys.readouterr().out
    monkeypatch.setattr("builtins.input", lambda prompt: "y")
    assert await run(parse_args([*verify, "--number", "01234567"]), resolver) == 0
    out = capsys.readouterr().out
    assert "ACME WIDGETS LIMITED" in out and "linked 01234567; identity COMPLETE" in out


async def test_pending_lists_reasons_then_counts(capsys: pytest.CaptureFixture[str]) -> None:
    store, registry, resolver = setup()
    supplier = store.add(TENANT_A, "Acme Widgets Ltd")
    store.add(TENANT_A, "J Smith")
    registry.failure = Reason.CH_RATE_LIMITED
    await resolver.search(TENANT_A, supplier)
    assert await run(parse_args(["pending", "--tenant", T]), resolver) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines == [
        f"{supplier}  CH_RATE_LIMITED",
        "suppliers 2; not applicable 1; linked: none; not screened: CH_RATE_LIMITED 1",
    ]


async def test_an_unknown_supplier_exits_1() -> None:
    _, _, resolver = setup()
    args = parse_args(["company", "unlink", "--tenant", T, "--supplier", str(uuid4())])
    assert await run(args, resolver) == 1


async def test_verify_shows_the_profile_first_and_links_only_on_an_explicit_yes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store, registry_, resolver = setup()
    supplier = store.add(TENANT_A, "North Services Ltd")
    registry_.company("01234567", "UNRELATED HOLDINGS LIMITED")
    verify = ["company", "verify", "--tenant", T, "--supplier", str(supplier)]
    shown: list[str] = []

    def answer(reply: str | None) -> Callable[[str], str]:
        def prompt(text: str) -> str:
            shown.append(capsys.readouterr().out)  # what was printed before the question
            if reply is None:
                raise EOFError
            return reply

        return prompt

    for reply in (None, "", "yes please", "N"):
        monkeypatch.setattr("builtins.input", answer(reply))
        assert await run(parse_args([*verify, "--number", "01234567"]), resolver) == 0
        assert await store.link(TENANT_A, supplier) is None, reply
    # The operator sees the name the council paid next to the company's profile.
    assert all("paid as: North Services Ltd" in out for out in shown)
    assert all("UNRELATED HOLDINGS LIMITED" in out for out in shown)
    monkeypatch.setattr("builtins.input", answer("y"))
    assert await run(parse_args([*verify, "--number", "01234567"]), resolver) == 0
    linked = await store.link(TENANT_A, supplier)
    assert linked is not None and linked.method is not None


async def test_a_non_company_supplier_is_refused_before_any_request() -> None:
    store, registry_, resolver = setup()
    supplier = store.add(TENANT_A, "North Community Trust")
    registry_.company("01234567", "NORTH COMMUNITY TRUST")
    base = ["--tenant", T, "--supplier", str(supplier)]
    assert await run(parse_args(["company", "search", *base]), resolver) == 1
    verify = ["company", "verify", *base, "--number", "01234567"]
    assert await run(parse_args(verify), resolver) == 1
    assert registry_.calls == [] and store.checks == []


@pytest.mark.parametrize("where", ["search", "profile"])
async def test_search_all_stops_at_the_first_429_and_says_so(
    capsys: pytest.CaptureFixture[str], where: str
) -> None:
    store, registry_, resolver = setup()
    store.add(TENANT_A, "Acme Widgets Ltd")
    store.add(TENANT_A, "Beta Paving Ltd")
    store.add(TENANT_A, "Gamma Signs Ltd")
    registry_.company("01234567", "ACME WIDGETS LIMITED")
    registry_.company("07654321", "BETA PAVING LIMITED")
    registry_.company("05555555", "GAMMA SIGNS LIMITED")
    if where == "search":
        registry_.failure = Reason.CH_RATE_LIMITED
    else:
        registry_.profile_failure = Reason.CH_RATE_LIMITED
    args = parse_args(["company", "search", "--tenant", T, "--all"])
    assert await run(args, resolver) == THROTTLED
    assert len([c for c in registry_.calls if c.startswith("search:")]) == 1
    assert len(registry_.calls) == (1 if where == "search" else 2)
    out = capsys.readouterr().out
    assert "stopped: Companies House answered 429; 2 suppliers not searched" in out
    # The throttled supplier keeps its reason; the two never searched stay unverified.
    reasons = sorted(p.reason.value for p in await resolver.pending(TENANT_A))
    assert reasons == ["CH_RATE_LIMITED", "COMPANY_UNVERIFIED", "COMPANY_UNVERIFIED"]


def test_the_configured_limits_reach_the_client(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in {
        "WINDOW_REQUESTS": "20", "WINDOW_SECONDS": "60", "SUPPLIER_REQUESTS": "7", "PAGES": "2",
    }.items():  # fmt: skip
        monkeypatch.setenv(f"SPA_SCREENING_{name}", value)
    client = registry(ScreeningSettings(), None)
    limits = client._limits  # the wiring under test
    assert (limits.window_requests, limits.window_seconds, limits.supplier_requests) == (20, 60, 7)
    assert (limits.pages, limits.page_size) == (2, 100)
    assert isinstance(client._budget, RequestBudget)
    monkeypatch.setenv("SPA_SCREENING_PAGES", "6")
    with pytest.raises(ValueError, match="pages"):
        ScreeningSettings()


# The UK Sanctions List and direct screening -------------------------------------------


def test_bulk_transaction_limits_are_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert (ScreeningSettings().bulk_seconds, ScreeningSettings().statement_seconds) == (120, 60)
    monkeypatch.setenv("SPA_SCREENING_BULK_SECONDS", "300")
    monkeypatch.setenv("SPA_SCREENING_STATEMENT_SECONDS", "90")
    assert (ScreeningSettings().bulk_seconds, ScreeningSettings().statement_seconds) == (300, 90)
    monkeypatch.setenv("SPA_SCREENING_BULK_SECONDS", "0")
    with pytest.raises(ValueError, match="bulk_seconds"):
        ScreeningSettings()


def sanctions(tmp_path: Path) -> tuple[World, Path, Path]:
    from tests.unit.uksl_xml import SCHEMA, sample

    world = World()
    listed = tmp_path / "UK-Sanctions-List.xml"
    listed.write_bytes(sample().xml())
    return world, listed, SCHEMA


async def run_with(world: World, argv: list[str]) -> int:
    loader = ListLoader(world.lists, parse_file)
    return await run(parse_args(argv), world.resolver, world.screener, loader)


def test_a_list_load_needs_a_schema_or_says_none_is_published() -> None:
    with pytest.raises(SystemExit):
        parse_args(["list", "load", "--file", "x.xml"])
    with pytest.raises(SystemExit):
        parse_args(["list", "load", "--file", "x.xml", "--schema", "s.xsd",
                    "--no-published-schema"])  # fmt: skip
    assert parse_args(["list", "load", "--file", "x.xml", "--no-published-schema"]).schema is None
    with pytest.raises(SystemExit):
        parse_args(["screen", "--tenant", T])  # supplier or --all


async def test_list_load_activates_then_refuses_an_older_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.unit.uksl_xml import sample

    world, listed, schema = sanctions(tmp_path)
    load = ["list", "load", "--file", str(listed), "--schema", str(schema)]
    assert await run_with(world, load) == 0
    assert (
        "list ACTIVATED: dated 2026-12-28; attempt 1; active: 3 entries" in capsys.readouterr().out
    )
    older = tmp_path / "older.xml"
    older.write_bytes(sample("27/12/2026").xml())
    assert (
        await run_with(world, ["list", "load", "--file", str(older), "--schema", str(schema)]) == 1
    )
    assert "refused: not later than the last version" in capsys.readouterr().out


async def test_a_failed_list_exits_1_and_says_no_list_is_active(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world, listed, _ = sanctions(tmp_path)
    listed.write_bytes(b"<Designations>")
    assert await run_with(world, ["list", "load", "--file", str(listed),
                                  "--no-published-schema"]) == 1  # fmt: skip
    assert "failed (NOT_XML): no list is active" in capsys.readouterr().out


async def test_an_unreadable_schema_is_refused_before_any_attempt(tmp_path: Path) -> None:
    world, listed, _ = sanctions(tmp_path)
    bad = tmp_path / "bad.xsd"
    bad.write_bytes(b"not a schema")
    assert await run_with(world, ["list", "load", "--file", str(listed), "--schema", str(bad)]) == 1
    assert world.lists.attempts == []


async def test_screen_one_supplier_shows_its_hits_and_payments_after_designation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world, listed, schema = sanctions(tmp_path)
    supplier = world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    await run_with(world, ["list", "load", "--file", str(listed), "--schema", str(schema)])
    capsys.readouterr()
    assert await run_with(world, ["screen", "--tenant", T, "--supplier", str(supplier)]) == 0
    out = capsys.readouterr().out
    assert "list 2026-12-28 (load 1); suppliers 1: STRONG 0, POSSIBLE 1" in out
    assert "cases opened 1; hits added 1" in out
    assert f"supplier {supplier}: POSSIBLE" in out
    assert "check NOT_SCREENED COMPANY_UNVERIFIED" in out  # identity, and related waits on it
    assert "POSSIBLE SYN0001 100.00" in out and "0 paid on or after 2022-03-01" in out


async def test_screen_all_prints_counts_only_and_pending_adds_direct_reasons(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    world, _, _ = sanctions(tmp_path)
    supplier = world.companies.add(TENANT_A, "J Smith")
    assert await run_with(world, ["screen", "--tenant", T, "--all"]) == 0
    out = capsys.readouterr().out
    assert "no list: NO_ACTIVE_LIST; suppliers 1: STRONG 0, POSSIBLE 0, NOT_SCREENED 1" in out
    assert f"supplier {supplier}" not in out
    assert await run_with(world, ["pending", "--tenant", T]) == 0
    assert f"{supplier}  NO_ACTIVE_LIST" in capsys.readouterr().out


async def test_a_missing_list_or_schema_file_is_refused_before_any_attempt(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    world, listed, schema = sanctions(tmp_path)
    for argv in (
        ["list", "load", "--file", str(tmp_path / "none.xml"), "--schema", str(schema)],
        ["list", "load", "--file", str(listed), "--schema", str(tmp_path / "none.xsd")],
    ):
        assert await run_with(world, argv) == 1
    assert world.lists.attempts == []
    assert caplog.text.count("screening.refused reason=file_unreadable") == 2


async def test_a_run_superseded_by_a_load_exits_1_and_writes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    from spa.app.sanctions import Screener
    from tests.unit.test_direct_screening import NOW
    from tests.unit.test_rescreen import Paused
    from tests.unit.uksl_xml import sample

    world, listed, schema = sanctions(tmp_path)
    world.companies.add(TENANT_A, "Synthetic Sanctioned Trading Ltd")
    await run_with(world, ["list", "load", "--file", str(listed), "--schema", str(schema)])

    async def newer() -> None:
        await ListLoader(world.lists, parse_file).load(sample("30/12/2026").xml(), None)

    stale = Screener(world.lists, Paused(world.screening, newer), world.companies,
                     world.resolver, lambda: NOW)  # fmt: skip
    assert await run(parse_args(["screen", "--tenant", T, "--all"]), world.resolver, stale) == 1
    assert "screening.refused reason=superseded_list" in caplog.text
    assert TENANT_A not in world.screening.runs


async def test_screen_shows_related_hits_and_exits_3_when_throttled(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from spa.app.sanctions import RelatedParties
    from tests.unit.test_company_resolution import yes
    from tests.unit.test_related_screening import DIRECTOR, LISTED, Related

    related = Related(
        {"01234567": RelatedParties((DIRECTOR,), False), "07654321": Reason.CH_RATE_LIMITED}
    )
    world = World(related=related)
    listed = tmp_path / "list.xml"
    listed.write_bytes(LISTED.xml())
    first = world.companies.add(TENANT_A, "Leeds Synthetic Supplies Ltd")
    second = world.companies.add(TENANT_A, "Northern Synthetic Works Ltd")
    for supplier, number, name in (
        (first, "01234567", "LEEDS SYNTHETIC SUPPLIES LIMITED"),
        (second, "07654321", "NORTHERN SYNTHETIC WORKS LIMITED"),
    ):
        world.registry.company(number, name)
        await world.resolver.verify(TENANT_A, supplier, number, yes)
    await run_with(world, ["list", "load", "--file", str(listed), "--no-published-schema"])
    capsys.readouterr()
    assert await run_with(world, ["screen", "--tenant", T, "--supplier", str(first)]) == 0
    assert "STRONG SYN9001 100.00 officer (director)" in capsys.readouterr().out
    assert await run_with(world, ["screen", "--tenant", T, "--all"]) == THROTTLED
    assert "throttled the run (429): 1 related checks not screened" in capsys.readouterr().out
