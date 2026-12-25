"""Matching a run's traced model calls to the ledger's reservations, privately.

The worker logs each run's calls by masked reference (``agent.run_summary``); the owner's
ledger snapshot holds the reservations. A reservation's reference is derived from its id,
so each call is tied to its run and request number without the ledger storing an ordinal
or the provider returning a request id. Anything missing or ambiguous is unverified.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from spa.app.ai import call_ref, run_ref


@dataclass(frozen=True)
class TracedCall:
    """One call as the run's summary line names it.

    Attributes:
        run_ref (str): The run's masked reference.
        request_no (int | None): The chat request number; None for a screening call.
        operation (str): ``chat``, ``shield`` or ``pii``.
        call_ref (str): The reservation's masked reference.
    """

    run_ref: str
    request_no: int | None
    operation: str
    call_ref: str


@dataclass(frozen=True)
class CallMatch:
    """A traced call, or an untraced reservation of the run, and what the ledger holds.

    Attributes:
        call_ref (str): The masked reference.
        status (Literal["matched", "unverified"]): ``matched`` for exactly one reservation
            of the same run; anything else is unverified.
        state (str | None): The reservation's state, when matched.
        actual_cost (int | None): Its actual cost in micro-dollars, if settled.
        prompt_tokens (int | None): The tokens it settled for, if any.
        completion_tokens (int | None): Likewise.
    """

    call_ref: str
    status: Literal["matched", "unverified"]
    state: str | None = None
    actual_cost: int | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


def traced(summary: str) -> list[TracedCall]:
    """The calls one ``agent.run_summary`` line names, in order.

    Args:
        summary (str): The log line.

    Returns:
        list[TracedCall]: One per call; empty for ``calls=none``.
    """
    fields = dict(part.split("=", 1) for part in summary.split(" ")[1:] if "=" in part)
    found = []
    for item in fields.get("calls", "none").split(","):
        if item == "none":
            continue
        number, operation, ref = item.split(":")
        found.append(TracedCall(fields["run_ref"], None if number == "s" else int(number),
                                operation, ref))  # fmt: skip
    return found


def match_calls(
    reservations: Iterable[Mapping[str, Any]], traced_calls: Sequence[TracedCall]
) -> list[CallMatch]:
    """Match each traced call to exactly one reservation of its run.

    Args:
        reservations (Iterable[Mapping[str, Any]]): Reservation documents, as the
            snapshot holds them, in any order.
        traced_calls (Sequence[TracedCall]): The run's calls.

    Returns:
        list[CallMatch]: One per traced call, then one per reservation of a traced run
        that no call names (unverified).
    """
    by_ref: dict[str, list[Mapping[str, Any]]] = {}
    for doc in reservations:
        by_ref.setdefault(call_ref(str(doc["id"])), []).append(doc)
    runs = {c.run_ref for c in traced_calls}
    matches = []
    for call in traced_calls:
        docs = by_ref.get(call.call_ref, [])
        if len(docs) != 1 or run_ref_of(docs[0]) != call.run_ref:
            matches.append(CallMatch(call.call_ref, "unverified"))
            continue
        doc = docs[0]
        matches.append(CallMatch(call.call_ref, "matched", doc.get("state"),
                                 doc.get("actual_cost"), doc.get("prompt_tokens"),
                                 doc.get("completion_tokens")))  # fmt: skip
    named = {c.call_ref for c in traced_calls}
    for ref, docs in by_ref.items():
        if ref not in named and any(run_ref_of(d) in runs for d in docs):
            matches.append(CallMatch(ref, "unverified"))
    return matches


def run_ref_of(doc: Mapping[str, Any]) -> str | None:
    """The masked run reference of a reservation document, if it belongs to a run.

    Args:
        doc (Mapping[str, Any]): A reservation document.

    Returns:
        str | None: :func:`spa.app.ai.run_ref` of its ``run_id``, or None.
    """
    run_id = doc.get("run_id")
    return None if run_id is None else run_ref(UUID(str(run_id)))
