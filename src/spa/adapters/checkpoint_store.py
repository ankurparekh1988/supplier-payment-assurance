"""Checkpoint archives and their deletion proofs, in Blob Storage, written once.

The close step stores the archive under ``<epoch>/<generation>.dump`` and its manifest
beside it, both create-only (``If-None-Match: *``), so an accepted copy is never
replaced. After the archive has been restored and verified, it records the **proof**:
``<epoch>.json`` in the status container, also create-only. The proof binds the epoch,
the generation, the identity of both the archive and its manifest (canonical name, ETag,
version id when versioning is on, size, and the SHA-256 of the bytes uploaded), the
checkpoint's creation time, and the window's resource inventory (the sorted resource ids
and their hash). Retention, and so the proof's expiry, runs from the checkpoint's
creation: verifying late never extends it.

:meth:`CheckpointStore.check_proof` is what the guarded destroy and the reaper run
immediately before deleting anything. It refuses a missing, unreadable, expired,
inconsistent or mismatched proof, a name other than the canonical one for its epoch and
generation, and an archive or manifest whose identity changed or that is gone. It reads
properties, never content: the hashes were taken at upload and the restore proved the
archive's.

Residual: Blob Data Contributor can still replace a blob outside these calls, and
``CanNotDelete`` doesn't protect blob data. A replacement changes the ETag, so it is
detected; the previous accepted archive is kept until the new one is verified; and
operators are trusted to use only these paths.

Run as ``python -m spa.adapters.checkpoint_store put|record|check``.
"""

import argparse
import asyncio
import hashlib
import json
import sys
from collections.abc import AsyncIterator, Iterable, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from azure.core.exceptions import AzureError, ResourceExistsError, ResourceNotFoundError
from azure.storage.blob import BlobProperties
from azure.storage.blob.aio import BlobServiceClient, ContainerClient

from spa.db.auth import DatabaseAuthMode, entra_credential
from spa.settings import StoreSettings

API_VERSION: Final = "2025-11-05"
RETENTION: Final = timedelta(days=35)
"""How long an archive is kept; a proof expires with its archive."""
CHUNK: Final = 1 << 20


class StoreConflictError(Exception):
    """The blob already exists; nothing was written."""


class ProofError(Exception):
    """There is no valid proof for this deletion; nothing may be deleted."""


@dataclass(frozen=True, slots=True)
class StoredArchive:
    """A blob as stored: the archive, or its manifest.

    Attributes:
        name (str): The blob name.
        etag (str): Its ETag.
        version_id (str | None): Its version id, where blob versioning is on.
        sha256 (str): SHA-256 over the bytes uploaded.
        size (int): Bytes.
    """

    name: str
    etag: str
    version_id: str | None
    sha256: str
    size: int


def inventory_hash(resource_ids: Iterable[str]) -> str:
    """Hash a window's resource inventory, independent of order and case.

    Args:
        resource_ids (Iterable[str]): ARM resource ids.

    Returns:
        str: SHA-256, hex.
    """
    canonical = "\n".join(sorted({r.strip().lower() for r in resource_ids}))
    return hashlib.sha256(canonical.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Proof:
    """What permits deleting a window's resources.

    Attributes:
        epoch (UUID): The window closed.
        generation (UUID): The checkpoint verified.
        archive (str): The archive's blob name.
        etag (str): Its ETag when proved.
        version_id (str | None): Its version id when proved, if any.
        sha256 (str): Its SHA-256, from the dump.
        size (int): Its size.
        manifest (str): The manifest's blob name.
        manifest_etag (str): Its ETag when proved.
        manifest_version_id (str | None): Its version id when proved, if any.
        manifest_sha256 (str): SHA-256 of the manifest bytes uploaded.
        manifest_size (int): Its size.
        resource_ids (tuple[str, ...]): The window's resources, sorted.
        inventory (str): Their hash.
        created_at (datetime): When the checkpoint was dumped (its manifest's time).
        verified_at (datetime): When the restore verification passed.
        expires_at (datetime): When the archive's retention ends: creation + retention.
    """

    epoch: UUID
    generation: UUID
    archive: str
    etag: str
    version_id: str | None
    sha256: str
    size: int
    manifest: str
    manifest_etag: str
    manifest_version_id: str | None
    manifest_sha256: str
    manifest_size: int
    resource_ids: tuple[str, ...]
    inventory: str
    created_at: datetime
    verified_at: datetime
    expires_at: datetime

    @classmethod
    def for_archive(
        cls,
        stored: StoredArchive,
        manifest: StoredArchive,
        *,
        epoch: UUID,
        generation: UUID,
        resource_ids: Sequence[str],
        created_at: datetime,
        verified_at: datetime,
    ) -> "Proof":
        """Build the proof for a verified archive and its manifest.

        Args:
            stored (StoredArchive): The archive.
            manifest (StoredArchive): Its manifest.
            epoch (UUID): The window.
            generation (UUID): The checkpoint.
            resource_ids (Sequence[str]): The window's resources.
            created_at (datetime): When the checkpoint was dumped.
            verified_at (datetime): When verification passed.

        Returns:
            Proof: The proof.
        """
        return cls(
            epoch=epoch,
            generation=generation,
            archive=stored.name,
            etag=stored.etag,
            version_id=stored.version_id,
            sha256=stored.sha256,
            size=stored.size,
            manifest=manifest.name,
            manifest_etag=manifest.etag,
            manifest_version_id=manifest.version_id,
            manifest_sha256=manifest.sha256,
            manifest_size=manifest.size,
            resource_ids=tuple(sorted(resource_ids)),
            inventory=inventory_hash(resource_ids),
            created_at=created_at,
            verified_at=verified_at,
            expires_at=created_at + RETENTION,
        )

    def to_json(self) -> str:
        """Serialize.

        Returns:
            str: Canonical JSON.
        """
        data = asdict(self)
        data.update(
            epoch=str(self.epoch),
            generation=str(self.generation),
            resource_ids=list(self.resource_ids),
            created_at=self.created_at.isoformat(),
            verified_at=self.verified_at.isoformat(),
            expires_at=self.expires_at.isoformat(),
        )
        return json.dumps(data, sort_keys=True, indent=2)

    @classmethod
    def from_json(cls, raw: bytes) -> "Proof":
        """Parse.

        Args:
            raw (bytes): The JSON.

        Returns:
            Proof: The proof.

        Raises:
            ProofError: If it can't be read as a proof.
        """
        try:
            data: dict[str, Any] = json.loads(raw)
            proof = cls(
                epoch=UUID(data["epoch"]),
                generation=UUID(data["generation"]),
                archive=str(data["archive"]),
                etag=str(data["etag"]),
                version_id=_optional(data["version_id"]),
                sha256=str(data["sha256"]),
                size=int(data["size"]),
                manifest=str(data["manifest"]),
                manifest_etag=str(data["manifest_etag"]),
                manifest_version_id=_optional(data["manifest_version_id"]),
                manifest_sha256=str(data["manifest_sha256"]),
                manifest_size=int(data["manifest_size"]),
                resource_ids=tuple(str(r) for r in data["resource_ids"]),
                inventory=str(data["inventory"]),
                created_at=_aware(data["created_at"]),
                verified_at=_aware(data["verified_at"]),
                expires_at=_aware(data["expires_at"]),
            )
        except (KeyError, TypeError, ValueError):
            raise ProofError("unreadable proof") from None
        return proof

    def check_consistent(self, now: datetime) -> None:
        """Refuse a proof whose own fields don't agree.

        Args:
            now (datetime): The current time.

        Raises:
            ProofError: Naming the inconsistency.
        """
        if (self.archive, self.manifest) != (
            _archive_name(self.epoch, self.generation),
            _manifest_name(self.epoch, self.generation),
        ):
            raise ProofError("the proof names a blob other than its canonical checkpoint")
        if self.verified_at > now or self.created_at > now:
            raise ProofError("the proof is dated in the future")
        if self.created_at > self.verified_at:
            raise ProofError("the checkpoint must be created before it is verified")
        if self.expires_at != self.created_at + RETENTION:
            raise ProofError("the proof's expiry isn't the checkpoint's retention")


def _optional(value: object) -> str | None:
    if value is not None and not isinstance(value, str):
        raise TypeError("expected a string or null")
    return value


def _aware(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise ValueError("a proof's times carry their offset")
    return parsed


def _archive_name(epoch: UUID, generation: UUID) -> str:
    return f"{epoch}/{generation}.dump"


def _manifest_name(epoch: UUID, generation: UUID) -> str:
    return f"{epoch}/{generation}.manifest.json"


def _sha256(path: Path) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class CheckpointStore:
    """The archive and status containers."""

    def __init__(self, archives: ContainerClient, status: ContainerClient) -> None:
        """Keep the containers.

        Args:
            archives (ContainerClient): ``window-checkpoints``.
            status (ContainerClient): ``checkpoint-status``.
        """
        self.archives = archives
        self.status = status

    async def put_archive(
        self, epoch: UUID, generation: UUID, path: Path, expected_sha256: str
    ) -> StoredArchive:
        """Upload a new archive; an existing name is refused.

        Args:
            epoch (UUID): The window.
            generation (UUID): The checkpoint.
            path (Path): The archive file.
            expected_sha256 (str): The manifest's hash; checked before anything is sent,
                because a create-only blob can't be corrected afterwards.

        Returns:
            StoredArchive: What was stored.

        Raises:
            ProofError: If the file isn't the archive the manifest describes.
            StoreConflictError: If that archive already exists.
        """
        name = _archive_name(epoch, generation)
        sha256, size = await asyncio.to_thread(_sha256, path)
        if sha256 != expected_sha256:
            raise ProofError("the archive doesn't match its manifest; nothing uploaded")
        with path.open("rb") as handle:
            try:
                blob = self.archives.get_blob_client(name)
                result = await blob.upload_blob(handle, overwrite=False)
            except ResourceExistsError:
                raise StoreConflictError(f"{name} already exists") from None
        return StoredArchive(name, str(result["etag"]), result.get("version_id"), sha256, size)

    async def put_manifest(self, epoch: UUID, generation: UUID, manifest: bytes) -> StoredArchive:
        """Upload the archive's manifest beside it, create-only.

        Args:
            epoch (UUID): The window.
            generation (UUID): The checkpoint.
            manifest (bytes): The manifest file's bytes, exactly.

        Returns:
            StoredArchive: What was stored.

        Raises:
            StoreConflictError: If it already exists.
        """
        name = _manifest_name(epoch, generation)
        try:
            blob = self.archives.get_blob_client(name)
            result = await blob.upload_blob(manifest, overwrite=False)
        except ResourceExistsError:
            raise StoreConflictError(f"{name} already exists") from None
        sha256 = hashlib.sha256(manifest).hexdigest()
        return StoredArchive(
            name, str(result["etag"]), result.get("version_id"), sha256, len(manifest)
        )

    async def archive_properties(self, name: str) -> BlobProperties:
        """Read an archive's properties, not its content.

        Args:
            name (str): The blob name.

        Returns:
            BlobProperties: The properties.
        """
        return await self.archives.get_blob_client(name).get_blob_properties()

    async def record_proof(self, proof: Proof) -> None:
        """Record the window's proof, once.

        Args:
            proof (Proof): The proof.

        Raises:
            StoreConflictError: If a proof for that epoch exists.
        """
        name = f"{proof.epoch}.json"
        try:
            await self.status.upload_blob(name, proof.to_json().encode(), overwrite=False)
        except ResourceExistsError:
            raise StoreConflictError(f"{name} already exists") from None

    async def check_proof(
        self, epoch: UUID, inventory: str, *, now: datetime | None = None
    ) -> Proof:
        """Check, immediately before deleting, that this window may be deleted.

        Args:
            epoch (UUID): The window whose resources would be deleted (its RG tag).
            inventory (str): The hash of the resources that would be deleted.
            now (datetime | None): The time to judge expiry at; now by default.

        Returns:
            Proof: The proof, when every check holds.

        Raises:
            ProofError: Naming what failed. Unknown means no.
        """
        try:
            raw = await (await self.status.download_blob(f"{epoch}.json")).readall()
        except ResourceNotFoundError:
            raise ProofError(f"no proof for epoch {epoch}") from None
        except AzureError as exc:
            raise ProofError(f"proof unreadable ({type(exc).__name__})") from None
        proof = Proof.from_json(raw)
        current = now or datetime.now(UTC)
        if proof.epoch != epoch:
            raise ProofError("the proof is for another epoch")
        proof.check_consistent(current)
        if proof.inventory != inventory or inventory_hash(proof.resource_ids) != inventory:
            raise ProofError("the resource inventory differs from the proof")
        if current >= proof.expires_at:
            raise ProofError("the proof has expired with its archive")
        archive = StoredArchive(proof.archive, proof.etag, proof.version_id, "", proof.size)
        await self._unchanged(archive, "archive")
        manifest = StoredArchive(
            proof.manifest, proof.manifest_etag, proof.manifest_version_id, "", proof.manifest_size
        )
        await self._unchanged(manifest, "manifest")
        return proof

    async def _unchanged(self, stored: StoredArchive, what: str) -> None:
        # Properties only: the content hashes were taken at upload.
        try:
            properties = await self.archive_properties(stored.name)
        except ResourceNotFoundError:
            raise ProofError(f"{what} missing") from None
        except AzureError as exc:
            raise ProofError(f"{what} unreadable ({type(exc).__name__})") from None
        version = getattr(properties, "version_id", None)
        if (
            str(properties.etag) != stored.etag
            or properties.size != stored.size
            or (stored.version_id is not None and version != stored.version_id)
        ):
            raise ProofError(f"{what} changed since it was stored")


@asynccontextmanager
async def open_store(settings: StoreSettings) -> AsyncIterator[CheckpointStore]:
    """Provide the store from settings: Entra in Azure, the emulator locally.

    Args:
        settings (StoreSettings): Validated settings.

    Yields:
        CheckpointStore: The store; its client and credential close on exit.
    """
    options: dict[str, Any] = {"api_version": API_VERSION, "retry_total": 2}
    credential = None
    if settings.connection is not None:
        service = BlobServiceClient.from_connection_string(
            settings.connection.get_secret_value(), **options
        )
    else:
        credential = entra_credential(
            DatabaseAuthMode(settings.auth), settings.azure_client_id, settings.azure_tenant_id
        )
        service = BlobServiceClient(str(settings.account_url), credential=credential, **options)
    try:
        async with service:
            yield CheckpointStore(
                service.get_container_client(settings.archives),
                service.get_container_client(settings.status),
            )
    finally:
        if credential is not None:
            await credential.close()


def _resources(path: Path) -> list[str]:
    return [line.strip() for line in path.read_text().splitlines() if line.strip()]


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m spa.adapters.checkpoint_store")
    steps = parser.add_subparsers(dest="step", required=True)
    put = steps.add_parser("put")
    record = steps.add_parser("record")
    for step in (put, record):
        step.add_argument("--epoch", type=UUID, required=True)
        step.add_argument("--generation", type=UUID, required=True)
        step.add_argument("--manifest", type=Path, required=True)
    put.add_argument("--archive", type=Path, required=True)
    record.add_argument("--stored", type=Path, required=True, help="what put wrote")
    record.add_argument("--resources", type=Path, required=True)
    record.add_argument(
        "--verified-at", type=_aware, help="when verification passed (default: now)"
    )
    check = steps.add_parser("check")
    check.add_argument("--epoch", type=UUID, required=True)
    check.add_argument("--resources", type=Path, required=True)
    return parser.parse_args(argv)


async def _step(args: argparse.Namespace, store: CheckpointStore) -> str:
    if args.step == "check":
        resources = await asyncio.to_thread(_resources, args.resources)
        proof = await store.check_proof(args.epoch, inventory_hash(resources))
        return f"proof holds: epoch {proof.epoch} generation {proof.generation}"
    raw_manifest = await asyncio.to_thread(args.manifest.read_bytes)
    manifest = json.loads(raw_manifest)
    if manifest.get("epoch") != str(args.epoch) or manifest.get("generation") != str(
        args.generation
    ):
        raise ProofError("the manifest is for another checkpoint")
    if args.step == "put":
        stored = await store.put_archive(
            args.epoch, args.generation, args.archive, str(manifest["sha256"])
        )
        # The manifest file's own bytes, so its hash is the local file's.
        stored_manifest = await store.put_manifest(args.epoch, args.generation, raw_manifest)
        # What was uploaded, for record: the proof binds these blobs and no others.
        written = args.archive.with_name(args.archive.name + ".stored.json")
        uploaded = {"archive": asdict(stored), "manifest": asdict(stored_manifest)}
        await asyncio.to_thread(_write_new, written, json.dumps(uploaded))
        return f"stored {stored.name} ({stored.size} bytes) and its manifest"
    # record: after restore verification, and only for the very blobs put uploaded.
    uploaded = json.loads(await asyncio.to_thread(args.stored.read_text))
    stored = StoredArchive(**uploaded["archive"])
    stored_manifest = StoredArchive(**uploaded["manifest"])
    if stored.name != _archive_name(args.epoch, args.generation) or (
        stored.sha256,
        stored.size,
    ) != (manifest["sha256"], manifest["size"]):
        raise ProofError("the stored archive isn't the one the manifest describes")
    if stored_manifest.name != _manifest_name(args.epoch, args.generation) or (
        stored_manifest.sha256 != hashlib.sha256(raw_manifest).hexdigest()
    ):
        raise ProofError("the stored manifest isn't this manifest")
    await store._unchanged(stored, "archive")
    await store._unchanged(stored_manifest, "manifest")
    resources = await asyncio.to_thread(_resources, args.resources)
    if not resources:
        raise ProofError("an empty resource inventory proves nothing")
    proof = Proof.for_archive(
        stored,
        stored_manifest,
        epoch=args.epoch,
        generation=args.generation,
        resource_ids=resources,
        created_at=_aware(manifest["created_at"]),
        verified_at=args.verified_at or datetime.now(UTC),
    )
    # Recorded after the cut, so it carries verification's own time, which must be in order.
    proof.check_consistent(datetime.now(UTC))
    await store.record_proof(proof)
    return f"proof recorded for epoch {proof.epoch}, {len(resources)} resource(s)"


def _write_new(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8") as handle:
        handle.write(content)


async def _run(args: argparse.Namespace) -> str:
    async with open_store(StoreSettings()) as store:
        return await _step(args, store)


def main(argv: list[str] | None = None) -> int:
    """Run one step.

    Args:
        argv (list[str] | None): The step and its arguments; defaults to the process's.

    Returns:
        int: 0 when it held; 1 when refused (no deletion may follow); 2 on bad arguments.
    """
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        print(asyncio.run(_run(args)))
    except (ProofError, StoreConflictError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    except AzureError as exc:
        print(f"refused: storage unavailable ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
