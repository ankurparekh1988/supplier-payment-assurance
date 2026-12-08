"""Choose the proved checkpoint a window restores, check it, and download it.

Usage: python -m scripts.window.select_proof --out DIR [--first | --pin source.json]
       [--archive]

Every proof in ``checkpoint-status`` is read and checked; one that can't be read stops the
choice rather than falling back to an older one. The newest by its own creation time is
chosen (or, with ``--pin``, exactly the proof a window already recorded, byte for byte),
it must be unexpired, and its archive and manifest must be the blobs it bound. The manifest
is always downloaded and hashed; the archive only with ``--archive``, for the restore
itself. ``--first`` asserts that nothing was ever proved. Writes ``selection.json`` (and
``proof.json``, ``manifest.json``, ``archive.dump``) into DIR and prints the selection.
Exit 1 when refused. Reads with the ``SPA_STORE_*`` settings.
"""

import argparse
import asyncio
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from azure.core import MatchConditions
from azure.core.exceptions import AzureError

from spa.adapters.checkpoint_store import (
    CheckpointStore,
    Proof,
    ProofError,
    StoredArchive,
    open_store,
)
from spa.settings import StoreSettings

_NAME = re.compile(r"^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\.json$")


@dataclass(frozen=True, slots=True)
class Selection:
    """The chosen proof.

    Attributes:
        proof (Proof): The proof.
        proof_sha256 (str): SHA-256 of the proof blob's bytes, to pin it.
    """

    proof: Proof
    proof_sha256: str

    def record(self) -> dict[str, Any]:
        """What a window records to pin this source.

        Returns:
            dict[str, Any]: The source record.
        """
        return {
            "source": "restored",
            "epoch": str(self.proof.epoch),
            "generation": str(self.proof.generation),
            "proof_sha256": self.proof_sha256,
            "manifest_sha256": self.proof.manifest_sha256,
            "sha256": self.proof.sha256,
            "created_at": self.proof.created_at.isoformat(),
            "expires_at": self.proof.expires_at.isoformat(),
        }


def choose(
    blobs: dict[str, bytes],
    now: datetime,
    *,
    pin: dict[str, Any] | None = None,
    first: bool = False,
) -> Selection | None:
    """Choose from every proof, or refuse.

    Args:
        blobs (dict[str, bytes]): Every blob in ``checkpoint-status``, by name.
        now (datetime): The current time.
        pin (dict[str, Any] | None): A recorded source to select again exactly.
        first (bool): The first window: nothing may have been proved.

    Returns:
        Selection | None: The proof; None for the first window.

    Raises:
        ProofError: Naming why nothing may be restored.
    """
    if first:
        if blobs:
            raise ProofError(f"{len(blobs)} proof(s) exist: this isn't the first window")
        return None
    if not blobs:
        raise ProofError("nothing was ever proved, and this wasn't dispatched as the first window")
    proofs: list[Selection] = []
    for name, raw in sorted(blobs.items()):
        match = _NAME.match(name)
        if match is None:
            raise ProofError(f"unexpected blob in checkpoint-status: {name}")
        proof = Proof.from_json(raw)
        if str(proof.epoch) != match.group(1):
            raise ProofError(f"{name} holds the proof of epoch {proof.epoch}")
        proof.check_consistent(now)
        proofs.append(Selection(proof, hashlib.sha256(raw).hexdigest()))
    if pin is not None:
        chosen = [
            s
            for s in proofs
            if (str(s.proof.epoch), str(s.proof.generation), s.proof_sha256)
            == (pin.get("epoch"), pin.get("generation"), pin.get("proof_sha256"))
        ]
        if not chosen:
            raise ProofError("the pinned proof is gone or changed")
        selection = chosen[0]
    else:
        newest = max(s.proof.created_at for s in proofs)
        chosen = [s for s in proofs if s.proof.created_at == newest]
        if len(chosen) != 1:
            raise ProofError("two proofs share the newest creation time")
        selection = chosen[0]
    if now >= selection.proof.expires_at:
        raise ProofError("the checkpoint has expired with its retention; it can't be restored")
    return selection


async def _all_proofs(store: CheckpointStore) -> dict[str, bytes]:
    names = [blob.name async for blob in store.status.list_blobs()]
    return {name: await (await store.status.download_blob(name)).readall() for name in names}


async def _download(store: CheckpointStore, stored: StoredArchive, target: Path) -> None:
    digest, size = hashlib.sha256(), 0
    # The very version the proof bound: a changed blob fails the download itself.
    downloader = await store.archives.download_blob(
        stored.name, etag=stored.etag, match_condition=MatchConditions.IfNotModified
    )
    with target.open("xb") as handle:
        async for chunk in downloader.chunks():
            digest.update(chunk)
            size += len(chunk)
            handle.write(chunk)
    if (digest.hexdigest(), size) != (stored.sha256, stored.size):
        raise ProofError(f"{stored.name} isn't the blob its proof bound")


async def _select(args: argparse.Namespace) -> str:
    pin = json.loads(args.pin.read_text(encoding="utf-8")) if args.pin else None
    if pin is not None and pin.get("source") == "first":
        args.first, pin = True, None
    async with open_store(StoreSettings()) as store:
        selection = choose(await _all_proofs(store), datetime.now(UTC), pin=pin, first=args.first)
        if selection is None:
            record: dict[str, Any] = {"source": "first"}
        else:
            proof = selection.proof
            archive = StoredArchive(
                proof.archive, proof.etag, proof.version_id, proof.sha256, proof.size
            )
            manifest = StoredArchive(
                proof.manifest, proof.manifest_etag, proof.manifest_version_id,
                proof.manifest_sha256, proof.manifest_size,
            )  # fmt: skip
            await store._unchanged(archive, "archive")
            await store._unchanged(manifest, "manifest")
            await _download(store, manifest, args.out / "manifest.json")
            if args.archive:
                await _download(store, archive, args.out / "archive.dump")
            (args.out / "proof.json").write_text(proof.to_json(), encoding="utf-8")
            record = selection.record()
    text = json.dumps(record, sort_keys=True)
    (args.out / "selection.json").write_text(text, encoding="utf-8")
    return text


def main(argv: list[str] | None = None) -> int:
    """Select and download.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 with the selection printed; 1 when refused.
    """
    parser = argparse.ArgumentParser(prog="select_proof")
    parser.add_argument("--out", type=Path, required=True)
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--first", action="store_true")
    which.add_argument("--pin", type=Path)
    parser.add_argument("--archive", action="store_true")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    args.out.mkdir(parents=True, exist_ok=True)
    try:
        print(asyncio.run(_select(args)))
    except ProofError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except AzureError as exc:
        print(f"refused: storage unavailable ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
