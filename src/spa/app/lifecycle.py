"""The startup gate: which jobs may run in which window state (WIN-4).

Defined now so every job asks before it starts; the window-state table, its owner
and the restore sequence that moves it arrive with deployment (SPA-12). An unknown or
unavailable state refuses everything.
"""

from enum import StrEnum
from typing import Protocol


class WindowState(StrEnum):
    """Where the delivery window is in its lifecycle."""

    OPEN = "OPEN"
    RESTORING = "RESTORING"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


class RunMode(StrEnum):
    """Whether a job runs as part of startup or on its normal trigger."""

    STARTUP = "STARTUP"
    NORMAL = "NORMAL"


class Job(StrEnum):
    """Everything that can be started: outbox work, retention and ingestion."""

    CONSUME = "consume"
    PUBLISH_SWEEP = "publish_sweep"
    POISON_PUBLISH = "poison_publish"
    MAINTENANCE_REPUBLISH = "maintenance_republish"
    UKSL_FRESHNESS = "uksl_freshness"
    PRUNE = "prune"
    REPLAY = "replay"
    FAIL = "fail"
    INGEST = "ingest"


STARTUP_JOBS = frozenset({Job.MAINTENANCE_REPUBLISH, Job.UKSL_FRESHNESS})
"""The only jobs a startup run may start, in OPEN or RESTORING alike. A restore never
consumes, leases, replays, fails, prunes or ingests until the window is OPEN again."""


class WindowClosedError(Exception):
    """The window state doesn't allow this job now."""


class WindowStateProvider(Protocol):
    """Reads the current window state."""

    async def current(self) -> WindowState:
        """The state now.

        Raises:
            Exception: Any failure; the gate treats it as closed.
        """


class LocalOpenWindow:
    """Local development and tests only: the window is always OPEN.

    Chosen explicitly (``SPA_WINDOW_STATE=local-open``); never a default, so a deployed
    process can't fall back to it silently.
    """

    async def current(self) -> WindowState:
        """Always OPEN.

        Returns:
            WindowState: OPEN.
        """
        return WindowState.OPEN


class UnconfiguredWindow:
    """No window-state source configured: every read fails, so the gate stays closed."""

    async def current(self) -> WindowState:
        """Never returns.

        Raises:
            RuntimeError: Always.
        """
        raise RuntimeError("window state source not configured")


def window_provider(source: str | None) -> WindowStateProvider:
    """The provider a setting names; anything unknown, or nothing, stays closed.

    Args:
        source (str | None): ``local-open`` or None.

    Returns:
        WindowStateProvider: The provider.
    """
    return LocalOpenWindow() if source == "local-open" else UnconfiguredWindow()


def _member(value: object, kind: type[StrEnum]) -> bool:
    # Identity, not equality: a plain "OPEN" string from somewhere else never passes.
    return any(value is member for member in kind)


def _label(value: object, kind: type[StrEnum]) -> str:
    return str(value) if _member(value, kind) else "unknown"


def allowed(state: object, mode: object, job: object) -> bool:
    """Whether ``job`` may start now.

    Args:
        state (object): The window state as read; anything but a known state refuses.
        mode (object): Startup or normal; anything but a known mode refuses.
        job (object): The job about to start; anything but a known job refuses.

    Returns:
        bool: True if it may start.
    """
    if not (_member(state, WindowState) and _member(mode, RunMode) and _member(job, Job)):
        return False
    if mode is RunMode.STARTUP:
        restorable = state is WindowState.OPEN or state is WindowState.RESTORING
        return restorable and job in STARTUP_JOBS
    return state is WindowState.OPEN and job not in STARTUP_JOBS


class Gate:
    """Asks the window-state provider before each job start."""

    def __init__(self, provider: WindowStateProvider, mode: RunMode) -> None:
        """Keep the provider and this process's mode.

        Args:
            provider (WindowStateProvider): Reads the state.
            mode (RunMode): Startup or normal, fixed for the process.
        """
        self._provider = provider
        self._mode = mode

    async def check(self, job: Job) -> None:
        """Refuse unless ``job`` may start now.

        Args:
            job (Job): The job about to start.

        Raises:
            WindowClosedError: If the state refuses it or can't be read.
        """
        try:
            state = await self._provider.current()
        except Exception:
            raise WindowClosedError("window state unavailable") from None
        if not allowed(state, self._mode, job):
            # Only known names reach the log; anything else read back is "unknown".
            raise WindowClosedError(
                f"{_label(job, Job)} not allowed in {_label(state, WindowState)} "
                f"({_label(self._mode, RunMode)})"
            )
