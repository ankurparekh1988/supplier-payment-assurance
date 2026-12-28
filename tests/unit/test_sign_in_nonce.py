"""The sign-in nonce: signed by the server, dated, and useless to anyone who can't sign one."""

from datetime import UTC, datetime, timedelta

import pytest

from spa.app.identity import SIGN_IN_NONCE_LIFE, Pseudonyms, SignInNonces

NOW = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
NONCES = SignInNonces(b"k" * 32)


def test_an_issued_nonce_says_when_it_was_issued() -> None:
    assert NONCES.issued_at(NONCES.issue(NOW), NOW + timedelta(minutes=2)) == NOW


def test_no_two_nonces_are_the_same() -> None:
    assert NONCES.issue(NOW) != NONCES.issue(NOW)


def test_a_nonce_ends_and_is_never_from_the_future() -> None:
    nonce = NONCES.issue(NOW)
    assert NONCES.issued_at(nonce, NOW + SIGN_IN_NONCE_LIFE) == NOW
    assert NONCES.issued_at(nonce, NOW + SIGN_IN_NONCE_LIFE + timedelta(seconds=1)) is None
    assert NONCES.issued_at(nonce, NOW - timedelta(minutes=2)) is None


def test_a_changed_or_foreign_nonce_is_refused() -> None:
    issued, random, mac = NONCES.issue(NOW).split(".")
    later = str(int(issued) + 60)
    for wrong in (
        f"{later}.{random}.{mac}", f"{issued}.{random}x.{mac}", f"{issued}.{random}.{mac[:-1]}",
        f"{issued}.{random}", "", "..", "a.b.c", "\u00e9.b.c",
        SignInNonces(b"o" * 32).issue(NOW),
    ):  # fmt: skip
        assert NONCES.issued_at(wrong, NOW) is None, wrong


def test_the_key_is_checked_and_never_shown() -> None:
    with pytest.raises(ValueError, match="32 bytes"):
        SignInNonces(b"short")
    assert "kkk" not in repr(NONCES) and "kkk" not in repr(Pseudonyms(b"k" * 32))
