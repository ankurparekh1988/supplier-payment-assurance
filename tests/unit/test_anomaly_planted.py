"""The anomaly evidence page's planted results are the domain's actual results (SPA-16)."""

import re
from pathlib import Path

from scripts.anomaly_planted import CASES, result, table

PAGE = Path(__file__).parents[2] / "docs" / "evidence" / "anomaly-rules.md"


def _block() -> str:
    found = re.search(
        r"<!-- planted:start -->\n(.*?)\n<!-- planted:end -->", PAGE.read_text("utf-8"), re.S
    )
    assert found, "the page has no planted block"
    return found.group(1)


def test_planted_results_match_the_evidence_page() -> None:
    assert _block() == table()


def test_every_planted_case_gives_its_expected_result() -> None:
    assert [result(c) for c in CASES] == [c.expected for c in CASES]


def test_every_rule_has_a_flag_and_a_clear_and_every_gap_reason_appears() -> None:
    from spa.domain import anomalies as anom

    for kind in anom.Kind:
        assert {c.expected for c in CASES if c.rule is kind} >= {"FLAGGED", "CLEAR"}
    assert {c.expected.split()[1] for c in CASES if c.expected.startswith("GAP")} == {
        g.value for g in anom.Gap
    }
