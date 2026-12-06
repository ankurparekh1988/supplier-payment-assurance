"""Brute-force grouping for the SPA-10 tests: merge sets until nothing changes."""

from collections.abc import Sequence
from uuid import UUID

from spa.domain.cases import FAMILY_OF, Family, FlagIn


def components(flags: Sequence[FlagIn]) -> set[tuple[Family, frozenset[UUID]]]:
    """Return every family's connected member sets, by repeated pairwise merging."""
    out: set[tuple[Family, frozenset[UUID]]] = set()
    for family in Family:
        edges = [(f.earlier, f.later) for f in flags if FAMILY_OF[f.rule] is family]
        groups = [{a, b} for a, b in edges]
        changed = True
        while changed:
            changed = False
            for i in range(len(groups)):
                for j in range(i + 1, len(groups)):
                    if groups[i] & groups[j]:
                        groups[i] |= groups.pop(j)
                        changed = True
                        break
                if changed:
                    break
        out |= {(family, frozenset(g)) for g in groups}
    return out
