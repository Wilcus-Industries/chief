"""The boot check: what chief's login posture actually is right now.

macOS automatic login is documented to break silently after an OS update, and
a graphical session is the thing Messages delivers into — so the state has to
be visible rather than inferred from chief going quiet. Read on demand (the
web UI polls it, ``chief status`` prints it) rather than kept by a background
loop: none of these probes is expensive and there is no state worth holding.
"""

import os
import pwd
import stat
from dataclasses import dataclass
from pathlib import Path

from chief.install.session import disk_encrypted
from chief.install.units import Runner, default_runner

ACCOUNT_REPORT = Path("data/account-setup")
LOGIN_WINDOW = "/Library/Preferences/com.apple.loginwindow"
NOT_APPLICABLE = "n/a"
UNKNOWN = "unknown"
OFF = "off"
ON = "on"
PRESENT = "present"
ABSENT = "absent"

__all__ = ["Posture", "UntrustedRecord", "chief_account", "read_posture"]


class UntrustedRecord(Exception):
    """The account report exists but another account could have written it."""


def chief_account(
    report: Path = ACCOUNT_REPORT, *, sealed: bool = False
) -> tuple[str, int] | None:
    """Look up chief's own account from the installer's report.

    Args:
        report: The ``key=value`` report the account installer wrote.
        sealed: Only believe a report that is a regular file owned by root or
            the caller and writable by nobody else.

    Returns:
        Chief's user name and uid, or ``None`` if it runs as the owner.

    Raises:
        UntrustedRecord: ``sealed`` was asked for and the report fails it.
    """
    # ``chief status`` is typed by the *owner*, so the caller's identity is the
    # wrong one to probe on a dedicated box; the report remembers whose it is.
    try:
        text = _read_sealed(report) if sealed else report.read_text()
        fields = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
        if fields.get("mode") not in ("create", "existing"):
            return None
        entry = pwd.getpwnam(fields["user"])
    except (OSError, KeyError):
        return None
    return entry.pw_name, entry.pw_uid


def _read_sealed(report: Path) -> str:
    """Read the report through one no-follow fd, refusing one chief could write."""
    # The report sits in the tree chief owns, so chief can replace it; a
    # replacement is chief's file, and that is what the owner check catches.
    # Checked on the open fd, so the file judged is the file read.
    try:
        fd = os.open(report, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        raise
    except OSError as exc:  # ELOOP: a symlink planted where the report goes
        raise UntrustedRecord(f"{report} cannot be opened safely ({exc})") from exc
    with os.fdopen(fd) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise UntrustedRecord(f"{report} is not a regular file")
        if info.st_uid not in (0, os.getuid()) or info.st_mode & 0o022:
            raise UntrustedRecord(
                f"{report} could have been written by another account"
            )
        return f.read()


@dataclass(frozen=True)
class Posture:
    """Disk encryption, automatic login and session presence, as read.

    Attributes:
        user: The account the posture is for.
        encryption: ``on``, ``off``, ``unknown`` or ``n/a``.
        auto_login: The auto-login user, ``off``, or ``n/a``.
        session: ``present``, ``absent`` or ``n/a``.
    """

    user: str
    encryption: str
    auto_login: str
    session: str

    def problems(self) -> tuple[str, ...]:
        """List everything about this posture that will cost chief its session.

        Returns:
            One message per problem; empty when the posture is healthy.
        """
        found = []
        if self.session == ABSENT:
            found.append(
                f"no graphical session for {self.user} — Messages will not deliver"
            )
        if self.encryption == OFF and self.auto_login != self.user:
            found.append(
                f"automatic login is not set to {self.user} — a reboot leaves "
                "chief with no session"
            )
        # UNKNOWN counts as ON here for the same reason session_plan treats it
        # that way: an auto-login macOS is silently ignoring must not read ok.
        if self.encryption in (ON, UNKNOWN) and self.auto_login == self.user:
            found.append(
                "automatic login is set but the disk is encrypted — "
                "macOS ignores it; use the screen-sharing reconnect step"
            )
        return tuple(found)

    def summary(self) -> str:
        """Join the problems into one line.

        Returns:
            The problems separated by semicolons, or ``"ok"``.
        """
        return "; ".join(self.problems()) or "ok"


def read_posture(
    *, platform: str, user: str, uid: int, runner: Runner = default_runner
) -> Posture:
    """Probe the machine's login posture; Linux has none to lose, so all n/a.

    Args:
        platform: ``sys.platform`` value.
        user: The account to probe.
        uid: That account's uid, for its launchd GUI domain.
        runner: Runs the probe commands; replaceable in tests.

    Returns:
        The posture as read.
    """
    if platform != "darwin":
        return Posture(user, NOT_APPLICABLE, NOT_APPLICABLE, NOT_APPLICABLE)
    encrypted = disk_encrypted(platform, runner)
    auto = runner(["defaults", "read", LOGIN_WINDOW, "autoLoginUser"])
    # A GUI domain only exists once someone has actually logged in as that uid.
    session = runner(["launchctl", "print", f"gui/{uid}"])
    return Posture(
        user=user,
        encryption=UNKNOWN if encrypted is None else (ON if encrypted else OFF),
        auto_login=(auto.stdout.strip() if auto.returncode == 0 else "") or OFF,
        session=PRESENT if session.returncode == 0 else ABSENT,
    )
