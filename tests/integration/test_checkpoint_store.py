"""The checkpoint store on the local blob emulator: create-only writes and the proof check.

SPA_TEST_BLOB_CONNECTION must be exactly ``UseDevelopmentStorage=true`` (Azurite on
127.0.0.1). Every test uses its own random containers and deletes only them.
"""

import asyncio
import hashlib
import json
import os
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from azure.storage.blob.aio import BlobServiceClient

from spa.adapters import checkpoint_store
from spa.adapters.checkpoint_store import (
    API_VERSION,
    CheckpointStore,
    Proof,
    ProofError,
    StoreConflictError,
    inventory_hash,
)
from spa.domain.ids import new_epoch

EMULATOR = "UseDevelopmentStorage=true"
CONNECTION = os.environ.get("SPA_TEST_BLOB_CONNECTION", "")
if not CONNECTION:
    if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
        raise RuntimeError("SPA_TEST_BLOB_CONNECTION is required when SPA_REQUIRE_INTEGRATION=1")
    pytest.skip("SPA_TEST_BLOB_CONNECTION not set", allow_module_level=True)
if CONNECTION != EMULATOR:
    pytest.fail(f"blob tests refused: only {EMULATOR} is accepted", pytrace=False)

RESOURCES = (
    "/subscriptions/s/resourceGroups/rg-spa-dev-uks/providers/Microsoft.App/containerApps/api",
    "/subscriptions/s/resourceGroups/rg-spa-dev-uks/providers/Microsoft.DBforPostgreSQL/"
    "flexibleServers/pg",
)


@pytest.fixture
async def store() -> AsyncIterator[CheckpointStore]:
    service = BlobServiceClient.from_connection_string(CONNECTION, api_version=API_VERSION)
    suffix = secrets.token_hex(4)
    archives = service.get_container_client(f"it-ckpt-{suffix}")
    status = service.get_container_client(f"it-status-{suffix}")
    await archives.create_container()
    await status.create_container()
    try:
        yield CheckpointStore(archives, status)
    finally:
        await archives.delete_container()
        await status.delete_container()
        await service.close()


@pytest.fixture
def archive(tmp_path: Path) -> Path:
    path = tmp_path / "c.dump"
    path.write_bytes(secrets.token_bytes(4096))
    return path


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


MANIFEST = b'{"generation": "g"}'


async def _proof(
    store: CheckpointStore, archive: Path, *, created_at: datetime | None = None
) -> Proof:
    epoch, generation = new_epoch(), new_epoch()
    stored = await store.put_archive(epoch, generation, archive, _sha(archive))
    manifest = await store.put_manifest(epoch, generation, MANIFEST)
    now = datetime.now(UTC)
    return Proof.for_archive(
        stored,
        manifest,
        epoch=epoch,
        generation=generation,
        resource_ids=RESOURCES,
        created_at=created_at or now,
        verified_at=now,
    )


async def test_a_recorded_proof_checks_out(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    checked = await store.check_proof(proof.epoch, inventory_hash(RESOURCES))
    assert checked == proof


async def test_an_archive_is_never_overwritten(store: CheckpointStore, archive: Path) -> None:
    epoch, generation = new_epoch(), new_epoch()
    first = await store.put_archive(epoch, generation, archive, _sha(archive))
    await asyncio.to_thread(archive.write_bytes, b"something else")
    with pytest.raises(StoreConflictError):
        await store.put_archive(epoch, generation, archive, _sha(archive))
    assert (await store.archive_properties(first.name)).etag == first.etag


async def test_a_proof_is_written_once(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    with pytest.raises(StoreConflictError):
        await store.record_proof(replace(proof, inventory="0" * 64))


async def test_no_proof_means_no_deletion(store: CheckpointStore) -> None:
    with pytest.raises(ProofError, match="no proof"):
        await store.check_proof(new_epoch(), inventory_hash(RESOURCES))


async def test_a_different_inventory_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    with pytest.raises(ProofError, match="inventory"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES[:1]))


async def test_a_changed_archive_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    # Someone with write access replaces the bytes: the identity no longer matches.
    await store.archives.upload_blob(proof.archive, b"replaced", overwrite=True)
    with pytest.raises(ProofError, match="archive changed"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES))


async def test_a_deleted_archive_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    await store.archives.delete_blob(proof.archive)
    with pytest.raises(ProofError, match="archive missing"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES))


async def test_an_expired_proof_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    later = datetime.now(UTC) + timedelta(days=36)
    with pytest.raises(ProofError, match="expired"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES), now=later)


async def test_a_late_verification_never_extends_retention(
    store: CheckpointStore, archive: Path
) -> None:
    # Dumped 34 days ago, verified only now: retention still runs from the dump.
    created = datetime.now(UTC) - timedelta(days=34)
    proof = await _proof(store, archive, created_at=created)
    assert proof.expires_at == created + checkpoint_store.RETENTION
    await store.record_proof(proof)
    in_two_days = datetime.now(UTC) + timedelta(days=2)
    with pytest.raises(ProofError, match="expired"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES), now=in_two_days)


async def test_a_missing_manifest_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    await store.archives.delete_blob(proof.manifest)
    with pytest.raises(ProofError, match="manifest missing"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES))


async def test_a_replaced_manifest_is_refused(store: CheckpointStore, archive: Path) -> None:
    proof = await _proof(store, archive)
    await store.record_proof(proof)
    await store.archives.upload_blob(proof.manifest, b'{"generation": "h"}', overwrite=True)
    with pytest.raises(ProofError, match="manifest changed"):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES))


async def _recorded_as(store: CheckpointStore, proof: Proof) -> None:
    # Written behind the record step's back, as a damaged or forged status blob would be.
    await store.status.upload_blob(f"{proof.epoch}.json", proof.to_json().encode())


@pytest.mark.parametrize(
    ("change", "message"),
    [
        # Another window's archive, under this epoch's proof.
        (lambda p: {"archive": f"{new_epoch()}/{p.generation}.dump"}, "canonical"),
        (lambda p: {"manifest": f"{p.epoch}/{new_epoch()}.manifest.json"}, "canonical"),
        (lambda p: {"verified_at": datetime.now(UTC) + timedelta(hours=1)}, "future"),
        (
            lambda p: {
                "verified_at": p.verified_at - timedelta(hours=1),
                "created_at": p.verified_at - timedelta(minutes=30),
            },
            "before",
        ),
        (lambda p: {"expires_at": p.expires_at + timedelta(days=30)}, "retention"),
    ],
)
async def test_an_inconsistent_proof_is_refused(
    store: CheckpointStore, archive: Path, change: Any, message: str
) -> None:
    proof = await _proof(store, archive)
    await _recorded_as(store, replace(proof, **change(proof)))
    with pytest.raises(ProofError, match=message):
        await store.check_proof(proof.epoch, inventory_hash(RESOURCES))


async def test_a_malformed_proof_is_refused(store: CheckpointStore) -> None:
    epoch = new_epoch()
    await store.status.upload_blob(f"{epoch}.json", b'{"epoch": "x"}')
    with pytest.raises(ProofError, match="unreadable"):
        await store.check_proof(epoch, inventory_hash(RESOURCES))


def test_the_inventory_hash_ignores_order_and_case() -> None:
    shuffled = tuple(r.upper() for r in reversed(RESOURCES))
    assert inventory_hash(shuffled) == inventory_hash(RESOURCES)
    assert inventory_hash(RESOURCES[:1]) != inventory_hash(RESOURCES)


def _close_files(archive: Path, folder: Path, epoch: UUID, generation: UUID) -> tuple[Path, Path]:
    data = archive.read_bytes()
    manifest = folder / "m.json"
    manifest.write_text(
        json.dumps(
            {
                "epoch": str(epoch),
                "generation": str(generation),
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
                "created_at": datetime.now(UTC).isoformat(),
            }
        )
    )
    resources = folder / "resources.txt"
    resources.write_text("\n".join(RESOURCES))
    return manifest, resources


async def test_the_close_steps_put_record_and_check_through_the_cli(
    store: CheckpointStore, archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch, generation = new_epoch(), new_epoch()
    files = await asyncio.to_thread(_close_files, archive, tmp_path, epoch, generation)
    manifest, resources = files
    monkeypatch.setenv("SPA_STORE_CONNECTION", EMULATOR)
    monkeypatch.setenv("SPA_STORE_ARCHIVES", store.archives.container_name)
    monkeypatch.setenv("SPA_STORE_STATUS", store.status.container_name)
    ids = ["--epoch", str(epoch), "--generation", str(generation), "--manifest", str(manifest)]
    check = ["check", "--epoch", str(epoch), "--resources", str(resources)]

    async def step(*argv: str) -> int:
        # Each step is its own process in the workflow: here, its own event loop.
        return await asyncio.to_thread(checkpoint_store.main, list(argv))

    assert await step(*check) == 1  # nothing proved yet
    stored = tmp_path / "c.dump.stored.json"
    record = ["record", *ids, "--stored", str(stored), "--resources", str(resources)]
    assert await step("put", *ids, "--archive", str(archive)) == 0
    assert await step("put", *ids, "--archive", str(archive)) == 1  # create-only
    assert await step(*record) == 0
    assert await step(*check) == 0
    await asyncio.to_thread(resources.write_text, RESOURCES[0])
    assert await step(*check) == 1  # a different inventory


async def test_an_archive_that_differs_from_its_manifest_is_never_uploaded(
    store: CheckpointStore, archive: Path
) -> None:
    epoch, generation = new_epoch(), new_epoch()
    with pytest.raises(ProofError, match="manifest"):
        await store.put_archive(epoch, generation, archive, "0" * 64)
    assert [b async for b in store.archives.list_blobs()] == []


async def test_a_blob_replaced_after_it_was_stored_is_never_proved(
    store: CheckpointStore, archive: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    epoch, generation = new_epoch(), new_epoch()
    files = await asyncio.to_thread(_close_files, archive, tmp_path, epoch, generation)
    manifest, resources = files
    monkeypatch.setenv("SPA_STORE_CONNECTION", EMULATOR)
    monkeypatch.setenv("SPA_STORE_ARCHIVES", store.archives.container_name)
    monkeypatch.setenv("SPA_STORE_STATUS", store.status.container_name)
    ids = ["--epoch", str(epoch), "--generation", str(generation), "--manifest", str(manifest)]
    stored = tmp_path / "c.dump.stored.json"

    async def step(*argv: str) -> int:
        return await asyncio.to_thread(checkpoint_store.main, list(argv))

    assert await step("put", *ids, "--archive", str(archive)) == 0
    # Same size, different bytes, written behind the close step's back.
    size = (await asyncio.to_thread(archive.stat)).st_size
    name = f"{epoch}/{generation}.dump"
    await store.archives.upload_blob(name, b"x" * size, overwrite=True)
    record = ["record", *ids, "--stored", str(stored), "--resources", str(resources)]
    assert await step(*record) == 1
    with pytest.raises(ProofError, match="no proof"):
        await store.check_proof(epoch, inventory_hash(RESOURCES))


async def _put_and_record(
    store: CheckpointStore, archive: Path, folder: Path, verified: Callable[[datetime], datetime]
) -> tuple[UUID, datetime, int]:
    epoch, generation = new_epoch(), new_epoch()
    manifest, resources = await asyncio.to_thread(_close_files, archive, folder, epoch, generation)
    created = datetime.fromisoformat(json.loads(manifest.read_text())["created_at"])
    ids = ["--epoch", str(epoch), "--generation", str(generation), "--manifest", str(manifest)]
    stored = folder / "c.dump.stored.json"
    put = ["put", *ids, "--archive", str(archive)]
    assert await asyncio.to_thread(checkpoint_store.main, put) == 0
    at = verified(created)
    record = ["record", *ids, "--stored", str(stored), "--resources", str(resources)]
    record += ["--verified-at", at.isoformat()]
    return epoch, at, await asyncio.to_thread(checkpoint_store.main, record)


@pytest.fixture
def cli_store(store: CheckpointStore, monkeypatch: pytest.MonkeyPatch) -> CheckpointStore:
    monkeypatch.setenv("SPA_STORE_CONNECTION", EMULATOR)
    monkeypatch.setenv("SPA_STORE_ARCHIVES", store.archives.container_name)
    monkeypatch.setenv("SPA_STORE_STATUS", store.status.container_name)
    return store


async def test_the_record_carries_the_time_verification_passed(
    cli_store: CheckpointStore, archive: Path, tmp_path: Path
) -> None:
    # The proof is recorded only after the cut, so it states when verification passed.
    epoch, at, status = await _put_and_record(cli_store, archive, tmp_path, lambda created: created)
    assert status == 0
    raw = await (await cli_store.status.download_blob(f"{epoch}.json")).readall()
    assert Proof.from_json(raw).verified_at == at


@pytest.mark.parametrize(
    "verified",
    [lambda _: datetime.now(UTC) + timedelta(hours=1), lambda created: created - timedelta(days=1)],
    ids=["ahead", "before the dump"],
)
async def test_a_verified_time_out_of_order_is_refused(
    cli_store: CheckpointStore,
    archive: Path,
    tmp_path: Path,
    verified: Callable[[datetime], datetime],
) -> None:
    epoch, _, status = await _put_and_record(cli_store, archive, tmp_path, verified)
    assert status == 1
    with pytest.raises(ProofError, match="no proof"):
        await cli_store.check_proof(epoch, inventory_hash(RESOURCES))
