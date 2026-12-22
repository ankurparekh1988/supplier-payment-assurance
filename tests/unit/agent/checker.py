"""A test-only citation checker: ADR 0018's two checks, so the manifest can be proven.

SPA-24 builds the real validator. This one answers only whether a single citation would
pass both checks against a run's registered evidence and one request's manifest.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from spa.agent.pack import ModelInputManifest, Relation
from spa.domain.evidence import BINDING_KEYS, Evidence, verify


@dataclass(frozen=True)
class Cite:
    """A value cited under a ref and path, for a claim about ``evidence_id``.

    The evidence id is the claim's subject, resolved by the validator: the same id binds
    the source check and the visibility check, so an equal value on another payment fails.
    """

    ref: str
    path: str
    value: Any
    evidence_id: str
    type: str
    unit: str | None = None


@dataclass(frozen=True)
class CiteRelation:
    """A flag's link to a member, cited."""

    flag: str
    role: str
    member: str


def passes(
    citation: Cite | CiteRelation,
    *,
    run_id: UUID,
    request_no: int,
    manifest: ModelInputManifest,
    registered: Mapping[str, Evidence],
) -> bool:
    """Whether the citation passes the source check and the model-visibility check.

    Args:
        citation (Cite | CiteRelation): The citation.
        run_id (UUID): The draft's run.
        request_no (int): The request that produced the draft.
        manifest (ModelInputManifest): The manifest offered for that request.
        registered (Mapping[str, Evidence]): Every evidence row the run released, by id.

    Returns:
        bool: True only if both checks hold.
    """
    if (manifest.run_id, manifest.request_no) != (run_id, request_no):
        return False
    if isinstance(citation, CiteRelation):
        return Relation(citation.flag, citation.role, citation.member) in manifest.relations
    # 1. Source: registered in this run, still sealed, bound to an immutable source.
    evidence = registered.get(citation.evidence_id)
    if evidence is None or not verify(evidence):
        return False
    if set(evidence.source_binding) != BINDING_KEYS[evidence.kind]:
        return False
    # 2. Visibility: shown in this request, for this same evidence, exactly as cited.
    entry = manifest.entry(citation.ref, citation.path)
    return (
        entry is not None
        and entry.evidence_id == citation.evidence_id
        and (entry.type, entry.unit, entry.displayed)
        == (citation.type, citation.unit, citation.value)
    )
