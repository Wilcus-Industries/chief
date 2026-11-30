"""Subprocess plumbing for the restart pipeline: checks + git, argv-only.

Split from ``pipeline.py`` (which owns the guarded-restart orchestration) so
the seatbelt reads as policy and this file as mechanism. Everything runs with
explicit argument lists (never a shell), so rationales cannot inject commands.
"""

import asyncio
import subprocess
from collections.abc import Sequence
from pathlib import Path

from chief.selfedit.recovery import MARKER_NAME

# One hung check (network test, stdin prompt) must not hold the restart lock
# forever — the same wedge class as the fixed chief-pkg clone hang (0931964).
CHECK_TIMEOUT_SECONDS = 600.0


def _capture(
    argv: Sequence[str], cwd: Path, timeout: float | None = None
) -> tuple[int, str]:
    """Run ``argv`` (no shell) and return (returncode, combined output)."""
    try:
        proc = subprocess.run(
            list(argv),
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 1, f"check timed out after {timeout:.0f}s"
    return proc.returncode, proc.stdout


async def _run_check(cmd: Sequence[str], root: Path) -> tuple[int, str]:
    """Run one done-check command off the event loop, bounded by a timeout.

    Args:
        cmd: The command and its arguments (never a shell string).
        root: Working directory to run in.

    Returns:
        The exit code and combined output; a timeout reports code 1.
    """
    return await asyncio.to_thread(_capture, cmd, root, CHECK_TIMEOUT_SECONDS)


async def run_checks(checks: Sequence[Sequence[str]], root: Path) -> str | None:
    """Run the check commands in order, stopping at the first failure.

    Args:
        checks: The commands to run.
        root: Working directory to run them in.

    Returns:
        The failing command and the tail of its output, or ``None`` if all pass.
    """
    for cmd in checks:
        code, output = await _run_check(cmd, root)
        if code != 0:
            return f"$ {' '.join(cmd)}\n{output[-4000:]}"
    return None


async def run_git(root: Path, *args: str) -> str:
    """Run a git command.

    Args:
        root: Working directory to run in.
        *args: Arguments to ``git``.

    Returns:
        The combined output.

    Raises:
        RuntimeError: Git exited non-zero.
    """
    code, output = await asyncio.to_thread(_capture, ("git", *args), root)
    if code != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {output}")
    return output


async def dirty_files(root: Path) -> list[str]:
    """List changed working-tree paths, excluding the pipeline's own marker.

    Args:
        root: The git checkout.

    Returns:
        The changed paths.

    Raises:
        RuntimeError: Git failed.
    """
    # The rollback marker is runtime state, normally cleared on the next healthy
    # boot. If it lingers (recovery skipped, crash) it must not count as a change
    # and commit a marker-only edit. ``.gitignore`` lists it too; this is
    # belt-and-suspenders.
    lines = (await run_git(root, "status", "--porcelain")).splitlines()
    paths = [_porcelain_path(line) for line in lines if line.strip()]
    return [path for path in paths if path != MARKER_NAME]


def _porcelain_path(line: str) -> str:
    """Return the destination path from one porcelain line."""
    # Renames read ``XY old -> new`` and special-char paths come double-quoted.
    path = line[3:]
    if " -> " in path:
        path = path.split(" -> ", 1)[1]
    return path.strip().strip('"')
