"""The on-demand screening CLI: arguments, operator confirmation and the re-run list."""

from uuid import uuid4

import pytest

from spa.app.screening import CompanyResolver, Reason
from spa.screening import parse_args, run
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
    args = parse_args(["company", "verify", "--tenant", T, "--supplier", T, "--number", "sc12"])
    assert args.number == "SC12" and args.yes is False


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
