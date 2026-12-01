"""Boot-side half of the self-edit seatbelt.

The pipeline leaves a marker file before every restart. If the new code boots,
the marker is cleared (healthcheck passed). If boot raises, whatever the
restart changed is undone and the daemon re-execs into the old state: the repo
resets to the recorded commit when one was made, and ``config.yaml`` — which
git cannot rewind, being gitignored — is put back from the history snapshot
the running daemon booted on.
"""

import asyncio
import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chief.config_history import FAILED_DIR, is_snapshot, restore_snapshot, snapshots
from chief.gitrun import run_git
from chief.selfedit.notice import RestartNotice, write_restart_notice

logger = logging.getLogger(__name__)

MARKER_NAME = ".selfedit-pending.json"

# Bounds the boot-failure ``git reset``; a hung git must not wedge the reboot.
RESET_TIMEOUT_SECONDS = 60.0

# How long to let in-flight turns commit before restarting anyway. A stuck
# turn must not wedge the restart forever; a self-edit already merged.
DRAIN_TIMEOUT_SECONDS = 30.0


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


def rollback_if_marked(
    repo_root: Path,
    config_history: Path | None = None,
    run: Callable[[list[str]], object] | None = None,
) -> str:
    """After a failed boot, undo whatever the marked restart changed.

    Committed repo files rewind with ``git reset --hard``, only when the marker
    records a commit. The config is put back from the snapshot the marker
    names; a marker that names none (written before snapshots were recorded)
    falls back to the newest in ``config_history``. Neither half raises, so one
    failing never skips the other. The marker is removed once every owed half
    succeeded; otherwise it is rewritten to hold only the halves still owed,
    for the next boot to retry.

    Args:
        repo_root: The chief checkout.
        config_history: The fallback config-history directory; ``None`` skips
            the config half for a marker that names no snapshot.
        run: Runs ``git`` with the given arguments, raising on failure;
            replaceable in tests.

    Returns:
        What was undone, for the owner's restart notice; empty when nothing
        was, and the caller must then not re-exec.
    """
    # Empty means "do not reboot": an identical tree and config would only
    # reproduce the same failed boot forever. A half still owed stays in the
    # marker, so the service's relaunch retries it once git or the disk is back.
    record = _read_marker(repo_root)
    if record is None:
        return ""
    undone = []
    owed: dict[str, Any] = {"committed": False, "config_snapshot": None}
    target = record.get("rollback_to")
    # A marker from before ``committed`` existed was only ever written after a
    # commit. With nothing committed, resetting would wipe uncommitted work.
    if target and record.get("committed", True):
        if _reset(repo_root, str(target), run):
            undone.append(f"the code is back on {target}")
        else:
            owed.update(rollback_to=target, committed=True)
    snapshot = _snapshot_to_restore(record, config_history)
    if snapshot is not None:
        restored, kept = _restore_config(repo_root, snapshot)
        if not restored:
            owed["config_snapshot"] = str(snapshot)
        elif kept is not None:
            inside = kept.is_relative_to(repo_root)
            shown = kept.relative_to(repo_root) if inside else kept
            undone.append(
                f"config.yaml is back from {snapshot.name}, and the one that "
                f"failed is kept at {shown}"
            )
    if owed["committed"] or owed["config_snapshot"] is not None:
        logger.error("boot failed; undo still owed, kept for the next boot: %s", owed)
        (repo_root / MARKER_NAME).write_text(json.dumps(owed))
    else:
        # Last, not first: the undo is idempotent, so a crash part-way through
        # leaves the marker for the next boot to finish the job.
        (repo_root / MARKER_NAME).unlink(missing_ok=True)
    if not undone:
        logger.error("boot failed, and nothing was undone; not restarting")
    return "; ".join(undone)


def _read_marker(repo_root: Path) -> dict[str, Any] | None:
    marker = repo_root / MARKER_NAME
    if not marker.exists():
        return None
    record = json.loads(marker.read_text())
    return record if isinstance(record, dict) else {}


def _snapshot_to_restore(
    record: dict[str, Any], config_history: Path | None
) -> Path | None:
    """Pick the snapshot the marker names, else the newest in the history."""
    if "config_snapshot" in record:
        named = record["config_snapshot"]
        if named is None:
            return None
        # The marker is a file on disk; restore only what is plainly a history
        # snapshot, never an arbitrary path over the live config.
        if not is_snapshot(Path(named)):
            logger.error("marker names %s, which is not a config snapshot", named)
            return None
        return Path(named)
    kept = snapshots(config_history) if config_history is not None else []
    return kept[-1] if kept else None


def _reset(
    repo_root: Path, target: str, run: Callable[[list[str]], object] | None
) -> bool:
    """Hard-reset the checkout to ``target``; log and return False on failure."""
    logger.error("boot failed after self-edit; rolling back to %s", target)
    args = ["reset", "--hard", target]
    try:
        if run is None:
            run_git(repo_root, *args, timeout=RESET_TIMEOUT_SECONDS).check_returncode()
        else:
            run(args)
    except (subprocess.SubprocessError, OSError):
        logger.exception("could not roll the repo back to %s", target)
        return False
    return True


def _restore_config(repo_root: Path, snapshot: Path) -> tuple[bool, Path | None]:
    """Restore ``snapshot`` as the live config.

    Returns whether that succeeded, and where the replaced config was kept
    (``None`` when it already matched).
    """
    # The failed copy goes beside the history, under the data dir; the live
    # config's temp file under the repo's own ``data/`` — ignored by every
    # version of .gitignore (a reset may have just rewound it) and on the same
    # filesystem as config.yaml, so the rename stays atomic.
    try:
        kept = restore_snapshot(
            snapshot,
            repo_root / "config.yaml",
            snapshot.parent.parent / FAILED_DIR,
            repo_root / "data",
            datetime.now(UTC),
        )
    except OSError:
        logger.exception("could not put the config back from %s", snapshot)
        return False, None
    if kept is not None:
        logger.error("boot failed; put the config back from %s", snapshot)
    return True, kept


def restart_daemon() -> None:
    """Replace this process with a fresh daemon (works under any supervisor)."""
    os.execv(sys.executable, [sys.executable, "-m", "chief.entrypoint"])
