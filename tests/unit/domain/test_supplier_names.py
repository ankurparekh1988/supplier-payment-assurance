"""The ``name-norm/1`` rule: what groups, what stays apart, what gets no key (SPA-08)."""

import unicodedata

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spa.domain import supplier_names
from spa.domain.supplier_names import (
    APOSTROPHES,
    MAX_KEY_BYTES,
    Exclusion,
    Mode,
    RuleNotFrozenError,
    fingerprint,
    name_key,
    require_frozen,
)


def key(name: str) -> str | None:
    return name_key(name).key


# --- Groupings the rule makes (documented equivalences) ---


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("ACME LTD", "Acme Ltd"),  # case
        ("Acme  Ltd ", "Acme Ltd"),  # spacing
        ("Acme\u00a0Ltd", "Acme Ltd"),  # a no-break space is a space
        ("Acme\u200bLtd", "Acme Ltd"),  # a format character is a space
        ("Acme Limited", "Acme Ltd"),
        ("Acme L.T.D.", "Acme Ltd"),
        ("Acme Public Limited Company", "Acme Plc"),
        ("Acme P.L.C.", "Acme Plc"),
        ("Acme Limited Liability Partnership", "Acme LLP"),
        ("Smith & Sons", "Smith and Sons"),
        ("Caf\u00e9 Nero", "Cafe Nero"),  # Latin diacritic
        ("\u0130stanbul Foods", "Istanbul Foods"),  # dotted capital I
        ("Smith-Jones Ltd", "Smith Jones Ltd"),  # hyphen
        ("Smith/Jones Ltd", "Smith Jones Ltd"),  # slash
        ("A.B. Ltd", "A B Ltd"),  # period
    ],
)
def test_these_spellings_share_a_key(a: str, b: str) -> None:
    assert key(a) == key(b) is not None


@pytest.mark.parametrize("apostrophe", sorted(APOSTROPHES))
def test_every_pinned_apostrophe_is_deleted_and_stays_on_the_latin_branch(apostrophe: str) -> None:
    # U+02BC is a letter by category: it must not push the name to exact-only.
    result = name_key(f"St John{apostrophe}s Ambulance")
    assert (result.mode, result.key) == (Mode.NORMALIZED, "n:st johns ambulance")


# --- Hard negatives: similar names that stay apart ---


@pytest.mark.parametrize(
    "names",
    [
        ("Acme Ltd", "Acme LLP", "Acme Plc", "Acme"),  # legal forms are kept
        ("Acme Holdings Ltd", "Acme Ltd"),  # qualifiers are kept
        ("Acme (North) Ltd", "Acme (South) Ltd"),
        ("Unit 4 Ltd", "Unit 40 Ltd"),
        ("A1 Services", "A 1 Services"),
        ("J Smith Ltd", "J Smyth Ltd"),
        ("Smith & Son", "Smith & Sons"),
        ("The Works Ltd", "Works Ltd"),  # a leading article is kept
        ("A\u00b2 Ltd", "A2 Ltd"),  # compatibility forms aren't folded
        ("\ufb01ne Foods", "fine Foods"),  # a ligature isn't folded
        ("Stra\u00dfe Ltd", "Strasse Ltd"),  # no case folding of sharp s
        ("A+B Ltd", "A B Ltd"),  # symbols are kept
        ("\uff21cme Ltd", "Acme Ltd"),  # full-width letters stay exact
        ("Acme Co", "Acme Company"),  # "co" is never mapped
    ],
)
def test_similar_names_stay_apart(names: tuple[str, ...]) -> None:
    keys = [key(n) for n in names]
    assert None not in keys
    assert len(set(keys)) == len(names)


def test_non_latin_names_keep_their_marks_and_never_pool_with_the_latin_branch() -> None:
    arabic = "\u0645\u0624\u0633\u0633\u0629"
    marked = "\u0645\u064e\u0624\u0633\u0633\u0629"  # with a vowel mark
    assert name_key(arabic).mode is Mode.EXACT_ONLY
    assert key(arabic) != key(marked)
    # Mixed script stays exact, and keeps the spelling's apostrophes.
    mixed = name_key(f"{arabic} Ltd\u02bc")
    assert (mixed.mode, mixed.key) == (Mode.EXACT_ONLY, f"x:{arabic} Ltd\u02bc")
    assert name_key("ltd").key == "n:ltd" != name_key("\uff4c\uff54\uff44").key


def test_the_exact_only_key_is_nfc_with_collapsed_whitespace_not_the_literal_spelling() -> None:
    decomposed = "\uff21cme\u0301\u00a0 Ltd"
    assert key(decomposed) == "x:" + unicodedata.normalize("NFC", "\uff21cme\u0301") + " Ltd"


# --- No key ---


@pytest.mark.parametrize(
    "name",
    [".", "-", "--", "...", "\u00a9", "\u2122 \u00ae", "\u0301", "\u200b", "\u0007", "\u064e"],
)
def test_a_name_without_a_letter_or_digit_gets_no_key(name: str) -> None:
    assert name_key(name) == supplier_names.NameKey(Mode.NONE, None, Exclusion.NO_ALNUM)


def test_an_ampersand_alone_is_the_word_and() -> None:
    assert name_key("&") == supplier_names.NameKey(Mode.NORMALIZED, "n:and", None)


@pytest.mark.parametrize("name", ["\u00a9", "--", "\u0301", "\u200b\u200b", "\u0007"])
def test_symbol_mark_and_control_only_names_are_no_alnum(name: str) -> None:
    assert name_key(name) == supplier_names.NameKey(Mode.NONE, None, Exclusion.NO_ALNUM)


def test_the_byte_bound_applies_exactly_at_1000_and_to_every_branch() -> None:
    at = "a" * (MAX_KEY_BYTES - 2)  # plus the two-byte prefix: exactly 1,000
    assert name_key(at).key == "n:" + at
    assert name_key(at + "b").exclusion is Exclusion.KEY_TOO_LONG
    hangul = "\ud55c" * 500  # 1,500 bytes on the exact-only branch
    assert name_key(hangul) == supplier_names.NameKey(Mode.NONE, None, Exclusion.KEY_TOO_LONG)
    assert name_key("&" * 250).exclusion is Exclusion.KEY_TOO_LONG  # "and" expansion
    assert len(("x:" + "\ud55c" * 332).encode()) == 998
    assert name_key("\ud55c" * 332).mode is Mode.EXACT_ONLY


# --- Properties ---


@given(st.text(min_size=1, max_size=120))
def test_every_spelling_gets_exactly_one_classification(name: str) -> None:
    result = name_key(name)
    assert (result.key is None) == (result.mode is Mode.NONE) == (result.exclusion is not None)
    if result.key is not None:
        assert len(result.key.encode("utf-8")) <= MAX_KEY_BYTES
        assert result.key[:2] == ("n:" if result.mode is Mode.NORMALIZED else "x:")


@given(st.text(min_size=1, max_size=120))
def test_the_key_is_idempotent_on_its_own_branch(name: str) -> None:
    result = name_key(name)
    if result.key is not None:
        again = name_key(result.key[2:])
        assert (again.mode, again.key) == (result.mode, result.key)


# --- The freeze ---


def test_the_fingerprint_pins_the_unicode_database_and_every_table() -> None:
    assert unicodedata.unidata_version == "15.0.0"
    assert fingerprint() == fingerprint()
    assert len(fingerprint()) == 64


def test_an_unfrozen_or_different_rule_refuses() -> None:
    with pytest.raises(RuleNotFrozenError):
        require_frozen(None)
    with pytest.raises(RuleNotFrozenError):
        require_frozen("0" * 64)
    assert require_frozen(fingerprint()) == fingerprint()


# --- Frozen behaviour: exact keys, so a changed step can't pass unnoticed ---

GOLDEN = {
    "Acme Ltd": "n:acme ltd",
    "ACME  LIMITED ": "n:acme ltd",
    "Acme L.T.D.": "n:acme ltd",
    "Acme Public Limited Company": "n:acme plc",
    "Acme Limited Liability Partnership": "n:acme llp",
    "Smith & Sons": "n:smith and sons",
    "St John's Ambulance": "n:st johns ambulance",
    "Caf\u00e9 Nero": "n:cafe nero",
    "\u0130stanbul Foods": "n:istanbul foods",
    "Sainsburys S/Mkts": "n:sainsburys s mkts",
    "A+B Ltd": "n:a+b ltd",
    "A\u00b2 Ltd": "n:a\u00b2 ltd",
    "Stra\u00dfe Ltd": "n:stra\u00dfe ltd",
    "The Works (North) Ltd": "n:the works north ltd",
    "\uff21cme": "x:\uff21cme",
    "Unit 4": "n:unit 4",
}


@pytest.mark.parametrize(("name", "expected"), sorted(GOLDEN.items()))
def test_frozen_keys_are_exactly_these(name: str, expected: str) -> None:
    assert name_key(name).key == expected


def test_the_running_rule_is_the_frozen_one() -> None:
    assert not supplier_names.PLACEHOLDERS
    assert fingerprint() == supplier_names.EXPECTED_FINGERPRINT
    assert require_frozen() == supplier_names.EXPECTED_FINGERPRINT


@pytest.mark.parametrize(
    "change",
    [
        ("PLACEHOLDERS", frozenset({"n:various"})),
        ("MAX_KEY_BYTES", 999),
        ("LEGAL_FORMS", ()),
        ("APOSTROPHES", frozenset("'")),
    ],
)
def test_any_change_to_the_policy_refuses_before_writing(
    monkeypatch: pytest.MonkeyPatch, change: tuple[str, object]
) -> None:
    monkeypatch.setattr(supplier_names, change[0], change[1])
    with pytest.raises(RuleNotFrozenError):
        require_frozen()


def test_a_different_unicode_database_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unicodedata, "unidata_version", "15.1.0")
    with pytest.raises(RuleNotFrozenError):
        require_frozen()


# --- The ASCII path is the general path, faster: differential tests against it ---


def same(name: str) -> bool:
    return supplier_names._key(name, fast=True) == supplier_names._key(name, fast=False)


def test_every_one_and_two_character_ascii_string_gets_the_reference_key() -> None:
    chars = [chr(i) for i in range(128)]
    assert all(same(a) for a in chars)
    assert all(same(a + b) for a in chars for b in chars)


@given(st.text(alphabet=st.characters(max_codepoint=127), min_size=1, max_size=200))
@settings(max_examples=3_000)
def test_generated_ascii_names_get_the_reference_key(name: str) -> None:
    assert same(name)


@given(st.text(min_size=1, max_size=80))
@settings(max_examples=1_000)
def test_names_outside_ascii_still_take_the_general_path(name: str) -> None:
    assert same(name)


@pytest.mark.parametrize(
    "name",
    [
        *GOLDEN,
        "St John's",
        "St John`s",
        "O'Brien & Sons Ltd.",
        "A.B.C.  L.T.D.",
        "Smith-Jones/Brown (UK) Ltd",
        "Acme  Public   Limited Company",
        "Acme L.L.P.",
        "Acme p.l.c",
        "limited",
        "Ltd",
        "& ",
        "&&",
        " \t\nAcme\x0bLtd\x1f ",
        "\x00\x01\x7f",
        "...",
        "---",
        "'",
        "''",
        "`'`",
        "A+B",
        "100%",
        "#1 Ltd",
        "a" * 998,
        "a" * 999,
        "&" * 249,
        "&" * 250,
        "Unit 4",
        "unit 40",
        "THE WORKS LTD",
    ],
)
def test_targeted_ascii_names_get_the_reference_key(name: str) -> None:
    assert same(name)


def test_a_sample_of_the_w1_benchmark_names_gets_the_reference_key() -> None:
    # Every seventh of W1's 100,000 names (14,286), not all of them.
    names = [f"Unique Payee {n:06d} " + "Q" * 148 + f" {n % 10}" for n in range(0, 100_000, 7)]
    assert all(same(n) for n in names)
