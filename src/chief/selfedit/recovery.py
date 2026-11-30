"""Boot-side half of the self-edit seatbelt.

The pipeline leaves a marker file before restarting. If the new code boots,
the marker is cleared (healthcheck passed). If boot raises, the repo is
reset to the recorded commit and the daemon re-execs into the old code.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Protocol

from chief.selfedit.notice import RestartNotice, write_restart_notice

logger = logging.getLogger(__name__)

MARKER_NAME = ".selfedit-pending.json"

# How long to let in-flight turns commit before restarting anyway. A stuck
# turn must not wedge the restart forever; a self-edit already merged.
DRAIN_TIMEOUT_SECONDS = 30.0


class RestartBoundary(Protocol):
    """The outermost side-effect boundary a caller fires after a turn.

    It runs once the turn's reply (and any cursor) is durable, so a pending
    self-edit execs last. Satisfied by ``RestartController``; a no-op elsewhere.
    """

    async def fire_if_requested(self) -> None:
        """Restart now if one is pending."""


class RestartController:
    """Restarts the daemon only once in-flight turns have committed.

    A self-edit / install runs *inside* a turn. If the pipeline called os.execv
    the instant the check went green, the process would vanish before any turn
    persisted — the exchange that asked for the edit would be lost (the daemon
    reboots amnesiac and re-asks in a loop), and any *other* turn running
    concurrently would be killed uncommitted too. Instead the pipeline calls
    ``request`` mid-turn; the session brackets every turn with ``enter_turn`` /
    ``leave_turn`` and calls ``fire_if_requested`` after it commits. On a pending
    restart, new turns are held at ``enter_turn`` and the restart waits for the
    active turns to drain (bounded by a timeout) before exec'ing, so their
    transcripts reach disk first.
    """

    def __init__(
        self,
        restart: Callable[[], None] | None = None,
        drain_timeout: float = DRAIN_TIMEOUT_SECONDS,
        repo_root: Path = Path("."),
    ) -> None:
        """Set up the controller.

        Args:
            restart: Performs the exec; defaults to :func:`restart_daemon`.
            drain_timeout: Seconds to let in-flight turns commit before exec'ing.
            repo_root: The chief checkout, where the restart notice is written.
        """
        self._restart = restart if restart is not None else restart_daemon
        self._drain_timeout = drain_timeout
        self._repo_root = repo_root
        self._notice: RestartNotice | None = None
        self._requested = False
        self._active = 0
        self._admitting = asyncio.Event()
        self._admitting.set()  # open until a restart is requested
        self._idle = asyncio.Event()
        self._idle.set()  # set whenever no turn is active
        self._pre_restart: list[Callable[[], None]] = []

    def add_pre_restart(self, callback: Callable[[], None]) -> None:
        """Register a callback to run just before the exec, after the drain.

        It runs alongside the restart notice (the subagent pool records its live
        runs so each parent hears they died). A raising callback is logged, never
        allowed to stop the restart.

        Args:
            callback: Called with no arguments.
        """
        self._pre_restart.append(callback)

    def request(self, notice: RestartNotice | None = None) -> None:
        """Mark a restart due and stop admitting new turns (pipeline side).

        Args:
            notice: The thread to report back to once the daemon is back up.
        """
        # The notice is held in memory and only written at the exec: the request
        # and the exec are a whole turn plus the drain apart, and a notice on
        # disk in between would be claimed by any unrelated reboot first.
        self._requested = True
        self._notice = notice
        self._admitting.clear()

    async def enter_turn(self) -> None:
        """Hold the caller while a restart is pending, then register it as active.

        Registering makes the drain wait for this turn to commit.
        """
        await self._admitting.wait()
        self._active += 1
        self._idle.clear()

    def leave_turn(self) -> None:
        """Deregister a turn that has finished (and committed)."""
        self._active -= 1
        if self._active == 0:
            self._idle.set()

    async def fire_if_requested(self) -> None:
        """If a restart is pending, wait for other turns to drain, then exec.

        Never returns when it restarts (``os.execv``). The drain is bounded: a
        turn that outlasts the timeout is left behind rather than blocking
        forever.
        """
        if not self._requested:
            return
        try:
            await asyncio.wait_for(self._idle.wait(), self._drain_timeout)
        except TimeoutError:
            logger.warning(
                "restart drain timed out after %.0fs; %d turn(s) still in flight",
                self._drain_timeout,
                self._active,
            )
        for hook in self._pre_restart:
            try:
                hook()
            except Exception:
                logger.exception("pre-restart hook failed")
        if self._notice is not None:
            write_restart_notice(self._repo_root, self._notice)
        self._restart()


def clear_marker(repo_root: Path) -> None:
    """Clear the rollback marker: the boot succeeded, so the self-edit is healthy.

    Args:
        repo_root: The chief checkout.
    """
    marker = repo_root / MARKER_NAME
    if marker.exists():
        logger.info("self-edit healthcheck passed: %s", marker.read_text())
        marker.unlink()


def rollback_if_marked(repo_root: Path) -> bool:
    """After a failed boot, reset to the pre-edit commit if one is recorded.

    Args:
        repo_root: The chief checkout.

    Returns:
        ``True`` when a rollback happened, so the caller should re-exec.

    Raises:
        subprocess.CalledProcessError: The ``git reset`` failed.
    """
    marker = repo_root / MARKER_NAME
    if not marker.exists():
        return False
    target = str(json.loads(marker.read_text())["rollback_to"])
    marker.unlink()
    logger.error("boot failed after self-edit; rolling back to %s", target)
    subprocess.run(["git", "reset", "--hard", target], cwd=repo_root, check=True)
    return True


def restart_daemon() -> None:
    """Replace this process with a fresh daemon (works under any supervisor)."""
    os.execv(sys.executable, [sys.executable, "-m", "chief.entrypoint"])
