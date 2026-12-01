"""The guarded restart pipeline — the seatbelt for self-editing.

The agent edits its working tree freely with the file tools; nothing is live
until ``restart``: dirty-tree file-list confirmation, the full done-check,
then a live ``config.yaml`` load (fixture configs alone would let a bad real
value boot-loop launchd). Only on all green does it commit, write the
rollback marker (always — a config-only restart still needs an undo), and
reboot into the new code (a boot failure rolls back — ``rollback.py``). On red
the edits are **kept** and the failure returned so the agent fixes forward.
Restarts serialize behind a lock.

Subprocess plumbing (checks, git, argv-only — no shell) lives in
``gitops.py``.
"""

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from chief.audit import AuditLog
from chief.config import load_config
from chief.config_history import booted_snapshot, record_snapshot
from chief.selfedit.checks import DEFAULT_CHECKS, validate_live_config
from chief.selfedit.gitops import dirty_files, run_checks, run_git
from chief.selfedit.notice import RestartNotice
from chief.selfedit.recovery import MARKER_NAME
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# What the pipeline calls to ask for a restart: the controller's ``request``,
# handed the notice to write at the re-exec (see RestartController.request).
RequestRestart = Callable[[RestartNotice | None], None]


class SelfEditPipeline:
    """Runs the done-check and, on green, commits + restarts into the tree."""

    def __init__(
        self,
        repo_root: Path,
        audit: AuditLog,
        restart: "RequestRestart",
        checks: tuple[tuple[str, ...], ...] = DEFAULT_CHECKS,
        validate_config: Callable[[], object] = load_config,
        config_history: Path | None = None,
    ) -> None:
        """Wire the pipeline to a checkout, its audit log and the restart request.

        Args:
            repo_root: The chief checkout whose working tree is edited.
            audit: Log that records each restart outcome.
            restart: Asks the controller for a restart, handed the notice.
            checks: The done-check commands, run in order.
            validate_config: Loads the live config; a replaceable stand-in in tests.
            config_history: The running daemon's config-history directory, so a
                failed boot can restore the config this process booted on.
        """
        self._root = repo_root
        self._audit = audit
        self._restart = restart
        self._checks = checks
        # Loads the live config.yaml pre-restart so a bad real value aborts
        # here instead of boot-looping launchd (injectable for tests).
        self._validate_config = validate_config
        self._config_history = config_history
        # Read now, while it is still the config this process booted on; the
        # restart this daemon later runs may follow a change to it.
        config_path = repo_root / "config.yaml"
        self._booted_config = (
            config_path.read_bytes() if config_path.is_file() else None
        )
        # The marker this process last wrote, for a restart whose reboot is still
        # draining. Held here, never re-read from disk: until boot clears it,
        # the file on disk may be the previous boot's.
        self._pending: dict[str, object] | None = None
        # Serialize check/commit/re-exec so concurrent sessions can't interleave
        # a restart (PRD #198). The deferred re-exec still races other sessions'
        # writes between restarts — an accepted, documented tradeoff.
        self._lock = asyncio.Lock()
        # Circuit breaker: consecutive red done-checks. The agent has looped
        # edit -> red -> edit before (once editing a recursion into config.py);
        # each lap burns a full pytest+ruff+mypy run while the owner is blind.
        self._consecutive_failures = 0

    async def restart(
        self, rationale: str, confirm: bool = False, origin: ToolContext | None = None
    ) -> str:
        """Run the done-check against the working tree, then restart on green.

        A dirty tree first requires confirmation: the changed-file list comes
        back (before any expensive check) and the agent must call again with
        ``confirm=True``, so working-tree debris is never swept into a commit
        whose rationale describes a different change.

        Green: commit (if dirty), write the rollback marker, request the
        restart. Red: keep the edits and return the failure. A no-op restart
        is allowed, covering config reloads and script-only installs.

        Args:
            rationale: The commit message for the change.
            confirm: Acknowledges the changed-file list of a dirty tree.
            origin: The calling thread, so the rebooted daemon reports back there.

        Returns:
            A message for the agent: the confirmation list, the failure, or the
            outcome.
        """
        async with self._lock:
            return await self._guarded_restart(rationale, confirm, origin)

    async def _guarded_restart(
        self, rationale: str, confirm: bool, origin: ToolContext | None = None
    ) -> str:
        dirty = await self._dirty_files()
        if dirty and not confirm:
            file_list = "\n".join(f"  {path}" for path in dirty)
            self._audit.record(
                "restart", outcome="confirm_needed", rationale=rationale, files=dirty
            )
            return (
                "confirm: this restart will commit the files below under the "
                f"rationale {rationale!r}:\n{file_list}\n"
                "If every file belongs to this change, call restart again with "
                "confirm=true. If something does not belong, first discard it "
                "(shell: git checkout HEAD -- <path>) or restart separately "
                "with a "
                "rationale that honestly describes it."
            )
        base = (await self._git("rev-parse", "HEAD")).strip()
        failure = await run_checks(self._checks, self._root)
        if failure is not None:
            self._consecutive_failures += 1
            self._audit.record(
                "restart", outcome="check_failed", streak=self._consecutive_failures
            )
            message = f"error: done-check failed; your edits are kept.\n{failure}"
            if self._consecutive_failures >= 3:
                message += (
                    f"\n\nThis is {self._consecutive_failures} failed "
                    "done-checks in a row. STOP editing forward. Show the "
                    "owner the diff (shell: git diff) and ask how to proceed, "
                    "or discard the broken edits with the revert_edits tool."
                )
            return message
        self._consecutive_failures = 0
        config_error = await validate_live_config(self._validate_config)
        if config_error is not None:
            self._audit.record("restart", outcome="config_invalid")
            return (
                "error: config.yaml is invalid; your edits are kept and the "
                "daemon was NOT restarted (a bad config would boot-loop the "
                f"reboot).\n{config_error}"
            )
        # Looked up before committing: a failure here must not leave a commit
        # in HEAD with no marker to undo it.
        snapshot = self._booted_snapshot()
        committed = await self._commit_if_dirty(rationale)
        self._write_marker(rationale, base, committed, snapshot)
        self._audit.record(
            "restart",
            outcome="restarting",
            rationale=rationale,
            committed=committed,
            files=dirty,
        )
        logger.info("restart approved (%s); committed=%s", rationale, committed)
        # The notice rides along to the exec rather than being written here:
        # the exec is a whole turn plus the drain away, and a notice sitting
        # on disk in between is claimed by whatever reboots first.
        notice = None
        if origin is not None:
            notice = RestartNotice(origin.channel, origin.thread_key, rationale)
        self._restart(notice)
        if committed:
            message = "done-check green; committed and restarting into the new code"
        else:
            message = "done-check green; no repo changes, restarting"
        if self._config_history is not None and snapshot is None:
            message += (
                "\nwarning: config.yaml has no undo for this restart (the config "
                "chief booted on is not in the config history); if a config "
                "change here fails to boot, it must be fixed by hand."
            )
        return message

    async def _commit_if_dirty(self, rationale: str) -> bool:
        """Commit tracked working-tree changes; return whether anything was."""
        if not await self._dirty_files():
            return False
        await self._git("add", "-A")
        await self._git("commit", "-m", f"self-edit: {rationale}")
        return True

    def _booted_snapshot(self) -> Path | None:
        """Find, else record, the history snapshot of the config booted on."""
        # Recorded here when missing (this boot's own snapshot write failed, or
        # the restart beat it): without one a config change has no undo.
        if self._config_history is None or self._booted_config is None:
            return None
        try:
            return booted_snapshot(
                self._config_history, self._booted_config
            ) or record_snapshot(
                self._booted_config, 0o600, self._config_history, datetime.now(UTC)
            )
        except OSError:
            logger.exception("could not record the booted config's snapshot")
            return None

    def _write_marker(
        self, rationale: str, base: str, committed: bool, snapshot: Path | None
    ) -> None:
        # Written even when nothing is committed: the restart may still have
        # changed the gitignored config.yaml, which recovery restores from its
        # history. ``committed`` tells recovery whether a git reset is owed —
        # without a commit it would wipe uncommitted work instead.
        marker: dict[str, object] = {
            "rollback_to": base,
            "rationale": rationale,
            "committed": committed,
        }
        if self._config_history is not None:
            marker["config_snapshot"] = None if snapshot is None else str(snapshot)
        # An earlier restart's reboot may still be draining; replacing its
        # marker with a later no-op restart's would drop that commit's undo.
        if self._pending is not None:
            marker["rollback_to"] = self._pending["rollback_to"]
            marker["committed"] = committed or bool(self._pending["committed"])
            if self._pending.get("config_snapshot") is not None:
                marker["config_snapshot"] = self._pending["config_snapshot"]
        self._pending = marker
        (self._root / MARKER_NAME).write_text(json.dumps(marker))

    async def revert_edits(self) -> str:
        """Discard uncommitted changes to tracked repo files (back to HEAD).

        The safe exit from an edit -> red-check loop. Untracked files are left
        alone (they may be data the agent still wants) but are reported so
        nothing is silently forgotten.

        Returns:
            A message listing the reverted files and any untracked files left.
        """
        async with self._lock:
            dirty = await self._dirty_files()
            if not dirty:
                return "nothing to revert: the working tree is clean"
            # HEAD explicitly: bare `checkout -- .` restores from the INDEX,
            # so content staged via a shell `git add` would survive (#234).
            await self._git("checkout", "HEAD", "--", ".")
            remaining = await self._dirty_files()
            reverted = [path for path in dirty if path not in remaining]
            self._audit.record("revert_edits", outcome="reverted", files=reverted)
            self._consecutive_failures = 0
            lines = "\n".join(f"  {path}" for path in reverted) or "  (none)"
            message = f"reverted tracked files to HEAD:\n{lines}"
            if remaining:
                left = "\n".join(f"  {path}" for path in remaining)
                message += f"\nuntracked files left in place:\n{left}"
            return message

    async def _dirty_files(self) -> list[str]:
        return await dirty_files(self._root)

    async def _git(self, *args: str) -> str:
        return await run_git(self._root, *args)
