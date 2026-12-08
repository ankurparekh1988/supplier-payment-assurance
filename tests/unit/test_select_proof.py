"""A window restores exactly one valid, unexpired, newest proved checkpoint, or none at all."""

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from scripts.window.select_proof import choose

from spa.adapters.checkpoint_store import Proof, ProofError, StoredArchive

NOW = datetime(2026, 12, 20, 12, tzinfo=UTC)
A = UUID("019b0000-0000-7000-8000-00000000000a")
B = UUID("019b0000-0000-7000-8000-00000000000b")
GEN = UUID("019b0000-0000-7000-8000-0000000000ff")


def _proof(epoch: UUID, created: datetime) -> bytes:
    archive = StoredArchive(f"{epoch}/{GEN}.dump", "e1", None, "a" * 64, 10)
    manifest = StoredArchive(f"{epoch}/{GEN}.manifest.json", "e2", None, "b" * 64, 5)
    proof = Proof.for_archive(
        archive, manifest, epoch=epoch, generation=GEN, resource_ids=["/x"],
        created_at=created, verified_at=created + timedelta(minutes=5),
    )  # fmt: skip
    return proof.to_json().encode()


OLD, NEW = _proof(A, NOW - timedelta(days=9)), _proof(B, NOW - timedelta(days=2))


def test_the_newest_proof_by_its_own_creation_time() -> None:
    chosen = choose({f"{B}.json": NEW, f"{A}.json": OLD}, NOW)
    assert chosen is not None
    assert (chosen.proof.epoch, chosen.proof_sha256) == (B, hashlib.sha256(NEW).hexdigest())


def test_a_pin_selects_exactly_that_proof_again() -> None:
    pin = {"epoch": str(A), "generation": str(GEN), "proof_sha256": hashlib.sha256(OLD).hexdigest()}
    chosen = choose({f"{B}.json": NEW, f"{A}.json": OLD}, NOW, pin=pin)
    assert chosen is not None and chosen.proof.epoch == A


def test_the_first_window_finds_nothing_proved() -> None:
    assert choose({}, NOW, first=True) is None


@pytest.mark.parametrize(
    ("blobs", "kwargs"),
    [
        pytest.param({}, {}, id="nothing proved, not the first window"),
        pytest.param({f"{A}.json": OLD}, {"first": True}, id="a first window with a proof"),
        pytest.param({f"{A}.json": OLD, f"{B}.json": b"{"}, {}, id="one unreadable: no fallback"),
        pytest.param({f"{B}.json": OLD}, {}, id="named for another epoch"),
        pytest.param({f"{A}.json": OLD, "notes.txt": b""}, {}, id="an unexpected blob"),
        pytest.param({f"{A}.json": _proof(A, NOW - timedelta(days=36))}, {}, id="expired"),
        pytest.param({f"{A}.json": _proof(A, NOW + timedelta(hours=1))}, {}, id="dated ahead"),
        pytest.param(
            {f"{A}.json": OLD},
            {"pin": {"epoch": str(A), "generation": str(GEN), "proof_sha256": "0" * 64}},
            id="the pinned proof changed",
        ),
        pytest.param(
            {f"{A}.json": OLD},
            {"pin": {"epoch": str(B), "generation": str(GEN), "proof_sha256": "0" * 64}},
            id="the pinned proof is gone",
        ),
    ],
)
def test_anything_else_refuses(blobs: dict[str, bytes], kwargs: dict) -> None:  # type: ignore[type-arg]
    with pytest.raises(ProofError):
        choose(blobs, NOW, **kwargs)
