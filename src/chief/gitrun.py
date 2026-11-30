"""The one place chief spawns git: captured text output, a bounded timeout."""

import os
import subprocess
from pathlib import Path


def run_git(
    repo_dir: Path | None, *args: str, timeout: float, no_prompt: bool = True
) -> "subprocess.CompletedProcess[str]":
    """Run git and capture its output as text.

    Args:
        repo_dir: Checkout to run in via ``git -C``; ``None`` omits ``-C``.
        *args: Arguments to ``git``.
        timeout: Seconds before the call is abandoned.
        no_prompt: Set ``GIT_TERMINAL_PROMPT=0`` so an auth-required remote
            call fails fast instead of hanging on a credential prompt. When
            false, git inherits the environment unchanged.

    Returns:
        The completed process; a non-zero exit is the caller's to handle.

    Raises:
        subprocess.TimeoutExpired: Git ran past ``timeout``.
    """
    where = ["-C", str(repo_dir)] if repo_dir is not None else []
    return subprocess.run(
        ["git", *where, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"} if no_prompt else None,
    )
