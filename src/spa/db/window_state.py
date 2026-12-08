"""The hosted window's state, read from the database, and admission inside transactions.

Two checks, one source:

- :class:`DatabaseWindow` is the gate's provider: a job or use case asks it before it
  starts. That check runs outside any transaction, so on its own it is check-then-act.
- :func:`admit` closes that gap. Every runtime transaction begins with it when the
  engine was created with an :class:`Admission`: ``spa.window_admit`` holds the window
  lock shared until the transaction ends, so a transition to ``CLOSING`` waits for
  transactions already admitted and admits none after it commits. Reads are admitted
  the same way: outside ``OPEN`` the API has no ingress and the jobs no triggers.

In ``CLOSING``, leased work stops at its next transaction and stays recorded (not
terminal) for the next window; its lease expires within its time to live, which the
close drain waits for.
"""

from collections.abc import Callable
from enum import StrEnum

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.lifecycle import WindowClosedError, WindowState

ADMISSION_OPTION = "spa_window_admission"
"""The engine execution option that carries a process's :class:`Admission`."""
_ADMIT = text("SELECT spa.window_admit(:startup)")
_READ = text("SELECT state FROM spa.window_state")
_REFUSED = "SPA03"
_WAITED = frozenset({"55P03", "57014"})
"""Lock or statement timeout while waiting for the window lock: a transition holds it."""


class Admission(StrEnum):
    """How a process's transactions are admitted."""

    NORMAL = "normal"
    STARTUP = "startup"  # the controlled startup jobs, also admitted while RESTORING


async def admit(connection: AsyncConnection) -> None:
    """Admit the transaction just begun, if the engine asks for database admission.

    Args:
        connection (AsyncConnection): A connection inside a transaction it just began.

    Raises:
        WindowClosedError: If the window doesn't admit this process now.
    """
    sync = connection.sync_connection
    mode = None if sync is None else sync.get_execution_options().get(ADMISSION_OPTION)
    if mode is None:
        return
    try:
        await connection.execute(_ADMIT, {"startup": mode == Admission.STARTUP})
    except DBAPIError as exc:
        state = getattr(exc.orig, "sqlstate", None)
        if state == _REFUSED:
            raise WindowClosedError(f"window refused: {_state_named(exc)}") from None
        if state in _WAITED:
            raise WindowClosedError("window refused: a transition is in progress") from None
        raise


def _state_named(exc: DBAPIError) -> str:
    # The server's message names the state; only a known name is repeated.
    message = str(exc.orig)
    return next((s.value for s in WindowState if s.value in message), "unknown")


class DatabaseWindow:
    """The gate's provider in Azure: the state row, read through the process's engine."""

    def __init__(self, engine: AsyncEngine | Callable[[], AsyncEngine | None]) -> None:
        """Keep the engine, or a way to reach it once the process has opened it.

        Args:
            engine (AsyncEngine | Callable[[], AsyncEngine | None]): The engine, or a
                callable returning it (None until it exists, which reads as closed).
        """
        self._engine = engine

    async def current(self) -> WindowState:
        """Read the state.

        Returns:
            WindowState: The state now.

        Raises:
            RuntimeError: If there is no engine yet or the row holds an unknown state.
            Exception: Any connection or query failure; the gate treats it as closed.
        """
        engine = self._engine if isinstance(self._engine, AsyncEngine) else self._engine()
        if engine is None:
            raise RuntimeError("window state engine not open")
        async with engine.connect() as connection:
            value = await connection.scalar(_READ)
        try:
            return WindowState(value)
        except ValueError:
            raise RuntimeError("window state unknown") from None
