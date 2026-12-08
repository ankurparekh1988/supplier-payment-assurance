"""The open's checkpoint selection against the blob emulator: download exactly what was proved.

SPA_TEST_BLOB_CONNECTION must be exactly ``UseDevelopmentStorage=true``.
"""

import asyncio
import hashlib
import json
import os
import secrets
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from azure.storage.blob.aio import BlobServiceClient
from scripts.window import select_proof

from spa.adapters import checkpoint_store
from spa.adapters.checkpoint_store import API_VERSION, CheckpointStore
from spa.domain.ids import new_epoch

EMULATOR = "UseDevelopmentStorage=true"
CONNECTION = os.environ.get("SPA_TEST_BLOB_CONNECTION", "")
if not CONNECTION:
    if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
        raise RuntimeError("SPA_TEST_BLOB_CONNECTION is required when SPA_REQUIRE_INTEGRATION=1")
    pytest.skip("SPA_TEST_BLOB_CONNECTION not set", allow_module_level=True)
if CONNECTION != EMULATOR:
    pytest.fail(f"blob tests refused: only {EMULATOR} is accepted", pytrace=False)


@pytest.fixture
async def store(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[CheckpointStore]:
    service = BlobServiceClient.from_connection_string(CONNECTION, api_version=API_VERSION)
    suffix = secrets.token_hex(4)
    archives = service.get_container_client(f"it-ckpt-{suffix}")
    status = service.get_container_client(f"it-status-{suffix}")
    await archives.create_container()
    await status.create_container()
    monkeypatch.setenv("SPA_STORE_CONNECTION", EMULATOR)
    monkeypatch.setenv("SPA_STORE_ARCHIVES", archives.container_name)
    monkeypatch.setenv("SPA_STORE_STATUS", status.container_name)
    try:
        yield CheckpointStore(archives, status)
    finally:
        await archives.delete_container()
        await status.delete_container()
        await service.close()


def _prove(folder: Path) -> bytes:
    """Dump stand-in, put and record through the close's own CLI steps."""
    epoch, generation = new_epoch(), new_epoch()
    archive = folder / "c.dump"
    archive.write_bytes(secrets.token_bytes(4096))
    manifest = folder / "m.json"
    manifest.write_text(json.dumps({
        "epoch": str(epoch), "generation": str(generation),
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(), "size": 4096,
        "created_at": datetime.now(UTC).isoformat(),
    }))  # fmt: skip
    resources = folder / "resources.txt"
    resources.write_text("/subscriptions/s/resourceGroups/g/providers/A/b/c\n")
    ids = ["--epoch", str(epoch), "--generation", str(generation), "--manifest", str(manifest)]
    assert checkpoint_store.main(["put", *ids, "--archive", str(archive)]) == 0
    stored = ["--stored", str(folder / "c.dump.stored.json"), "--resources", str(resources)]
    assert checkpoint_store.main(["record", *ids, *stored]) == 0
    return archive.read_bytes()


async def test_select_downloads_the_proved_archive_and_a_pin_selects_it_again(
    store: CheckpointStore, tmp_path: Path
) -> None:
    (tmp_path / "a").mkdir()
    data = await asyncio.to_thread(_prove, tmp_path / "a")
    out = tmp_path / "out"
    assert await asyncio.to_thread(select_proof.main, ["--out", str(out), "--archive"]) == 0
    assert (out / "archive.dump").read_bytes() == data
    pinned = tmp_path / "again"
    pin = ["--out", str(pinned), "--pin", str(out / "selection.json")]
    assert await asyncio.to_thread(select_proof.main, pin) == 0
    assert (pinned / "selection.json").read_text() == (out / "selection.json").read_text()
    assert not (pinned / "archive.dump").exists()  # verification needs only the manifest


async def test_an_archive_replaced_after_its_proof_is_never_selected(
    store: CheckpointStore, tmp_path: Path
) -> None:
    (tmp_path / "a").mkdir()
    await asyncio.to_thread(_prove, tmp_path / "a")
    blob = next(
        iter([b.name async for b in store.archives.list_blobs() if b.name.endswith(".dump")])
    )
    await store.archives.upload_blob(blob, b"x" * 4096, overwrite=True)
    out = ["--out", str(tmp_path / "out"), "--archive"]
    assert await asyncio.to_thread(select_proof.main, out) == 1


async def test_the_first_window_requires_nothing_proved(
    store: CheckpointStore, tmp_path: Path
) -> None:
    out = ["--out", str(tmp_path / "out"), "--first"]
    assert await asyncio.to_thread(select_proof.main, out) == 0
    (tmp_path / "a").mkdir()
    await asyncio.to_thread(_prove, tmp_path / "a")
    assert (
        await asyncio.to_thread(select_proof.main, ["--out", str(tmp_path / "o2"), "--first"]) == 1
    )
