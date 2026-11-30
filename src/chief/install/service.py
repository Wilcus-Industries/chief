"""The autostart service: launchd agent on macOS, systemd user unit on Linux.

Both wrap the installed launcher (``chief run``); definitions come from
:mod:`.units` and all launchctl/systemctl work goes through one injected
``runner``, so everything here tests without touching the machine. systemd
user units need lingering to survive reboot (attempted best-effort); launchd
agents get a minimal PATH, so the plist pins one that reaches ``uv``.
"""

import logging
import os
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from chief.install.units import (
    LAUNCHD_LABEL,
    SYSTEMD_UNIT_NAME,
    Runner,
    default_path_env,
    default_runner,
    launchd_plist,
    systemd_unit,
)

logger = logging.getLogger(__name__)


@dataclass
class ServiceManager:
    """Install/uninstall/start/stop/status for the autostart unit.

    Attributes:
        platform: ``"darwin"`` or ``"linux"``.
        home: Home directory the service definition lives under.
        runner: Runs launchctl/systemctl commands; replaceable in tests.
        uid: User id used to address the launchd GUI domain.
        sleep: Pause between launchd retries; replaceable in tests.
    """

    platform: str
    home: Path
    runner: Runner = default_runner
    uid: int = field(default_factory=os.getuid)
    sleep: Callable[[float], None] = time.sleep

    def __post_init__(self) -> None:
        """Reject platforms other than macOS and Linux.

        Raises:
            ValueError: ``platform`` is neither ``"darwin"`` nor ``"linux"``.
        """
        if self.platform not in ("darwin", "linux"):
            raise ValueError(f"unsupported platform: {self.platform!r}")

    @classmethod
    def detect(cls, runner: Runner = default_runner) -> "ServiceManager":
        """Build a manager for the machine this runs on.

        Args:
            runner: Runs launchctl/systemctl commands.

        Returns:
            A manager for the current user's home.
        """
        platform = "darwin" if sys.platform == "darwin" else "linux"
        return cls(platform=platform, home=Path.home(), runner=runner, uid=os.getuid())

    @property
    def unit_path(self) -> Path:
        """Return where the systemd user unit lives."""
        return self.home / ".config" / "systemd" / "user" / SYSTEMD_UNIT_NAME

    @property
    def plist_path(self) -> Path:
        """Return where the launchd agent plist lives."""
        return self.home / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"

    @property
    def definition_path(self) -> Path:
        """Return the service definition file for this platform."""
        return self.plist_path if self.platform == "darwin" else self.unit_path

    @property
    def installed(self) -> bool:
        """Report whether the service definition exists."""
        return self.definition_path.is_file()

    @property
    def _domain_target(self) -> str:
        return f"gui/{self.uid}/{LAUNCHD_LABEL}"

    def install(self, *, repo_dir: Path, launcher: Path, start: bool = True) -> None:
        """Write the definition and enable + start it; idempotent.

        Args:
            repo_dir: Working directory for the daemon.
            launcher: The launcher script the service runs.
            start: When false, write the definition only and load nothing.

        Raises:
            RuntimeError: A systemctl or launchctl command failed.
        """
        path_env = default_path_env(launcher)
        self.definition_path.parent.mkdir(parents=True, exist_ok=True)
        if not start:
            # A launchd agent cannot be bootstrapped into a graphical session
            # that does not exist yet — the dedicated-account case, where the
            # session appears at chief's first login and the agent loads with it.
            self.definition_path.write_text(
                launchd_plist(launcher=launcher, repo_dir=repo_dir, path_env=path_env)
                if self.platform == "darwin"
                else systemd_unit(
                    launcher=launcher, repo_dir=repo_dir, path_env=path_env
                )
            )
            return
        if self.platform == "darwin":
            # Bootstrap of an already-loaded label errors: bootout first
            # (a failure there just means "not loaded").
            self.runner(["launchctl", "bootout", self._domain_target])
            self.definition_path.write_text(
                launchd_plist(launcher=launcher, repo_dir=repo_dir, path_env=path_env)
            )
            self._bootstrap_after_bootout()
            self.runner(["launchctl", "kickstart", self._domain_target])
        else:
            self.definition_path.write_text(
                systemd_unit(launcher=launcher, repo_dir=repo_dir, path_env=path_env)
            )
            self._checked(["systemctl", "--user", "daemon-reload"])
            self._checked(["systemctl", "--user", "enable", "--now", SYSTEMD_UNIT_NAME])
            linger = self.runner(["loginctl", "enable-linger"])
            if linger.returncode != 0:
                logger.warning(
                    "loginctl enable-linger failed (%s) — chief autostarts at "
                    "login, but not before you log in after a reboot",
                    linger.stderr.strip(),
                )

    def uninstall(self) -> None:
        """Stop the service and remove its definition."""
        if self.platform == "darwin":
            self.runner(["launchctl", "bootout", self._domain_target])
        elif self.installed:
            self.runner(["systemctl", "--user", "disable", "--now", SYSTEMD_UNIT_NAME])
        self.definition_path.unlink(missing_ok=True)
        if self.platform == "linux":
            self.runner(["systemctl", "--user", "daemon-reload"])

    def start(self) -> None:
        """Start the service.

        Raises:
            RuntimeError: The start command failed.
        """
        if self.platform == "darwin":
            # Bootstrap covers the post-`chief stop` state; kickstart starts.
            self.runner(
                ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.plist_path)]
            )
            self._checked(["launchctl", "kickstart", self._domain_target])
        else:
            self._checked(["systemctl", "--user", "start", SYSTEMD_UNIT_NAME])

    def stop(self) -> None:
        """Stop the service.

        Raises:
            RuntimeError: The stop command failed.
        """
        if self.platform == "darwin":
            self._checked(["launchctl", "bootout", self._domain_target])
        else:
            self._checked(["systemctl", "--user", "stop", SYSTEMD_UNIT_NAME])

    def restart(self) -> None:
        """Restart the service in place.

        Raises:
            RuntimeError: The restart command failed.
        """
        if self.platform == "darwin":
            # ``kickstart -k`` relaunches atomically; never stop() then start():
            # a bootout first races the drain (see ``_bootstrap_after_bootout``)
            # and leaves the daemon down.
            killed = self.runner(["launchctl", "kickstart", "-k", self._domain_target])
            if killed.returncode == 0:
                return
            # Label not loaded at all (e.g. after an explicit `chief stop`).
            self.runner(
                ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.plist_path)]
            )
            self._checked(["launchctl", "kickstart", self._domain_target])
        else:
            self._checked(["systemctl", "--user", "restart", SYSTEMD_UNIT_NAME])

    def status(self) -> str:
        """Report the service state.

        Returns:
            ``"not installed"``, ``"stopped"``, ``"running"`` or ``"loaded"`` on
            macOS; ``systemctl``'s state (or ``"unknown"``) on Linux.
        """
        if not self.installed:
            return "not installed"
        if self.platform == "darwin":
            result = self.runner(["launchctl", "print", self._domain_target])
            if result.returncode != 0:
                return "stopped"
            return "running" if "state = running" in result.stdout else "loaded"
        result = self.runner(["systemctl", "--user", "is-active", SYSTEMD_UNIT_NAME])
        return result.stdout.strip() or "unknown"

    def _bootstrap_after_bootout(self, attempts: int = 20) -> None:
        """Wait for the old job to drain, then bootstrap, retrying."""
        # ``bootout`` returns while the old job drains, and a bootstrap then
        # fails ``5: Input/output error``.
        for _ in range(attempts):
            if self.runner(["launchctl", "print", self._domain_target]).returncode:
                break
            self.sleep(0.5)
        argv = ["launchctl", "bootstrap", f"gui/{self.uid}", str(self.plist_path)]
        for _ in range(attempts - 1):
            if self.runner(argv).returncode == 0:
                return
            self.sleep(0.5)
        self._checked(argv)

    def _checked(self, argv: list[str]) -> None:
        result = self.runner(argv)
        if result.returncode != 0:
            raise RuntimeError(
                f"{' '.join(argv)} failed ({result.returncode}): "
                f"{result.stderr.strip()}"
            )
