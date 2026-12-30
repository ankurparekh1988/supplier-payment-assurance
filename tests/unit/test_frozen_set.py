"""The frozen measurement set (SPA-18 AC3): planted matches and known non-matches.

The set was frozen, with its SHA-256 pinned here, before anything was scored on it,
under ``screen-name/1``. Each scored change to the rule is one attempt, at most three
across the screening group. Misses are published as limitations, never tuned away
after the cap.
"""

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Any

from spa.domain.sanctions import RULE, Entry, EntryKind, HitResult, Index, Subject

FROZEN = Path(__file__).parents[1] / "fixtures" / "screening" / "frozen-set.json"
FROZEN_SHA256 = "d7501b7ead2a859be64d5967ecfa7567894befacf57bc50957354414f7d8e946"

# Planted ids the rule missed, and negatives it hit. Attempt 1 (screen-name/1, the
# baseline) and attempt 2 (screen-name/2: single words compared whole) give the same.
MISSED = frozenset({"psc-initial"})  # initials only: 84.6
FALSE_HITS: frozenset[str] = frozenset()


def _load() -> dict[str, Any]:
    data = FROZEN.read_bytes()
    assert hashlib.sha256(data).hexdigest() == FROZEN_SHA256, "the frozen set changed"
    loaded: dict[str, Any] = json.loads(data)
    return loaded


def _index(frozen: dict[str, Any]) -> Index:
    return Index(
        [
            Entry(
                e["unique_id"],
                EntryKind(e["kind"]),
                "Synthetic Regime",
                date(2022, 3, 1),
                tuple(e["names"]),
                tuple(e.get("registration_numbers", ())),
                tuple(e.get("postcodes", ())),
            )
            for e in frozen["listed"]
        ]
    )


def measure() -> tuple[dict[str, HitResult | None], dict[str, bool]]:
    """Score the frozen set.

    Returns:
        tuple[dict[str, HitResult | None], dict[str, bool]]: Each planted case's result
        against its own entry (None when missed), and whether each negative hit anything.
    """
    frozen = _load()
    index = _index(frozen)
    planted: dict[str, HitResult | None] = {}
    for case in frozen["planted"]:
        subject = Subject(
            case["id"], tuple(case["subject"]), case.get("company_number"), case.get("postcode")
        )
        hits = [h for h in index.screen(subject) if h.entry.unique_id == case["entry"]]
        planted[case["id"]] = hits[0].result if hits else None
    negatives = {
        case["id"]: bool(index.screen(Subject(case["id"], tuple(case["subject"]))))
        for case in frozen["negatives"]
    }
    return planted, negatives


def test_the_set_is_frozen() -> None:
    frozen = _load()
    assert (frozen["rule"], frozen["threshold"]) == ("screen-name/1", 85)  # as frozen
    assert RULE == "screen-name/2"  # attempt 2
    assert (len(frozen["planted"]), len(frozen["negatives"])) == (22, 12)


def test_the_baseline_result_is_as_recorded() -> None:
    planted, negatives = measure()
    assert {k for k, v in planted.items() if v is None} == MISSED
    assert {k for k, v in negatives.items() if v} == FALSE_HITS


def test_corroborated_planted_matches_are_strong() -> None:
    planted, _ = measure()
    assert planted["number"] is planted["postcode"] is planted["hyphen-number"] is HitResult.STRONG
