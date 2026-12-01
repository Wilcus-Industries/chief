"""Boot-failure undo for the self-edit seatbelt.

If boot raises with a rollback marker present, whatever the restart changed is
undone and the daemon re-execs into the old state: the repo resets to the
recorded commit when one was made, and ``config.yaml`` — which git cannot
rewind, being gitignored — is put back from the history snapshot the running
daemon booted on.
"""

import json
import logging
import subprocess
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from chief.config_history import (
    FAILED_DIR,
    is_snapshot,
    restore_snapshot,
    snapshots,
    write_private,
)
from chief.gitrun import run_git
from chief.selfedit.recovery import MARKER_NAME

logger = logging.getLogger(__name__)

# Bounds the boot-failure ``git reset``; a hung git must not wedge the reboot.
RESET_TIMEOUT_SECONDS = 60.0


def rollback_if_marked(
    repo_root: Path,
    config_history: Path | None = None,
    run: Callable[[list[str]], object] | None = None,
) -> str:
    """After a failed boot, undo whatever the marked restart changed.

    Committed repo files rewind with ``git reset --hard``, only when the marker
    records a commit and HEAD is not already there. A reset that failed is kept
    owed with the HEAD it was undoing, and retried on a later boot with
    ``git reset --keep`` (never over a local edit) only while HEAD is still
    that commit. The config is put back from the snapshot the marker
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
    done, code_owed = _undo_code(repo_root, record, run)
    if done:
        undone.append(done)
    owed.update(code_owed)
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
        # Atomic, and a failure leaves the old marker whole: retrying all of it
        # is safe, while a raise here would skip the caller's notice and re-exec.
        try:
            write_private(
                repo_root / MARKER_NAME,
                json.dumps(owed).encode(),
                0o600,
                repo_root / "data",
            )
        except OSError:
            logger.exception("could not rewrite the rollback marker; kept the old")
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
    try:
        record = json.loads(marker.read_text())
    except ValueError:
        logger.exception("unreadable rollback marker at %s; ignoring it", marker)
        return None
    return record if isinstance(record, dict) else {}


def _undo_code(
    repo_root: Path, record: dict[str, Any], run: Callable[[list[str]], object] | None
) -> tuple[str, dict[str, Any]]:
    """Reset the code if the marker owes it; return what was done and still owed."""
    target = record.get("rollback_to")
    # A marker from before ``committed`` existed was only ever written after a
    # commit. With nothing committed, resetting would wipe uncommitted work.
    if not target or not record.get("committed", True):
        return "", {}
    retry = "head" in record
    head = _head(repo_root)
    if head is not None and head == target:
        # Already undone (a marker that could not be rewritten after the reset
        # worked): counting it again would re-exec into the same failure forever.
        return "", {}
    if retry and head != record["head"]:
        # An owed reset kept from an earlier boot: the owner has moved HEAD
        # since (fixing by hand), so resetting now would rewind their work.
        logger.error("HEAD moved since the failed reset; dropping the code undo")
        return "", {}
    # A retry runs at a later relaunch, maybe over a tree being fixed by hand:
    # ``--keep`` refuses rather than overwrite a local edit.
    if _reset(repo_root, str(target), run, "--keep" if retry else "--hard"):
        return f"the code is back on {target}", {}
    # Still owed for this HEAD (a lock that outlives the relaunch, or a local
    # edit); dropped only once the owner moves HEAD.
    owed_head = record["head"] if retry else head
    return "", {"rollback_to": target, "committed": True, "head": owed_head}


def _head(repo_root: Path) -> str | None:
    try:
        result = run_git(repo_root, "rev-parse", "HEAD", timeout=RESET_TIMEOUT_SECONDS)
    except (subprocess.SubprocessError, OSError):
        logger.exception("could not read HEAD")
        return None
    return result.stdout.strip() if result.returncode == 0 else None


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
    repo_root: Path,
    target: str,
    run: Callable[[list[str]], object] | None,
    mode: str,
) -> bool:
    """Reset the checkout to ``target``; log and return False on failure."""
    logger.error("boot failed after self-edit; rolling back to %s", target)
    args = ["reset", mode, target]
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
    # filesystem as config.yaml, so the rename stays atomic. A config.yaml
    # linked in from outside the repo is written beside its target instead:
    # ``data/`` may be another filesystem, and a rename cannot cross one.
    config = repo_root / "config.yaml"
    inside = config.resolve().is_relative_to(repo_root.resolve())
    try:
        kept = restore_snapshot(
            snapshot,
            config,
            snapshot.parent.parent / FAILED_DIR,
            repo_root / "data" if inside else None,
            datetime.now(UTC),
        )
    except OSError:
        logger.exception("could not put the config back from %s", snapshot)
        return False, None
    if kept is not None:
        logger.error("boot failed; put the config back from %s", snapshot)
    return True, kept
