"""The model input manifest and what a draft may cite (design §10.3, ADR 0018).

Every citation is judged by the test-only checker's two checks: the source check (the
evidence is registered in this run and still sealed) and the model-visibility check (the
same ref, path, type, unit and value were shown in the request that produced the draft).
"""

from dataclasses import replace
from datetime import date
from uuid import uuid4

from spa.agent.pack import ModelInputManifest, Pack, Refs, manifest, pack
from spa.agent.ports import AgentRefusal
from spa.app.ai import ScreenedContext, screen_untrusted
from spa.domain.evidence import Evidence
from spa.testing.ai_fake import FakePii, FakeShield
from tests.unit.agent.checker import Cite, CiteRelation, passes
from tests.unit.agent.example import NAME, P_A, P_B, P_C, RUN, TENANT, case, flag, member, world


def _packed(c: Evidence, members: list[Evidence], flags: list[Evidence], refs: Refs) -> Pack:
    built = pack(c, members, flags, refs)
    assert isinstance(built, Pack), built
    return built


async def _shown(built: Pack, request_no: int = 1) -> ModelInputManifest:
    screened = await screen_untrusted(FakeShield(), FakePii(), TENANT, "", built.texts)
    assert isinstance(screened, ScreenedContext), screened
    return manifest(RUN, request_no, built, screened)


async def _example() -> tuple[ModelInputManifest, dict[str, Evidence], Pack]:
    w = world()
    built = _packed(w.case, [w.a, w.b], [w.flag], Refs())
    return await _shown(built), w.registered, built


def _ok(citation: Cite | CiteRelation, shown: ModelInputManifest, reg: dict[str, Evidence]) -> bool:
    return passes(citation, run_id=RUN, request_no=1, manifest=shown, registered=reg)


async def test_worked_example_permitted_citations_pass() -> None:
    shown, registered, built = await _example()
    w = world()
    assert built.facts.as_json() == {
        "case": {"ref": "c1", "family": "SAME_SUPPLIER", "revision": 2, "severity": "HIGH",
                 "amount": {"gbp_minor": 125000}, "n": 2,
                 "exposure": {"gbp_minor": 125000}, "reasons": []},
        "members": [
            {"ref": "p1", "role": "ORIGINAL", "gross": {"gbp_minor": 125000},
             "date": "2026-11-03", "source": "leeds-spending", "period": "2026-11",
             "record": 118, "reversal": "NONE", "supplier_text": "t1"},
            {"ref": "p2", "role": "COPY", "gross": {"gbp_minor": 125000},
             "date": "2026-11-10", "source": "leeds-spending", "period": "2026-11",
             "record": 342, "reversal": "NONE", "supplier_text": "t1"},
        ],
        "flags": [{"ref": "f1", "rule": "SAME_SUPPLIER_REFERENCE", "disposition": "CANDIDATE",
                   "earlier": "p1", "later": "p2", "severity": "HIGH"}],
    }  # fmt: skip
    assert built.texts == (NAME,)  # one distinct name, one slot
    assert shown.entry("t1", "text") is not None
    assert shown.entry("t1", "text").displayed == "[PERSON] Joinery"  # type: ignore[union-attr]
    assert shown.entry("t1", "text").evidence_id == w.a.evidence_id  # type: ignore[union-attr]
    permitted: list[Cite | CiteRelation] = [
        Cite("p2", "gross", 125000, w.b.evidence_id, "money", "GBP"),
        Cite("p2", "date", "2026-11-10", w.b.evidence_id, "date"),
        CiteRelation("f1", "later", "p2"),
        CiteRelation("f1", "earlier", "p1"),
        Cite("t1", "text", "[PERSON] Joinery", w.a.evidence_id, "text"),
        # Each member's own slot: the same supplier is citable for P-b, not only P-a.
        Cite("p1", "supplier_text", "t1", w.a.evidence_id, "ref"),
        Cite("p2", "supplier_text", "t1", w.b.evidence_id, "ref"),
    ]
    assert all(_ok(c, shown, registered) for c in permitted)


async def test_unseen_field_fails() -> None:
    shown, registered, _ = await _example()
    b = world().b
    assert b.fields["reversal_source"] == "ROW"  # registered on P-b's evidence ...
    assert not _ok(Cite("p2", "reversal_source", "ROW", b.evidence_id, "code"), shown, registered)


async def test_unseen_registered_row_fails() -> None:
    # Three members, all registered; the request shows only two of them.
    c = case(n=3)
    a = member(P_A, "ORIGINAL", date(2026, 11, 3), 118)
    b = member(P_B, "COPY", date(2026, 11, 10), 342)
    third = member(P_C, "COPY", date(2026, 11, 17), 777)
    refs = Refs()
    refs.issue("p", a.evidence_id)
    refs.issue("p", b.evidence_id)
    hidden = refs.issue("p", third.evidence_id)  # issued earlier in the run: p3
    registered = {e.evidence_id: e for e in (c, a, b, third)}
    shown = await _shown(_packed(c, [a, b], [], refs))
    assert shown.entry("p1", "gross") is not None  # the control
    cite = Cite(hidden, "gross", 125000, third.evidence_id, "money", "GBP")
    assert not _ok(cite, shown, registered)


async def test_raw_original_after_redaction_fails() -> None:
    shown, registered, _ = await _example()
    a = world().a
    assert not _ok(Cite("t1", "text", NAME, a.evidence_id, "text"), shown, registered)


async def test_equal_amount_on_another_registered_payment_fails() -> None:
    # A claim about the later payment (P-b) cites the equal amount shown for P-a.
    shown, registered, _ = await _example()
    w = world()
    assert w.a.fields["gross"] == w.b.fields["gross"]
    swapped = Cite("p1", "gross", 125000, w.b.evidence_id, "money", "GBP")
    assert not _ok(swapped, shown, registered)
    assert _ok(replace(swapped, ref="p2"), shown, registered)  # the control


async def test_foreign_run_or_request_fails() -> None:
    shown, registered, _ = await _example()
    b = world().b
    cite = Cite("p2", "gross", 125000, b.evidence_id, "money", "GBP")
    assert not passes(cite, run_id=uuid4(), request_no=1, manifest=shown, registered=registered)
    assert not passes(cite, run_id=RUN, request_no=2, manifest=shown, registered=registered)
    foreign = replace(shown, run_id=uuid4())
    assert not passes(cite, run_id=RUN, request_no=1, manifest=foreign, registered=registered)


async def test_omitted_binding_fails() -> None:
    shown, registered, _ = await _example()
    b = world().b
    cite = Cite("p2", "gross", 125000, b.evidence_id, "money", "GBP")
    without = replace(shown, entries=tuple(e for e in shown.entries if e.ref != "p2"))
    assert not _ok(cite, without, registered)
    # An evidence id that no longer verifies, and one never registered.
    tampered = {**registered, b.evidence_id: replace(b, fields={**b.fields, "gross": 1})}
    assert not _ok(cite, shown, tampered)
    unregistered = {k: v for k, v in registered.items() if k != b.evidence_id}
    assert not _ok(cite, shown, unregistered)
    assert not _ok(CiteRelation("f1", "later", "p1"), shown, registered)  # no such relation


async def test_earlier_turn_only_field_fails() -> None:
    w = world()
    refs = Refs()
    first = await _shown(_packed(w.case, [w.a, w.b], [w.flag], refs), request_no=1)
    second = await _shown(_packed(w.case, [w.a], [], refs), request_no=2)  # P-b not shown again
    cite = Cite("p2", "date", "2026-11-10", w.b.evidence_id, "date")
    assert passes(cite, run_id=RUN, request_no=1, manifest=first, registered=w.registered)
    assert not passes(cite, run_id=RUN, request_no=2, manifest=second, registered=w.registered)
    assert second.entry("p1", "gross") is not None  # refs stay stable across requests


async def test_absent_names_give_null_slots_and_four_distinct_names_refuse() -> None:
    c = case(n=4)
    unnamed = member(P_A, "ORIGINAL", date(2026, 11, 3), 118, name=None)
    named = member(P_B, "COPY", date(2026, 11, 10), 342)
    built = _packed(c, [unnamed, named], [flag()], Refs())
    members = built.facts.as_json()["members"]
    assert [m["supplier_text"] for m in members] == [None, "t1"]
    assert built.texts == (NAME,)
    three = [member(uuid4(), "COPY", date(2026, 11, 3), 100 + i, name=f"Supplier {i}")
             for i in range(3)]  # fmt: skip
    assert isinstance(pack(c, three, [], Refs()), Pack)
    four = [*three, member(uuid4(), "COPY", date(2026, 11, 4), 200, name="Supplier 4")]
    assert pack(c, four, [], Refs()) is AgentRefusal.UNTRUSTED_LIMIT
    # The same name again isn't a new slot.
    again = [*three, member(uuid4(), "COPY", date(2026, 11, 4), 201, name="Supplier 0")]
    assert isinstance(pack(c, again, [], Refs()), Pack)


async def test_blank_names_are_absent_and_never_screened() -> None:
    c = case(n=3)
    blank = member(P_A, "ORIGINAL", date(2026, 11, 3), 118, name="")
    spaces = member(P_C, "COPY", date(2026, 11, 4), 119, name=" \t\u00a0")
    named = member(P_B, "COPY", date(2026, 11, 10), 342)
    built = _packed(c, [blank, spaces, named], [flag()], Refs())
    members = built.facts.as_json()["members"]
    assert [m["supplier_text"] for m in members] == [None, None, "t1"]
    assert built.texts == (NAME,)  # one screening item, the real name
