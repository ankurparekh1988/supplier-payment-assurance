"""The checkpoint's tools leave no process or file behind when their step is cancelled."""

import asyncio
import contextlib
import os
import sys
from pathlib import Path

import pytest

from spa.db.auth import password_target
from spa.db.checkpoint import PgTools, _pg_restore, _run

# Appends a byte every 50 ms for up to 30 s: still growing means still running.
_HEARTBEAT = (
    "import sys, time\n"
    "for _ in range(600):\n"
    "    with open(sys.argv[1], 'ab') as f: f.write(b'.')\n"
    "    time.sleep(0.05)\n"
)


async def test_a_cancelled_tool_step_kills_its_process(tmp_path: Path) -> None:
    beat = tmp_path / "beat"
    archive = tmp_path / "a.dump"
    archive.write_bytes(b"archive")
    command = [sys.executable, "-c", _HEARTBEAT, str(beat)]
    step = asyncio.create_task(_run(command, dict(os.environ), archive))
    for _ in range(200):  # up to 10 s for the interpreter to start
        if beat.exists():
            break
        await asyncio.sleep(0.05)
    assert beat.exists(), "the tool never started"
    step.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await step
    size = beat.stat().st_size
    await asyncio.sleep(0.5)
    assert beat.stat().st_size == size, "the tool kept running after its step was cancelled"


# Stands in for pg_restore: records the list file it was given, then keeps beating.
_FAKE_RESTORE = """#!/bin/sh
prev=
for a in "$@"; do
  case "$prev" in -L|--use-list) printf '%s' "$a" > "{seen}";; esac
  prev=$a
done
while true; do printf . >> "{beat}"; sleep 0.05; done
"""


@pytest.mark.skipif(sys.platform == "win32", reason="the restore runs on the Linux runner")
async def test_a_cancelled_restore_stops_the_restore_tool_and_removes_its_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    beat, seen = tmp_path / "beat", tmp_path / "seen"
    tools = tmp_path / "bin"
    tools.mkdir()
    fake = tools / "pg_restore"
    fake.write_text(_FAKE_RESTORE.format(seen=seen, beat=beat))
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    archive = tmp_path / "a.dump"
    archive.write_bytes(b"archive")
    admin = password_target("postgresql+asyncpg://admin@127.0.0.1:5432/spa", "unused")

    step = asyncio.create_task(
        _pg_restore(admin, "spa_restore_it", archive, ["1; 2 TABLE x"], "spa_migrator", PgTools())
    )
    for _ in range(200):
        if beat.exists():
            break
        await asyncio.sleep(0.05)
    assert beat.exists(), "the restore tool never started"
    step.cancel()
    # A tool left running holds the step's pipes open, so the step would never end.
    done, _ = await asyncio.wait({step}, timeout=10)
    assert step in done, "the cancelled restore step never finished"
    size = beat.stat().st_size
    await asyncio.sleep(0.5)
    assert beat.stat().st_size == size, "the restore tool kept running after cancellation"
    listed = Path(await asyncio.to_thread(seen.read_text))
    assert not await asyncio.to_thread(listed.exists), "the restore's list file was left behind"
