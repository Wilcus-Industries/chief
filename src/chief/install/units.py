"""Service-definition rendering + the shared subprocess runner.

Pure functions so tests can pin the generated launchd plist / systemd unit
content byte-for-byte.
"""

import plistlib
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

LAUNCHD_LABEL = "com.chief.daemon"
SYSTEMD_UNIT_NAME = "chief.service"

#: Runs one command, capturing output, never raising on non-zero exit.
Runner = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]


def default_runner(argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
    """Run one command, capturing output without raising on failure.

    Args:
        argv: The command and its arguments.

    Returns:
        The finished process; a missing binary yields exit code 127.
    """
    try:
        return subprocess.run(list(argv), capture_output=True, text=True, check=False)
    except FileNotFoundError:
        return subprocess.CompletedProcess(
            list(argv), 127, stdout="", stderr=f"{argv[0]}: command not found"
        )


def default_path_env(launcher: Path) -> str:
    """Build a PATH that reaches the launcher, uv and Homebrew from a service.

    Args:
        launcher: The launcher script; its directory comes first.

    Returns:
        The de-duplicated, colon-joined PATH.
    """
    candidates = [
        str(launcher.parent),
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        "/usr/bin",
        "/bin",
    ]
    seen: list[str] = []
    for candidate in candidates:
        if candidate not in seen:
            seen.append(candidate)
    return ":".join(seen)


def systemd_unit(*, launcher: Path, repo_dir: Path, path_env: str) -> str:
    """Render the systemd unit that runs the daemon.

    Args:
        launcher: The launcher script the unit executes.
        repo_dir: Working directory for the daemon.
        path_env: The ``PATH`` the service runs with.

    Returns:
        The unit file text.
    """
    return (
        "[Unit]\n"
        "Description=chief — personal AI agent (host-native daemon)\n"
        "After=network-online.target\n\n"
        "[Service]\n"
        f"ExecStart={launcher} run\n"
        f"WorkingDirectory={repo_dir}\n"
        f'Environment="PATH={path_env}"\n'
        "Restart=on-failure\n"
        "RestartSec=5\n\n"
        "[Install]\n"
        "WantedBy=default.target\n"
    )


#: The launchd job's first binary. macOS attributes Full Disk Access (which
#: reading Messages' chat.db needs) to it, so it must be one whose grant
#: survives upgrades: Apple's /bin/bash keeps its path and signature, while a
#: Homebrew bash or uv gets a new Cellar path on every `brew upgrade` and
#: silently loses the grant at the next restart.
LAUNCHD_SHELL = "/bin/bash"


def launchd_plist(*, launcher: Path, repo_dir: Path, path_env: str) -> str:
    """Render the launchd plist that runs the daemon.

    Args:
        launcher: The launcher script the job executes.
        repo_dir: Working directory for the daemon, and home of its log.
        path_env: The ``PATH`` the service runs with.

    Returns:
        The plist XML text.
    """
    payload = {
        "Label": LAUNCHD_LABEL,
        "ProgramArguments": [LAUNCHD_SHELL, str(launcher), "run"],
        "WorkingDirectory": str(repo_dir),
        "EnvironmentVariables": {"PATH": path_env},
        "RunAtLoad": True,
        # Restart crashes, but let `chief stop` (bootout) actually stop it.
        "KeepAlive": {"SuccessfulExit": False},
        "StandardOutPath": str(repo_dir / "data" / "chief.log"),
        "StandardErrorPath": str(repo_dir / "data" / "chief.log"),
    }
    return plistlib.dumps(payload, sort_keys=False).decode()
