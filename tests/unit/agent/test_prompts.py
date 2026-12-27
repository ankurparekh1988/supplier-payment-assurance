"""Both prompts state the validator's citation rules, generated from its own tables."""

import re

import pytest

from spa.agent import prompts
from spa.agent.draft import PAIR_PATHS, REASONS, SINGLE_PATHS
from spa.agent.prompts import A5, DIRECT, PROMPTS
from spa.app.ai import Instructions

BOTH = pytest.mark.parametrize("prompt", [DIRECT, A5], ids=["direct", "a5"])


def _stated(text: str, key: str, values: tuple[str, ...]) -> bool:
    return re.search(rf"(?<![a-z_]){key}: {' and '.join(values)}[;.]", text) is not None


@BOTH
def test_each_prompt_states_every_claims_exact_paths(prompt: Instructions) -> None:
    # A live draft was refused for citing a claim's paths other than the validator needs.
    for predicate, paths in {**PAIR_PATHS, **SINGLE_PATHS}.items():
        assert _stated(prompt.text, predicate, paths), predicate
    assert "for both payments of a pair claim" in prompt.text


@BOTH
def test_each_prompt_states_every_reasoning_codes_exact_claims(prompt: Instructions) -> None:
    for code, (predicates, _) in REASONS.items():
        assert _stated(prompt.text, code, predicates), code
    assert "all about one pair" in prompt.text


def test_the_rules_are_generated_from_the_validators_tables(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(PAIR_PATHS, "date_gap", ("date", "period"))
    monkeypatch.setitem(REASONS, "credit_offsets", (("credit_matched", "no_credit"), "x"))
    rules = prompts.citation_rules()
    assert _stated(rules, "date_gap", ("date", "period"))
    assert _stated(rules, "credit_offsets", ("credit_matched", "no_credit"))


def test_the_stated_rules_are_new_prompt_versions() -> None:
    assert set(PROMPTS) == {"dup-investigate/3", "dup-investigate-a5/3"}
    assert DIRECT.text in A5.text
