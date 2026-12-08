"""The window checkpoint: a full logical backup, its manifest, restore, and verification.

**Dump** (``spa_checkpoint``, only while the window is ``CLOSED`` in the epoch named):
``pg_dump --format=custom`` of both application schemas, run inside a snapshot this
module exports, so the manifest's per-table counts (every tenant: the role bypasses
row-level security) and catalog fingerprint describe exactly what was dumped. Nothing
passes ``--enable-row-security``: a dump by any role that RLS would filter fails, and is
never written as a partial archive. The archive is written to a new file only; an
existing one is never replaced.

**Restore** (the administrator, into an empty database): the archive's SHA-256 and the
key fingerprints are checked first. Provisioning (hosted: it never unfences, and refuses
while a runtime login can log in) creates the schemas, owned by the migrator. The
administrator gets ``SET`` (never ``INHERIT``) on the actual object owners for the
restore only; objects, data and post-data load as ``spa_migrator``, each function owner
restores the grants it made, and the temporary schema rights the owners need while that
happens are revoked and the archive's schema grants re-applied. Data loads before
post-data (constraints, triggers, row-level security), so no trigger is disabled. The
memberships are revoked whatever happens, over a fresh connection; if even that fails
the restore says so, and the window can't open until an operator removes them.

**Verify** (``spa_checkpoint``, the same identity check as the dump): the schema head,
every table's exact row count, forced RLS on every tenant table, and the catalog
fingerprint (owners, grants, column grants, default privileges, policies, triggers,
function bodies and security) against the manifest.

PostgreSQL client tools are invoked through :class:`PgTools`; in Azure they are the
runner's PostgreSQL 16 client. Logs and errors name steps, tables and counts only.
"""

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from sqlalchemy import URL, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db.auth import DatabaseTarget, TokenPassword, database_target
from spa.db.provision import ProvisionError, provision
from spa.db.roles import FUNCTION_OWNERS, SCHEMAS
from spa.settings import CheckpointSettings, KeySettings, ProvisionSettings

MIGRATOR = "spa_migrator"
OWNERS = (MIGRATOR, *FUNCTION_OWNERS)
"""Every role that owns something in the application schemas."""
KEY_LABEL = b"spa.checkpoint.key-fingerprint.v1"
CHUNK = 1 << 20
MANIFEST_VERSION = 1

# A list of grantee:privilege pairs, sorted, for one ACL (PUBLIC named as such).
_ACL = (
    "coalesce((SELECT string_agg(v, ',' ORDER BY v COLLATE \"C\") "
    "FROM (SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END "
    "|| ':' || a.privilege_type || ':' "
    "|| a.is_grantable::text AS v FROM aclexplode({acl}) AS a) AS q), '')"
)
_CATALOG = text(
    f"""
    SELECT x FROM (
      SELECT 'rel ' || n.nspname || '.' || c.relname || ' ' || c.relkind::text || ' '
             || pg_get_userbyid(c.relowner) || ' rls=' || c.relrowsecurity::text
             || c.relforcerowsecurity::text || ' acl=' || {_ACL.format(acl="c.relacl")} AS x
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
      UNION ALL
      SELECT 'col ' || c.oid::regclass::text || '.' || att.attname || ' '
             || {_ACL.format(acl="att.attacl")}
        FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = ANY(:s) AND att.attacl IS NOT NULL
      UNION ALL
      SELECT 'fn ' || p.oid::regprocedure::text || ' ' || pg_get_userbyid(p.proowner)
             || ' definer=' || p.prosecdef::text || ' config=' || coalesce(p.proconfig::text, '')
             || ' body=' || md5(pg_get_functiondef(p.oid)) || ' acl='
             || {_ACL.format(acl="coalesce(p.proacl, acldefault('f', p.proowner))")}
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = ANY(:s) AND p.prokind IN ('f', 'p')
      UNION ALL
      SELECT 'schema ' || n.nspname || ' ' || pg_get_userbyid(n.nspowner) || ' acl='
             || {_ACL.format(acl="n.nspacl")}
        FROM pg_namespace n WHERE n.nspname = ANY(:s)
      UNION ALL
      SELECT 'default ' || pg_get_userbyid(d.defaclrole) || ' '
             || coalesce(d.defaclnamespace::regnamespace::text, '-') || ' '
             || d.defaclobjtype::text || ' ' || {_ACL.format(acl="d.defaclacl")}
        FROM pg_default_acl d
      UNION ALL
      SELECT 'policy ' || pol.polrelid::regclass::text || ' ' || pol.polname || ' '
             || pol.polcmd::text || ' ' || pol.polpermissive::text || ' '
             || coalesce(pg_get_expr(pol.polqual, pol.polrelid), '') || ' '
             || coalesce(pg_get_expr(pol.polwithcheck, pol.polrelid), '') || ' '
             || coalesce((SELECT string_agg(v, ',' ORDER BY v COLLATE "C")
                 FROM (SELECT CASE r WHEN 0 THEN 'PUBLIC' ELSE r::regrole::text END AS v
                 FROM unnest(pol.polroles) AS r)
                 AS q), '')
        FROM pg_policy pol JOIN pg_class c ON c.oid = pol.polrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = ANY(:s)
      UNION ALL
      SELECT 'trigger ' || t.tgrelid::regclass::text || ' ' || t.tgname || ' '
             || t.tgenabled::text || ' ' || md5(pg_get_triggerdef(t.oid))
        FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = ANY(:s) AND NOT t.tgisinternal
      UNION ALL
      SELECT 'constraint ' || con.conrelid::regclass::text || ' ' || con.conname || ' '
             || md5(pg_get_constraintdef(con.oid))
        FROM pg_constraint con JOIN pg_namespace n ON n.oid = con.connamespace
       WHERE n.nspname = ANY(:s)
    ) AS catalog ORDER BY 1
    """  # noqa: S608 - module constants only
)
_TABLES = text(
    "SELECT n.nspname, c.relname, EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid "
    "AND a.attname = 'tenant_id' AND NOT a.attisdropped) AS tenant, "
    "c.relrowsecurity AND c.relforcerowsecurity AS forced "
    "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p') ORDER BY 1, 2"
)
_HEAD = text("SELECT version_num FROM spa.alembic_version")
_OUTBOX_STATUS = text("SELECT status, count(*) FROM spa.outbox GROUP BY status")
_LEASED = text("SELECT count(*) FROM spa.outbox WHERE lease_owner IS NOT NULL")
_WINDOW = text("SELECT state, epoch FROM spa.window_state")
_IDENTITY = text(
    "SELECT current_user, r.rolbypassrls, r.rolsuper FROM pg_roles r WHERE r.rolname = current_user"
)
_OBJECTS = text(
    "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ANY(:s)"
)


_SCHEMA_RIGHTS = (
    f"GRANT CREATE, USAGE ON SCHEMA {', '.join(SCHEMAS)} TO {', '.join(FUNCTION_OWNERS)}"
)
_SCHEMA_RIGHTS_BACK = (
    f"REVOKE CREATE, USAGE ON SCHEMA {', '.join(SCHEMAS)} FROM {', '.join(FUNCTION_OWNERS)}"
)


class CheckpointError(Exception):
    """A dump, restore or verification didn't hold; nothing is accepted."""


@dataclass(frozen=True, slots=True)
class PgTools:
    """How the PostgreSQL client tools are run.

    Attributes:
        prefix (tuple[str, ...]): Prepended to every command (tests run the tools in the
            database container). Empty in Azure, where the runner has them.
        address (tuple[str, int] | None): The host and port the tools connect to, when
            they see the server at a different address than this process.
    """

    prefix: tuple[str, ...] = ()
    address: tuple[str, int] | None = None


@dataclass(frozen=True, slots=True)
class Manifest:
    """What a checkpoint holds, written next to the archive.

    Attributes:
        epoch (str): The window that was closed.
        generation (str): This checkpoint's unique id.
        created_at (str): When the dump finished (UTC, ISO 8601).
        schema_head (str): The migration head.
        sha256 (str): The archive's SHA-256, over its bytes as written.
        size (int): The archive's size in bytes.
        counts (dict[str, int]): Every table's row count, every tenant.
        catalog (str): SHA-256 over the security-relevant catalog.
        invariants (dict[str, int]): Outbox rows by status, and leased rows.
        tool (str): The ``pg_dump`` that wrote the archive.
        keys (dict[str, str]): Key fingerprints, never the keys.
        version (int): The manifest format.
    """

    epoch: str
    generation: str
    created_at: str
    schema_head: str
    sha256: str
    size: int
    counts: dict[str, int]
    catalog: str
    invariants: dict[str, int] = field(default_factory=dict)
    tool: str = ""
    keys: dict[str, str] = field(default_factory=dict)
    version: int = MANIFEST_VERSION

    def to_json(self) -> str:
        """Serialize.

        Returns:
            str: Canonical JSON (sorted keys).
        """
        return json.dumps(asdict(self), sort_keys=True, indent=2)

    @classmethod
    def from_json(cls, raw: str) -> "Manifest":
        """Parse.

        Args:
            raw (str): The JSON.

        Returns:
            Manifest: The manifest.

        Raises:
            CheckpointError: If it isn't a manifest this code understands.
        """
        try:
            data = json.loads(raw)
            if data.get("version") != MANIFEST_VERSION:
                raise CheckpointError("unsupported manifest version")
            return cls(**data)
        except (TypeError, ValueError):
            raise CheckpointError("unreadable manifest") from None


def key_fingerprints(keys: Mapping[str, bytes]) -> dict[str, str]:
    """Fingerprint each key: HMAC-SHA256 of a fixed label, so the key never appears.

    Args:
        keys (Mapping[str, bytes]): Key name to key.

    Returns:
        dict[str, str]: Key name to its fingerprint.
    """
    return {
        name: hmac.new(key, KEY_LABEL, hashlib.sha256).hexdigest() for name, key in keys.items()
    }


async def catalog_fingerprint(connection: AsyncConnection) -> str:
    """Hash the security-relevant catalog of the application schemas.

    Args:
        connection (AsyncConnection): Any role; the catalog is readable.

    Returns:
        str: SHA-256, hex.
    """
    # Pinned, so every name is printed schema-qualified whatever the session's path, and
    # sorted here by code point rather than by the database's collation.
    await connection.execute(text("SELECT set_config('search_path', 'pg_catalog', true)"))
    rows = (await connection.execute(_CATALOG, {"s": list(SCHEMAS)})).scalars().all()
    return hashlib.sha256("\n".join(sorted(rows)).encode()).hexdigest()


async def invariants(connection: AsyncConnection) -> dict[str, int]:
    """Count the state a restore must carry over exactly: outbox rows by status, leases.

    Args:
        connection (AsyncConnection): As ``spa_checkpoint``, which sees every tenant.

    Returns:
        dict[str, int]: ``outbox.<status>`` and ``outbox.leased`` counts.
    """
    found = {f"outbox.{s}": int(n) for s, n in await connection.execute(_OUTBOX_STATUS)}
    found["outbox.leased"] = int(await connection.scalar(_LEASED) or 0)
    return found


async def table_counts(connection: AsyncConnection) -> dict[str, int]:
    """Count every application table's rows.

    Args:
        connection (AsyncConnection): As ``spa_checkpoint``, which sees every tenant.

    Returns:
        dict[str, int]: ``schema.table`` to its row count.
    """
    counts: dict[str, int] = {}
    for row in (await connection.execute(_TABLES, {"s": list(SCHEMAS)})).all():
        name = f"{row.nspname}.{row.relname}"
        # Names come from the catalog, quoted by the server.
        quoted = await connection.scalar(
            text("SELECT format('%I.%I', CAST(:n AS text), CAST(:r AS text))"),
            {"n": row.nspname, "r": row.relname},
        )
        counts[name] = int(await connection.scalar(text(f"SELECT count(*) FROM {quoted}")))  # noqa: S608
    return counts


async def _tool_env(target: DatabaseTarget) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "SPA_"))}
    password = target.connect_args.get("password")
    if isinstance(password, TokenPassword):
        env["PGPASSWORD"] = await password()
        # libpq's own check: the chain and host name, against the system trust store.
        env["PGSSLMODE"] = "verify-full"
        env["PGSSLROOTCERT"] = "system"
    elif target.url.password is not None:
        env["PGPASSWORD"] = target.url.password
    return env


def _connection_args(url: URL, tools: PgTools, database: str | None = None) -> list[str]:
    host, port = tools.address or (url.host or "", url.port or 5432)
    return [
        f"--host={host}",
        f"--port={port}",
        f"--username={url.username}",
        f"--dbname={database or url.database}",
        "--no-password",
    ]


async def dump(
    target: DatabaseTarget,
    out: Path,
    epoch: UUID,
    generation: UUID,
    keys: Mapping[str, bytes],
    tools: PgTools,
) -> Manifest:
    """Write the checkpoint archive and return its manifest.

    Args:
        target (DatabaseTarget): ``spa_checkpoint``'s connection target.
        out (Path): A new file for the archive; an existing one is refused.
        epoch (UUID): The window being closed; the state must be CLOSED in it.
        generation (UUID): This checkpoint's id.
        keys (Mapping[str, bytes]): The keys to fingerprint.
        tools (PgTools): How to run ``pg_dump``.

    Returns:
        Manifest: The manifest (not yet written anywhere).

    Raises:
        CheckpointError: If any check or the dump fails. A partly written file is
            removed.
    """
    engine = create_async_engine(
        target.url,
        connect_args=dict(target.connect_args),
        poolclass=NullPool,
        isolation_level="REPEATABLE READ",
    )
    try:
        async with engine.connect() as connection:
            await _require_checkpoint_role(connection, "dump")
            state, current = (await connection.execute(_WINDOW)).one()
            if state != "CLOSED" or current != epoch:
                raise CheckpointError(f"the window must be CLOSED in epoch {epoch}")
            snapshot = await connection.scalar(text("SELECT pg_export_snapshot()"))
            head = str(await connection.scalar(_HEAD))
            counts = await table_counts(connection)
            held = await invariants(connection)
            catalog = await catalog_fingerprint(connection)
            tool = await _tool_version(tools)
            # The snapshot stays exported while this transaction is open: pg_dump reads it.
            sha256, size = await _run_dump(target, out, str(snapshot), tools)
            await connection.rollback()
    finally:
        await engine.dispose()
    return Manifest(
        epoch=str(epoch),
        generation=str(generation),
        created_at=datetime.now(UTC).isoformat(),
        schema_head=head,
        sha256=sha256,
        size=size,
        counts=counts,
        catalog=catalog,
        invariants=held,
        tool=tool,
        keys=key_fingerprints(keys),
    )


async def _require_checkpoint_role(connection: AsyncConnection, step: str) -> None:
    role, bypass, superuser = (await connection.execute(_IDENTITY)).one()
    if role != "spa_checkpoint" or not bypass or superuser:
        raise CheckpointError(f"the {step} must run as spa_checkpoint")


async def _tool_version(tools: PgTools) -> str:
    process = await asyncio.create_subprocess_exec(
        *tools.prefix, "pg_dump", "--version", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    )
    out, _ = await process.communicate()
    return out.decode("utf-8", "replace").strip()[:100]


async def _run_dump(
    target: DatabaseTarget, out: Path, snapshot: str | None, tools: PgTools
) -> tuple[str, int]:
    command = [
        *tools.prefix,
        "pg_dump",
        "--format=custom",
        *(f"--schema={schema}" for schema in SCHEMAS),
        *([f"--snapshot={snapshot}"] if snapshot else []),
        *_connection_args(target.url, tools),
    ]
    env = await _tool_env(target)
    try:
        handle = await asyncio.to_thread(out.open, "xb")  # create-only
    except FileExistsError:
        raise CheckpointError("the archive file already exists") from None
    digest, size = hashlib.sha256(), 0
    process = await asyncio.create_subprocess_exec(
        *command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env
    )
    assert process.stdout is not None and process.stderr is not None  # noqa: S101 - piped
    # Read alongside stdout, so a chatty stderr can't fill its pipe and stall the dump.
    errors = asyncio.create_task(process.stderr.read())
    try:
        while chunk := await process.stdout.read(CHUNK):
            digest.update(chunk)
            size += len(chunk)
            await asyncio.to_thread(handle.write, chunk)
        await process.wait()
    except BaseException:
        # Cancelled or failed mid-stream: no process left running, no partial archive.
        if process.returncode is None:
            process.kill()
            await process.wait()
        await asyncio.to_thread(handle.close)
        await asyncio.to_thread(out.unlink, True)
        errors.cancel()
        raise
    await asyncio.to_thread(handle.close)
    stderr = await errors
    if process.returncode != 0 or size == 0:
        await asyncio.to_thread(out.unlink, True)
        raise CheckpointError(f"pg_dump failed: {_first_error(stderr)}")
    return digest.hexdigest(), size


_QUOTED = re.compile(r'"[^"]*"|\([^)]*\)=\([^)]*\)')


def _first_error(stderr: bytes) -> str:
    # The first error line only, with quoted values and key=value details blanked: a
    # restore's COPY error can quote row data, which must never reach a log.
    for line in stderr.decode("utf-8", "replace").splitlines():
        if "error" in line.lower():
            return _QUOTED.sub("<value>", line.strip())[:300]
    return "no message"


def archive_sha256(path: Path) -> str:
    """Hash an archive file.

    Args:
        path (Path): The file.

    Returns:
        str: SHA-256, hex.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


async def _run(command: Sequence[str], env: Mapping[str, str], archive: Path | None) -> bytes:
    # The archive, when given, is streamed from its file, never held in memory.
    with archive.open("rb") if archive else contextlib.nullcontext() as source:
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=subprocess.DEVNULL if source is None else source,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(env),
        )
        try:
            out, errors = await process.communicate()
        except BaseException:
            # A cancelled or failed step leaves no tool running behind it.
            if process.returncode is None:
                process.kill()
                await process.wait()
            raise
    if process.returncode != 0:
        raise CheckpointError(f"PostgreSQL tool step failed: {_first_error(errors)}")
    return out


async def restore(
    admin: DatabaseTarget,
    database: str,
    archive: Path,
    manifest: Manifest,
    keys: Mapping[str, bytes],
    tools: PgTools,
) -> None:
    """Restore a checkpoint into an empty database, as the administrator.

    Args:
        admin (DatabaseTarget): The administrator's target; its database is ignored.
        database (str): The empty target database (it must exist).
        archive (Path): The archive.
        manifest (Manifest): Its manifest.
        keys (Mapping[str, bytes]): The keys this deployment holds.
        tools (PgTools): How to run ``pg_restore``.

    Raises:
        CheckpointError: If the archive, the keys or the target don't match, or a step
            fails. The administrator's temporary memberships are revoked regardless.
    """
    if await asyncio.to_thread(archive_sha256, archive) != manifest.sha256:
        raise CheckpointError("the archive doesn't match its manifest")
    if key_fingerprints(keys) != manifest.keys:
        raise CheckpointError("the keys differ from the checkpoint's; restore refused")
    url = admin.url.set(database=database)
    engine = create_async_engine(url, connect_args=dict(admin.connect_args), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            async with connection.begin():
                if await connection.scalar(_OBJECTS, {"s": list(SCHEMAS)}):
                    raise CheckpointError(f"database {database} isn't empty")
            await _grant_owners(connection)
            restored = False
            try:
                async with connection.begin():
                    await provision(connection, {}, hosted=True)
                await _restore_archive(connection, admin, database, archive, tools)
                restored = True
            except ProvisionError as exc:
                raise CheckpointError(f"provisioning refused: {exc}") from None
            finally:
                await _give_back(admin, database, restored=restored)
    finally:
        await engine.dispose()


async def _give_back(admin: DatabaseTarget, database: str, *, restored: bool) -> None:
    # A fresh connection: the first one sat idle through pg_restore and may have been
    # dropped. After a complete restore the schema rights were already taken back and the
    # archive's own schema grants applied again; they must stay.
    try:
        async with _fresh(admin, database) as fresh:
            try:
                if not restored and await _schemas_exist(fresh):
                    await _as(fresh, MIGRATOR, _SCHEMA_RIGHTS_BACK)
            finally:
                await _revoke_owners(fresh)
    except Exception as exc:
        # Never retried here: qualify names what is left, and OPEN refuses until an
        # operator removes it.
        raise CheckpointError(
            "the administrator's temporary memberships may remain; "
            "the window can't open until an operator removes them"
        ) from exc


@asynccontextmanager
async def _fresh(admin: DatabaseTarget, database: str) -> AsyncIterator[AsyncConnection]:
    engine = create_async_engine(
        admin.url.set(database=database), connect_args=dict(admin.connect_args), poolclass=NullPool
    )
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


async def _schemas_exist(connection: AsyncConnection) -> bool:
    async with connection.begin():
        found = await connection.scalar(
            text("SELECT count(*) FROM pg_namespace WHERE nspname = ANY(:s)"), {"s": list(SCHEMAS)}
        )
    return bool(found == len(SCHEMAS))


async def _grant_owners(connection: AsyncConnection) -> None:
    async with connection.begin():
        for owner in OWNERS:
            # Fixed role names, and CURRENT_USER rather than the administrator's name, which
            # in Azure may need quoting. SET only: nothing is gained by inheritance.
            await connection.exec_driver_sql(
                f"GRANT {owner} TO CURRENT_USER WITH SET TRUE, INHERIT FALSE, ADMIN FALSE"
            )


async def _revoke_owners(connection: AsyncConnection) -> None:
    async with connection.begin():
        for owner in OWNERS:
            await connection.exec_driver_sql(f"REVOKE {owner} FROM CURRENT_USER")


async def _restore_archive(
    connection: AsyncConnection, admin: DatabaseTarget, database: str, archive: Path, tools: PgTools
) -> None:
    listing = (
        await _run([*tools.prefix, "pg_restore", "--list"], await _tool_env(admin), archive)
    ).decode()
    entries = [line for line in listing.splitlines() if line and not line.startswith(";")]
    owned_acls = {
        owner: [e for e in entries if " ACL " in e and e.endswith(f" {owner}")]
        for owner in FUNCTION_OWNERS
    }
    excluded = {e for acls in owned_acls.values() for e in acls}
    main = [e for e in entries if " SCHEMA - " not in e and e not in excluded]
    schema_acls = [e for e in entries if " ACL - SCHEMA " in e]
    # The owners take objects over in schemas they otherwise can't create in, and must
    # see their schema to grant on their functions. Taken back by the caller, then the
    # archive's own schema grants are applied again, so they stand exactly as dumped.
    await _as(connection, MIGRATOR, _SCHEMA_RIGHTS)
    await _pg_restore(admin, database, archive, main, MIGRATOR, tools)
    for owner, acls in owned_acls.items():
        if acls:
            await _pg_restore(admin, database, archive, acls, owner, tools)
    async with _fresh(admin, database) as fresh:
        await _as(fresh, MIGRATOR, _SCHEMA_RIGHTS_BACK)
    await _pg_restore(admin, database, archive, schema_acls, MIGRATOR, tools)


async def _as(connection: AsyncConnection, role: str, statement: str) -> None:
    async with connection.begin():
        await connection.exec_driver_sql(f"SET LOCAL ROLE {role}")
        await connection.exec_driver_sql(statement)


async def _pg_restore(
    admin: DatabaseTarget,
    database: str,
    archive: Path,
    entries: Sequence[str],
    role: str,
    tools: PgTools,
) -> None:
    # pg_restore itself is the process started, never a shell around it, so a cancelled
    # step ends (and reaps) the restore and not just a wrapper.
    listing = "\n".join(entries) + "\n"
    async with _staged(tools, archive, listing) as (archive_path, list_path):
        command = [
            *tools.prefix,
            "pg_restore",
            "--exit-on-error",
            "--single-transaction",
            f"--role={role}",
            "--use-list",
            list_path,
            *_connection_args(admin.url, tools, database),
            archive_path,
        ]
        # Each run gets a current token: a long restore may outlive the previous one.
        await _run(command, await _tool_env(admin), None)


_STAGE = (
    'umask 077 && d=$(mktemp -d) && cat > "$d/archive" && '
    'printf \'%s\' "$SPA_RESTORE_LIST" > "$d/list" && printf \'%s\' "$d"'
)


@asynccontextmanager
async def _staged(tools: PgTools, archive: Path, listing: str) -> AsyncIterator[tuple[str, str]]:
    # pg_restore needs a list file and a seekable archive where it runs; both are gone
    # afterwards, whatever happened.
    if not tools.prefix:
        # Here (the runner): the archive is read in place; only the list is written.
        with tempfile.TemporaryDirectory(prefix="spa-restore-") as directory:
            listed = Path(directory) / "list"
            await asyncio.to_thread(listed.write_text, listing)
            yield str(archive), str(listed)
        return
    # Elsewhere (the tests' database container): copied in, removed afterwards. Ending
    # the launcher doesn't end a process inside the container; that is the test setup's
    # limit, not the runner's.
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "SPA_"))}
    env = {**base, "SPA_RESTORE_LIST": listing}
    directory = (await _run([*tools.prefix, "sh", "-c", _STAGE], env, archive)).decode()
    try:
        yield f"{directory}/archive", f"{directory}/list"
    finally:
        await _run([*tools.prefix, "rm", "-rf", "--", directory], base, None)


async def verify(target: DatabaseTarget, database: str, manifest: Manifest) -> None:
    """Verify a restored database against the manifest, as ``spa_checkpoint``.

    Args:
        target (DatabaseTarget): ``spa_checkpoint``'s target; its database is replaced.
        database (str): The restored database.
        manifest (Manifest): The checkpoint's manifest.

    Raises:
        CheckpointError: Naming the first difference.
    """
    url = target.url.set(database=database)
    engine = create_async_engine(
        url,
        connect_args=dict(target.connect_args),
        poolclass=NullPool,
        isolation_level="REPEATABLE READ",
    )
    try:
        async with engine.connect() as connection:
            await _require_checkpoint_role(connection, "verification")
            if (head := str(await connection.scalar(_HEAD))) != manifest.schema_head:
                raise CheckpointError(f"schema head {head}, not {manifest.schema_head}")
            for row in (await connection.execute(_TABLES, {"s": list(SCHEMAS)})).all():
                if row.tenant and not row.forced:
                    raise CheckpointError(
                        f"{row.nspname}.{row.relname}: row-level security not forced"
                    )
            if (held := await invariants(connection)) != manifest.invariants:
                differing = sorted(set(held.items()) ^ set(manifest.invariants.items()))
                raise CheckpointError(f"outbox state differs: {differing[0][0]}")
            counts = await table_counts(connection)
            if counts != manifest.counts:
                differing = sorted(set(counts.items()) ^ set(manifest.counts.items()))
                raise CheckpointError(f"row counts differ: {differing[0][0]}")
            if await catalog_fingerprint(connection) != manifest.catalog:
                raise CheckpointError("owners, grants, policies or definitions differ")
            await connection.rollback()
    finally:
        await engine.dispose()


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m spa.db.checkpoint")
    steps = parser.add_subparsers(dest="step", required=True)
    dumping = steps.add_parser("dump")
    dumping.add_argument("--epoch", type=UUID, required=True)
    dumping.add_argument("--generation", type=UUID, required=True)
    dumping.add_argument("--out", type=Path, required=True)
    restoring = steps.add_parser("restore")
    restoring.add_argument("--archive", type=Path, required=True)
    restoring.add_argument("--manifest", type=Path, required=True)
    restoring.add_argument("--database", required=True)
    verifying = steps.add_parser("verify")
    verifying.add_argument("--manifest", type=Path, required=True)
    verifying.add_argument("--database", required=True)
    return parser.parse_args(argv)


async def _step(args: argparse.Namespace) -> str:
    if args.step == "restore":
        admin = ProvisionSettings()
        manifest = Manifest.from_json(await asyncio.to_thread(args.manifest.read_text))
        keys = KeySettings().keys()
        async with database_target(admin.database_url.get_secret_value(), admin.auth()) as target:
            await restore(target, args.database, args.archive, manifest, keys, PgTools())
        return f"restored generation {manifest.generation} into {args.database}"
    settings = CheckpointSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        if args.step == "verify":
            manifest = Manifest.from_json(await asyncio.to_thread(args.manifest.read_text))
            await verify(target, args.database, manifest)
            return f"verified generation {manifest.generation} in {args.database}"
        keys = KeySettings().keys()
        manifest = await dump(target, args.out, args.epoch, args.generation, keys, PgTools())
    written = args.out.with_name(args.out.name + ".manifest.json")
    await asyncio.to_thread(_write_new, written, manifest.to_json())
    return (
        f"dumped generation {manifest.generation}: {manifest.size} bytes, sha256 {manifest.sha256}"
    )


def _write_new(path: Path, content: str) -> None:
    with path.open("x", encoding="utf-8", newline="\n") as handle:
        handle.write(content)


def main(argv: list[str] | None = None) -> int:
    """Run one checkpoint step.

    ``dump`` and ``verify`` connect as ``spa_checkpoint`` (``SPA_CHECKPOINT_DATABASE_*``);
    ``restore`` as the administrator (``SPA_PROVISION_DATABASE_*``). ``dump`` and
    ``restore`` read ``SPA_PSEUDONYM_KEY`` and ``SPA_ENVELOPE_KEY`` to fingerprint them.

    Args:
        argv (list[str] | None): The step and its arguments; defaults to the process's.

    Returns:
        int: 0 when the step held, 1 when it was refused, 2 on bad arguments.
    """
    try:
        args = _parse(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    try:
        print(asyncio.run(_step(args)))
    except (CheckpointError, FileExistsError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
