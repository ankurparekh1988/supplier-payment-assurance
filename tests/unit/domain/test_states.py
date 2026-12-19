"""Every (from, to) pair of every machine is checked: legal ones pass, the rest raise."""

from enum import StrEnum
from typing import Any

import pytest

from spa.domain.states import (
    CASE,
    INVESTIGATION,
    INVOICE,
    Actor,
    CaseState,
    IllegalTransitionError,
    InvestigationState,
    InvoiceState,
    StateMachine,
)

INV, CAS, INVG = InvoiceState, CaseState, InvestigationState

# The approved tables, written out independently of the implementation.
EXPECTED: dict[str, dict[StrEnum, set[StrEnum]]] = {
    "invoice": {
        INV.CHECKS_PENDING: {INV.HELD, INV.READY_FOR_REVIEW, INV.REJECTED},
        INV.HELD: {INV.READY_FOR_REVIEW, INV.ESCALATED, INV.REJECTED},
        INV.READY_FOR_REVIEW: {
            INV.RELEASED,
            INV.REJECTED,
            INV.ESCALATED,
            INV.HELD,
            INV.CHECKS_PENDING,
        },
        INV.ESCALATED: {INV.READY_FOR_REVIEW, INV.HELD, INV.REJECTED},
        INV.RELEASED: set(),
        INV.REJECTED: set(),
    },
    "case": {
        CAS.CANDIDATE: {CAS.REVIEW_REQUIRED, CAS.INCOMPLETE},
        CAS.INCOMPLETE: {CAS.REVIEW_REQUIRED, CAS.SUPERSEDED},
        CAS.REVIEW_REQUIRED: {
            CAS.INCOMPLETE,
            CAS.SUPERSEDED,
            CAS.CONFIRMED_BY_HUMAN,
            CAS.DISMISSED_BY_HUMAN,
        },
        # Duplicate cases only (SPA-10 owner amendment): absorbed or unsupported.
        CAS.SUPERSEDED: {CAS.REVIEW_REQUIRED, CAS.INCOMPLETE},
        CAS.CONFIRMED_BY_HUMAN: set(),
        CAS.DISMISSED_BY_HUMAN: set(),
    },
    "investigation": {
        INVG.NOT_REQUESTED: {INVG.QUEUED},
        INVG.QUEUED: {INVG.RUNNING, INVG.FAILED, INVG.DEFERRED_BUDGET, INVG.DEFERRED_DISABLED},
        INVG.RUNNING: {
            INVG.DRAFTED,
            INVG.INCOMPLETE,
            INVG.FAILED,
            INVG.DEFERRED_BUDGET,
            INVG.DEFERRED_DISABLED,
            INVG.QUEUED,
        },
        **{
            s: {INVG.QUEUED}
            for s in (
                INVG.DRAFTED,
                INVG.INCOMPLETE,
                INVG.FAILED,
                INVG.DEFERRED_BUDGET,
                INVG.DEFERRED_DISABLED,
            )
        },
    },
}
MACHINES: dict[str, tuple[StateMachine[Any], type[StrEnum]]] = {
    "invoice": (INVOICE, InvoiceState),
    "case": (CASE, CaseState),
    "investigation": (INVESTIGATION, InvestigationState),
}
HUMAN_ONLY = {INV.RELEASED, INV.REJECTED, CAS.CONFIRMED_BY_HUMAN, CAS.DISMISSED_BY_HUMAN}


def _all_pairs() -> list[tuple[str, StrEnum, StrEnum]]:
    return [(name, a, b) for name, (_, states) in MACHINES.items() for a in states for b in states]


def test_every_state_is_in_its_table() -> None:
    for name, (machine, states) in MACHINES.items():
        assert set(machine.transitions) == set(states), name


@pytest.mark.parametrize(("name", "current", "target"), _all_pairs())
def test_every_pair_matches_the_approved_table(
    name: str, current: StrEnum, target: StrEnum
) -> None:
    machine, _ = MACHINES[name]
    legal = target in EXPECTED[name][current]
    # Both actors on every pair: a human may make any legal move, the system any legal
    # move except a human-only one.
    for actor in Actor:
        allowed = legal and (actor is Actor.HUMAN or target not in HUMAN_ONLY)
        assert machine.allows(current, target, actor) is allowed
        if allowed:
            assert machine.transition(current, target, actor) is target
        else:
            with pytest.raises(IllegalTransitionError):
                machine.transition(current, target, actor)


@pytest.mark.parametrize(
    ("machine", "current", "target"),
    [
        (INVOICE, INV.READY_FOR_REVIEW, INV.RELEASED),
        (INVOICE, INV.HELD, INV.REJECTED),
        (INVOICE, INV.CHECKS_PENDING, INV.REJECTED),
        (CASE, CAS.REVIEW_REQUIRED, CAS.CONFIRMED_BY_HUMAN),
        (CASE, CAS.REVIEW_REQUIRED, CAS.DISMISSED_BY_HUMAN),
    ],
)
def test_system_can_never_release_reject_or_decide(
    machine: StateMachine[Any],
    current: StrEnum,
    target: StrEnum,
) -> None:
    with pytest.raises(IllegalTransitionError):
        machine.transition(current, target, Actor.SYSTEM)
    assert machine.transition(current, target, Actor.HUMAN) == target


def test_terminal_states() -> None:
    assert INVOICE.is_terminal(INV.RELEASED) and INVOICE.is_terminal(INV.REJECTED)
    assert CASE.is_terminal(CAS.CONFIRMED_BY_HUMAN) and CASE.is_terminal(CAS.DISMISSED_BY_HUMAN)
    assert not any(INVESTIGATION.is_terminal(s) for s in INVG)


def test_tables_are_immutable() -> None:
    with pytest.raises(TypeError):
        INVOICE.transitions[INV.RELEASED] = frozenset({INV.HELD})  # type: ignore[index]


# Same-valued members of different enums, in both directions.
_CROSS = [
    (INVESTIGATION, INVG.RUNNING, CAS.INCOMPLETE),
    (INVESTIGATION, CAS.INCOMPLETE, INVG.QUEUED),
    (CASE, INVG.INCOMPLETE, CAS.REVIEW_REQUIRED),
    (CASE, CAS.CANDIDATE, INVG.INCOMPLETE),
]


@pytest.mark.parametrize(("machine", "current", "target"), _CROSS)
def test_states_from_another_enum_are_rejected(
    machine: StateMachine[Any], current: StrEnum, target: StrEnum
) -> None:
    for actor in Actor:
        assert not machine.allows(current, target, actor)
        with pytest.raises(IllegalTransitionError):
            machine.transition(current, target, actor)


@pytest.mark.parametrize(
    ("current", "target"),
    [("CANDIDATE", CAS.INCOMPLETE), (CAS.CANDIDATE, "INCOMPLETE"), ("CANDIDATE", "INCOMPLETE")],
)
def test_raw_strings_are_rejected(current: Any, target: Any) -> None:
    with pytest.raises(IllegalTransitionError):
        CASE.transition(current, target, Actor.SYSTEM)


@pytest.mark.parametrize("actor", ["human", "system", None, CAS.CANDIDATE])
def test_invalid_actors_are_rejected(actor: Any) -> None:
    assert not CASE.allows(CAS.CANDIDATE, CAS.INCOMPLETE, actor)
    with pytest.raises(IllegalTransitionError):
        INVOICE.transition(INV.READY_FOR_REVIEW, INV.RELEASED, actor)


@pytest.mark.parametrize("state", ["RELEASED", CAS.CONFIRMED_BY_HUMAN, "nope", None])
def test_terminal_lookup_rejects_unknown_states(state: Any) -> None:
    with pytest.raises(ValueError):
        INVOICE.is_terminal(state)


@pytest.mark.parametrize("field", ["name", "state_type", "transitions", "human_only"])
def test_machine_configuration_cannot_be_reassigned(field: str) -> None:
    with pytest.raises(AttributeError):
        setattr(INVOICE, field, frozenset())


def test_tables_reject_mixed_or_incomplete_definitions() -> None:
    with pytest.raises(ValueError):
        StateMachine("mixed", {CAS.CANDIDATE: frozenset(), INVG.QUEUED: frozenset()})
    with pytest.raises(ValueError):
        StateMachine("partial", {CAS.CANDIDATE: frozenset()})
    full = {state: frozenset[CaseState]() for state in CaseState}
    with pytest.raises(ValueError):
        StateMachine("foreign", full | {CAS.CANDIDATE: frozenset({INVG.QUEUED})})  # type: ignore[misc]
    with pytest.raises(ValueError):
        StateMachine("foreign", full, human_only=frozenset({INVG.QUEUED}))  # type: ignore[misc]


def test_superseded_never_reaches_a_decision_and_candidate_is_unchanged() -> None:
    assert not CASE.allows(CAS.SUPERSEDED, CAS.CONFIRMED_BY_HUMAN, Actor.HUMAN)
    assert not CASE.allows(CAS.SUPERSEDED, CAS.DISMISSED_BY_HUMAN, Actor.HUMAN)
    assert CASE.transitions[CAS.CANDIDATE] == frozenset({CAS.REVIEW_REQUIRED, CAS.INCOMPLETE})
    assert not CASE.is_terminal(CAS.SUPERSEDED)
