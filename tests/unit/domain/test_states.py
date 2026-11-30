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
        CAS.INCOMPLETE: {CAS.REVIEW_REQUIRED},
        CAS.REVIEW_REQUIRED: {CAS.INCOMPLETE, CAS.CONFIRMED_BY_HUMAN, CAS.DISMISSED_BY_HUMAN},
        CAS.CONFIRMED_BY_HUMAN: set(),
        CAS.DISMISSED_BY_HUMAN: set(),
    },
    "investigation": {
        INVG.NOT_REQUESTED: {INVG.QUEUED},
        INVG.QUEUED: {INVG.RUNNING, INVG.DEFERRED_BUDGET, INVG.DEFERRED_DISABLED},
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
    if legal:
        assert machine.transition(current, target, Actor.HUMAN) == target
        if target not in HUMAN_ONLY:
            assert machine.transition(current, target, Actor.SYSTEM) == target
    else:
        for actor in Actor:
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
