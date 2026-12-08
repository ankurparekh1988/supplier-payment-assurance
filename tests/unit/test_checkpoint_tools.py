"""The checkpoint's tool runner leaves no process behind when its step is cancelled."""

import asyncio
import contextlib
import os
import sys
from pathlib import Path

from spa.db.checkpoint import _run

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
