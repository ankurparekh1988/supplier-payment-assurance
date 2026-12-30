"""The on-demand screening CLI: arguments, operator confirmation and the re-run list."""

from collections.abc import Callable
from uuid import uuid4

import pytest

from spa.adapters.companies_house import RequestBudget
from spa.app.screening import CompanyResolver, Reason
from spa.screening import THROTTLED, parse_args, registry, run
from spa.settings import ScreeningSettings
from tests.unit.test_company_resolution import TENANT_A, MemoryStore, Registry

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
