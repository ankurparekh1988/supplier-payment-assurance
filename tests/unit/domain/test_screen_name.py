"""Rule ``screen-name/1``: normalisation, scoring, applicability and the exact-name test."""

import pytest

from spa.domain.screening import (
    EXPECTED_FINGERPRINT,
    THRESHOLD,
    company_form,
    fingerprint,
    normalise,
    qualifies,
    score,
)


def test_the_rule_is_pinned() -> None:
    assert fingerprint() == EXPECTED_FINGERPRINT
    assert THRESHOLD == 85


@pytest.mark.parametrize(
    ("published", "expected"),
    [
        ("ACME Widgets Limited", "acme widgets ltd"),
        ("Acme  Widgets, Ltd.", "acme widgets ltd"),
        ("Smith & Sons PLC", "smith and sons plc"),
        ("Café Rouge Public Limited Company", "cafe rouge plc"),
        (
            "\uff21\uff23\uff2d\uff25 \uff2c\uff34\uff24",
            "acme ltd",
        ),  # full-width forms fold under NFKC
        ("Straße Bau L.L.P.", "strasse bau llp"),  # casefold
        ("O'Brien Ltd", "obrien ltd"),
    ],
)
def test_published_spellings_normalise(published: str, expected: str) -> None:
    assert normalise(published) == expected


def test_non_latin_forms_keep_their_letters() -> None:
    assert normalise("Компания  Альфа") == "компания альфа"


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Acme Widgets Limited", True),
        ("Acme Widgets PLC", True),
        ("Acme LLP", True),
        ("Ltd", False),  # a form alone names nothing
        ("Leeds City Council", False),
        ("J Smith", False),
        ("Limited Edition Prints", False),  # only the final tokens count
    ],
)
def test_a_company_legal_form_is_the_name_norm_forms_on_the_final_tokens(
    name: str, expected: bool
) -> None:
    assert company_form(name) is expected


def test_word_order_and_subsets_score_100_without_being_equal() -> None:
    assert score("Widgets Acme Ltd", "Acme Widgets Ltd") == 100
    assert score("Acme Ltd", "Acme Holdings Ltd") == 100
    assert normalise("Acme Ltd") != normalise("Acme Holdings Ltd")


def test_the_threshold_is_inclusive_at_85() -> None:
    assert qualifies(85.0)
    assert not qualifies(84.99)


def test_a_near_match_qualifies_and_an_unrelated_name_does_not() -> None:
    assert qualifies(score("Acme Widget Supplies Ltd", "Acme Widgets Supplies Ltd"))
    assert not qualifies(score("Acme Widgets Ltd", "Northern Paving Ltd"))
