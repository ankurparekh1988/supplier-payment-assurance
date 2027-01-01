"""Every prompt says how to choose from the offer; the offered schema says what holds."""

import re

import pytest

from spa.agent.draft import BOUNDS
from spa.agent.prompts import A5, DIRECT, PROMPTS, RULE, list_limits
from spa.app.ai import Instructions

BOTH = pytest.mark.parametrize("prompt", [DIRECT, A5, RULE], ids=["direct", "a5", "rule"])


@BOTH
def test_no_prompt_asks_for_the_fields_a_claim_cites(prompt: Instructions) -> None:
    # The server derives them, so the model is never asked to name one.
    assert "path" not in prompt.text and "credit," not in prompt.text
    assert "the server adds the values each claim cites" in prompt.text


@BOTH
def test_each_prompt_says_the_schema_offers_only_what_the_facts_support(
    prompt: Instructions,
) -> None:
    # Runs 4 to 8 were refused for claims the model composed; now it only chooses.
    assert "The schema offers only what the shown facts support" in prompt.text
    assert "every claim on the other side of the pair" in prompt.text
    assert "undetermined when the facts can't decide, with a missing item or a limitation" in (
        prompt.text
    )


@BOTH
def test_each_prompt_says_the_flag_alone_does_not_decide(prompt: Instructions) -> None:
    # Live drafts called a different supplier and a matched credit possible duplicates.
    assert "The flag only means the duplicate rule matched" in prompt.text
    assert "a matched credit or a different supplier name points to likely_legitimate" in (
        prompt.text
    )
    # The gap, not the period: the hosted A5 pair is days apart across a month end.
    assert "payments days apart suggest a duplicate" in prompt.text
    assert "about a month apart suggest a recurring payment" in prompt.text
    assert "different periods" not in prompt.text


@BOTH
def test_each_prompt_states_the_list_limits_the_schema_cannot(prompt: Instructions) -> None:
    # Azure's strict mode has no array bounds; the parser still enforces them.
    found = re.search(r"List at most ([0-9a-z_, ]+); a list may be empty\.", prompt.text)
    stated = ", ".join(f"{n} {name}" for name, n in BOUNDS.items() if name != "claims")
    assert found and found[1] == stated and list_limits() in prompt.text


def test_the_prompts_are_new_versions() -> None:
    assert set(PROMPTS) == {"dup-investigate/6", "dup-investigate-a5/6", "dup-investigate-rule/1"}
    assert DIRECT.text in A5.text
    assert "call member_detail exactly once for the later payment" in A5.text


def test_the_rule_prompt_forces_one_lookup_and_never_asks_for_the_rule_text() -> None:
    # The clause is the server's to show: the model cites its ref and never restates it.
    assert DIRECT.text in RULE.text
    assert "call find_rule exactly once, for the later payment of the flagged pair" in RULE.text
    assert "claim it and never describe it" in RULE.text
    # An empty search is a gap in what was found, never a finding that no rule applies.
    assert "say only that no applicable rule was found, never that none applies" in RULE.text
    assert "no procedure rule applies" not in RULE.text
