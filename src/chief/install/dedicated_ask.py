"""The dedicated-account questions: what to create, and what chief may reach.

Asking is separated from doing (:mod:`.dedicated`) so the answers can be
inspected and pinned without a terminal or a machine to change.
"""

import re
from dataclasses import dataclass, field
from pathlib import Path

from chief.install.account import DEFAULT_USER
from chief.install.grant_check import grant_reason
from chief.install.session import password_conflict
from chief.install.wizard_io import MIN_PASSWORD_LENGTH, WizardIO

CREATE = "create"
EXISTING = "existing"
DECLINED = "declined"
_ACCOUNT_NAME = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")

__all__ = ["CREATE", "DECLINED", "EXISTING", "Answers", "ask"]


@dataclass(frozen=True)
class Answers:
    """What the owner chose in the account questions.

    Attributes:
        choice: Create, existing or declined.
        password: The new account's login password; empty unless creating.
        read: Directories chief may read.
        write: Directories chief may read and write.
    """

    choice: str
    user: str = DEFAULT_USER
    password: str = ""
    read: tuple[Path, ...] = field(default_factory=tuple)
    write: tuple[Path, ...] = field(default_factory=tuple)


def _password(io: WizardIO, user: str) -> str:
    while True:
        password = io.prompt_secret(
            f"  {user}'s login password (min {MIN_PASSWORD_LENGTH} chars): "
        )
        if len(password) < MIN_PASSWORD_LENGTH:
            io.say(f"  must be at least {MIN_PASSWORD_LENGTH} characters.")
            continue
        if password != io.prompt_secret("  confirm: "):
            io.say("  passwords do not match — try again.")
            continue
        # Only asked so it can be rejected: macOS refuses automatic login when
        # the two match, and it fails silently rather than telling you.
        apple = io.prompt_secret(
            "  chief's Apple ID password, to check it differs "
            "(never stored, empty to skip): "
        )
        conflict = password_conflict(password, apple)
        if conflict:
            io.say(f"  {conflict} — pick another login password.")
            continue
        return password


def _name(io: WizardIO) -> str:
    """Ask for the account name until it is a plain one."""
    # The name reaches argv unquoted and is joined onto the home root, where an
    # absolute one swallows the join whole: `Path("/Users") / "/etc"` is
    # `/etc`, i.e. `sysadminctl -addUser … -home /etc`.
    while True:
        user = io.prompt(f"  account name [{DEFAULT_USER}]: ").strip() or DEFAULT_USER
        if _ACCOUNT_NAME.match(user):
            return user
        io.say("  lowercase letters, digits, _ and - only — try again.")


def _dirs(
    io: WizardIO, verb: str, home: Path, taken: tuple[Path, ...] = ()
) -> tuple[Path, ...]:
    raw = io.prompt(f"  directories chief may {verb}, space-separated (empty = none): ")
    chosen: list[Path] = []
    for token in raw.split():
        # Resolved once: this exact path is checked and planned.
        path = Path(token).expanduser().resolve()
        reason = _overlap(path, (*taken, *chosen)) or grant_reason(
            path, home, write=verb != "read"
        )
        if reason:
            io.say(f"  skipped — {reason}")
            continue
        chosen.append(path)
    return tuple(chosen)


def _overlap(path: Path, granted: tuple[Path, ...]) -> str | None:
    """Say which granted path this one is, sits in, or holds, if any."""
    # Each grant's step order only holds inside its own tree: another grant's
    # g+w pass over the same directories would open them to chief before this
    # one's chgrp and setgid walk them.
    for other in granted:
        if path.is_relative_to(other) or other.is_relative_to(path):
            return (
                f"{path} overlaps {other}, already granted — grant only the "
                "outer one, in one mode"
            )
    return None


def ask(io: WizardIO, *, home: Path) -> Answers:
    """Walk the three account cases, then the two file-grant questions.

    Args:
        io: The wizard's terminal surface.
        home: The owner's home directory, used to vet granted directories.

    Returns:
        The owner's answers.
    """
    io.say(
        "chief can run as its own system user, with its own Apple ID — you "
        "text it as an ordinary contact instead of texting yourself."
    )
    answer = (
        io.prompt(
            "  [c]reate an account, use an [e]xisting one, or run as you [n]? [C/e/n]: "
        )
        .strip()
        .lower()
    )
    if answer in ("n", "no"):
        io.say("account: declined — chief runs as you, exactly as before.")
        return Answers(DECLINED)
    user = _name(io)
    choice = EXISTING if answer in ("e", "existing") else CREATE
    password = _password(io, user) if choice == CREATE else ""
    io.say("Which of your directories may chief reach? Default is none.")
    read = _dirs(io, "read", home)
    return Answers(
        choice=choice,
        user=user,
        password=password,
        read=read,
        write=_dirs(io, "read and write", home, taken=read),
    )
