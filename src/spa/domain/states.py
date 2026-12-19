"""State machines for invoices, review cases and investigations.

Each machine is an immutable transition table. Use cases call ``transition`` before
persisting a state change; the database repeats the check with a CAS update. The table
says which moves exist and which need a person; who may act, and whether the evidence
supports the move, is enforced by the use case and the database, not here.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType


class Actor(StrEnum):
    """Who is asking for a transition."""

    HUMAN = "human"
    SYSTEM = "system"


class InvoiceState(StrEnum):
    """Hold states for a registered invoice (requirements state table, AMD-04)."""

    CHECKS_PENDING = "CHECKS_PENDING"
    HELD = "HELD"
    READY_FOR_REVIEW = "READY_FOR_REVIEW"
    ESCALATED = "ESCALATED"
    RELEASED = "RELEASED"
    REJECTED = "REJECTED"


class CaseState(StrEnum):
    """Review states for a detection or screening case."""

    CANDIDATE = "CANDIDATE"
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    INCOMPLETE = "INCOMPLETE"
    CONFIRMED_BY_HUMAN = "CONFIRMED_BY_HUMAN"
    DISMISSED_BY_HUMAN = "DISMISSED_BY_HUMAN"
    SUPERSEDED = "SUPERSEDED"


class InvestigationState(StrEnum):
    """States of one agent investigation of a case (F2)."""

    NOT_REQUESTED = "NOT_REQUESTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    DRAFTED = "DRAFTED"
    INCOMPLETE = "INCOMPLETE"
    FAILED = "FAILED"
    DEFERRED_BUDGET = "DEFERRED_BUDGET"
    DEFERRED_DISABLED = "DEFERRED_DISABLED"


class IllegalTransitionError(ValueError):
    """Raised when a state change isn't allowed by its machine."""


@dataclass(frozen=True, slots=True, init=False)
class StateMachine[S: StrEnum]:
    """An immutable transition table with targets only a person may reach.

    States are checked by exact enum type, not by value: ``StrEnum`` members compare
    equal to their strings and to same-valued members of other enums, so
    ``CaseState.INCOMPLETE`` must never pass as ``InvestigationState.INCOMPLETE``.

    Attributes:
        name (str): Machine name, used in error messages.
        state_type (type[S]): The only enum this machine accepts.
        transitions (Mapping[S, frozenset[S]]): Allowed targets for each state.
        human_only (frozenset[S]): Targets a system actor may never set.
    """

    name: str
    state_type: type[S]
    transitions: Mapping[S, frozenset[S]]
    human_only: frozenset[S]

    def __init__(
        self,
        name: str,
        transitions: Mapping[S, frozenset[S]],
        human_only: frozenset[S] = frozenset(),
    ) -> None:
        """Create a machine.

        Args:
            name (str): Machine name.
            transitions (Mapping[S, frozenset[S]]): Allowed targets for every state of
                one enum. Terminal states map to an empty set.
            human_only (frozenset[S]): Targets that require a human actor.

        Raises:
            ValueError: If the table mixes enums, misses a state of its enum, or names
                a target or human-only state from another enum.
        """
        kinds = {type(state) for state in transitions}
        if len(kinds) != 1:
            raise ValueError(f"{name}: states must come from exactly one enum")
        state_type = kinds.pop()
        if set(transitions) != set(state_type):
            raise ValueError(f"{name}: every {state_type.__name__} needs a table entry")
        table = {state: frozenset(targets) for state, targets in transitions.items()}
        named = {t for targets in table.values() for t in targets} | set(human_only)
        if any(type(state) is not state_type for state in named):
            raise ValueError(f"{name}: targets must be {state_type.__name__} members")
        object.__setattr__(self, "name", name)
        object.__setattr__(self, "state_type", state_type)
        object.__setattr__(self, "transitions", MappingProxyType(table))
        object.__setattr__(self, "human_only", frozenset(human_only))

    def _owns(self, state: object) -> bool:
        return type(state) is self.state_type

    def allows(self, current: S, target: S, actor: Actor) -> bool:
        """Return whether ``actor`` may move from ``current`` to ``target``.

        Fails closed: a state from another enum, a raw string or an unknown actor is
        never allowed.

        Args:
            current (S): The present state.
            target (S): The requested state.
            actor (Actor): Who is asking.

        Returns:
            bool: True only if the table allows it and any human-only rule is met.
        """
        if not (self._owns(current) and self._owns(target) and type(actor) is Actor):
            return False
        if target not in self.transitions[current]:
            return False
        return not (target in self.human_only and actor is not Actor.HUMAN)

    def transition(self, current: S, target: S, actor: Actor) -> S:
        """Return ``target`` if the change is allowed.

        Args:
            current (S): The present state.
            target (S): The requested state.
            actor (Actor): Who is asking.

        Returns:
            S: The new state.

        Raises:
            IllegalTransitionError: If the table doesn't allow it, a system actor asks
                for a human-only target, or a state or actor has the wrong type.
        """
        if not self.allows(current, target, actor):
            raise IllegalTransitionError(
                f"{self.name}: {current!r} -> {target!r} not allowed for {actor!r}"
            )
        return target

    def is_terminal(self, state: S) -> bool:
        """Return whether no transition leaves ``state``.

        Args:
            state (S): A state of this machine.

        Returns:
            bool: True for a terminal state.

        Raises:
            ValueError: If ``state`` isn't a member of this machine's enum.
        """
        if not self._owns(state):
            raise ValueError(f"{self.name}: {state!r} is not a {self.state_type.__name__}")
        return not self.transitions[state]


_I = InvoiceState
INVOICE = StateMachine[InvoiceState](
    "invoice",
    {
        _I.CHECKS_PENDING: frozenset({_I.HELD, _I.READY_FOR_REVIEW, _I.REJECTED}),
        _I.HELD: frozenset({_I.READY_FOR_REVIEW, _I.ESCALATED, _I.REJECTED}),
        # AMD-04: stale or unavailable evidence sends a ready invoice back to pending.
        _I.READY_FOR_REVIEW: frozenset(
            {_I.RELEASED, _I.REJECTED, _I.ESCALATED, _I.HELD, _I.CHECKS_PENDING}
        ),
        _I.ESCALATED: frozenset({_I.READY_FOR_REVIEW, _I.HELD, _I.REJECTED}),
        _I.RELEASED: frozenset(),
        _I.REJECTED: frozenset(),
    },
    # FR-12 and FR-23: only an authorized person releases or rejects.
    human_only=frozenset({_I.RELEASED, _I.REJECTED}),
)

_C = CaseState
CASE = StateMachine[CaseState](
    "case",
    {
        _C.CANDIDATE: frozenset({_C.REVIEW_REQUIRED, _C.INCOMPLETE}),
        _C.INCOMPLETE: frozenset({_C.REVIEW_REQUIRED, _C.SUPERSEDED}),
        _C.REVIEW_REQUIRED: frozenset(
            {_C.INCOMPLETE, _C.SUPERSEDED, _C.CONFIRMED_BY_HUMAN, _C.DISMISSED_BY_HUMAN}
        ),
        # Duplicate cases only (2026-12-06 amendment): the build supersedes an open case
        # that was absorbed or lost its evidence; an unsupported one may return.
        _C.SUPERSEDED: frozenset({_C.REVIEW_REQUIRED, _C.INCOMPLETE}),
        # Decided cases never change; new evidence opens a linked case instead.
        _C.CONFIRMED_BY_HUMAN: frozenset(),
        _C.DISMISSED_BY_HUMAN: frozenset(),
    },
    human_only=frozenset({_C.CONFIRMED_BY_HUMAN, _C.DISMISSED_BY_HUMAN}),
)

_V = InvestigationState
_OUTCOMES = frozenset(
    {_V.DRAFTED, _V.INCOMPLETE, _V.FAILED, _V.DEFERRED_BUDGET, _V.DEFERRED_DISABLED}
)
INVESTIGATION = StateMachine[InvestigationState](
    "investigation",
    {
        _V.NOT_REQUESTED: frozenset({_V.QUEUED}),
        # A deferral is resumed by queueing; a budget or kill-switch stop defers. A
        # revoked requester, a dead task or a ledger that stays unreachable fails it.
        _V.QUEUED: frozenset({_V.RUNNING, _V.FAILED, _V.DEFERRED_BUDGET, _V.DEFERRED_DISABLED}),
        # RUNNING -> QUEUED is a bounded transient retry; the runner counts attempts.
        _V.RUNNING: _OUTCOMES | {_V.QUEUED},
        # Any outcome can be re-requested as a new run.
        **{outcome: frozenset({_V.QUEUED}) for outcome in _OUTCOMES},
    },
)
