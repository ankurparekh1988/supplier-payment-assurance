"""Both prompts state the validator's citation rules, generated from its own tables."""

import re

import pytest

from spa.agent import prompts
from spa.agent.draft import (
    BOUNDS,
    CLAIM_ID,
    PAIR_PATHS,
    REASONS,
    SINGLE_PATHS,
    STANCE,
    SUBJECT_LETTER,
)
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
    assert "for both payments of a claim that compares two" in prompt.text


@BOTH
def test_each_prompt_states_every_claims_subject_and_object(prompt: Instructions) -> None:
    # /3 said only "a claim about a pair of payments", which flagged_pair is too, though its
    # subject is the flag and it has no object: a live draft was refused on its claims' binding.
    compared, others = re.search(
        r"Only these claims compare two payments: ([a-z_, ]+)\..*null object and exactly this "
        r"subject: ([^.]+)\.",
        prompt.text,
    ).groups()  # type: ignore[union-attr]
    assert set(compared.split(", ")) == set(PAIR_PATHS)
    named: dict[str, str] = {}
    for part in others.split("; "):
        claims, subject = part.split(": ")
        named |= dict.fromkeys(claims.split(", "), subject)
    what = {"f": "the flag's ref", "p": "one payment's ref", "c": "the case's ref"}
    assert named == {p: what[SUBJECT_LETTER[p]] for p in SINGLE_PATHS}


@BOTH
def test_each_prompt_states_the_ids_refs_and_limits_the_schema_cannot(prompt: Instructions) -> None:
    # Azure's strict mode has no patterns or array bounds; the parser still enforces them.
    found = re.search(r"List at most ([0-9a-z_, ]+); a list may be empty\.", prompt.text)
    assert found and found[1] == ", ".join(f"{n} {name}" for name, n in BOUNDS.items())
    assert "k and a number, k1, k2 and so on" in prompt.text
    assert CLAIM_ID.fullmatch("k1") and CLAIM_ID.fullmatch("k2")
    assert "Copy each ref exactly as the facts show it" in prompt.text


@BOTH
def test_each_prompt_states_what_the_values_must_support(prompt: Instructions) -> None:
    sides = {
        "possible_duplicate needs at least one of these claims": "supports",
        "likely_legitimate needs at least one of these": "challenges",
    }
    for start, side in sides.items():
        found = re.search(rf"{start}: ([a-z_, ]+)\.", prompt.text)
        assert found and set(found[1].split(", ")) == {p for p in STANCE if STANCE[p] == side}
    assert "payment_date (its date) and credit_status (its reversal)" in prompt.text
    assert "undetermined needs a missing item or a limitation" in prompt.text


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
    assert set(PROMPTS) == {"dup-investigate/4", "dup-investigate-a5/4"}
    assert DIRECT.text in A5.text
