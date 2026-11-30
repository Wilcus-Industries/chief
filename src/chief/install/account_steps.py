"""The ``Step`` primitive, and the account/group commands that differ by OS.

The plan (what runs, in what order) lives in :mod:`.account`; the
platform-divergent argv lives here. Both halves stay pure — nothing in this
file touches the machine.

``run_as`` says whose authority a step needs: ``None`` is the owner running the
installer, ``"root"`` escalates, and chief's own name is used for the steps that
must land in chief's home (its git identity).
"""

from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Step",
    "create_steps",
    "group_steps",
    "record_path",
    "record_steps",
    "remove_steps",
]

# Root-owned and outside the tree chief owns: this record decides which account
# the owner's sudo deletes on uninstall, so chief must not be able to touch it
# or any directory on its path.
_RECORD_PATHS = {
    "darwin": Path("/Library/Application Support/chief/account"),
    "linux": Path("/var/lib/chief/account"),
}


@dataclass(frozen=True)
class Step:
    """One command the installer runs, and whose authority it needs.

    Attributes:
        run_as: Account to run as; ``None`` is the installing owner.
        stdin: Text piped to the command, if any.
    """

    description: str
    argv: tuple[str, ...]
    run_as: str | None = None
    stdin: str | None = None

    def command(self) -> tuple[str, ...]:
        """Return the argv as actually invoked, escalation prefix included."""
        if self.run_as is None:
            return self.argv
        if self.run_as == "root":
            return ("sudo", *self.argv)
        return ("sudo", "-u", self.run_as, *self.argv)


def create_steps(
    platform: str, user: str, home: Path, password: str
) -> tuple[Step, ...]:
    """Plan the steps that create chief's login account.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Name of the account to create.
        home: Home directory for the account.
        password: Login password, passed on stdin rather than argv.

    Returns:
        The steps, in order.
    """
    if platform == "darwin":
        return (
            Step(
                # Deliberately not -admin: chief logs in graphically, and an
                # admin chief would be root-equivalent via its shell tool.
                f"create the {user} account (non-admin)",
                (
                    "sysadminctl",
                    "-addUser",
                    user,
                    "-fullName",
                    user,
                    "-home",
                    str(home),
                    "-shell",
                    "/bin/zsh",
                    "-password",
                    "-",
                ),
                run_as="root",
                stdin=f"{password}\n",
            ),
        )
    return (
        Step(
            f"create the {user} account",
            (
                "useradd",
                "--create-home",
                "--home-dir",
                str(home),
                "--shell",
                "/bin/bash",
                user,
            ),
            run_as="root",
        ),
        Step(
            f"set {user}'s login password",
            ("chpasswd",),
            run_as="root",
            stdin=f"{user}:{password}\n",
        ),
    )


def group_steps(platform: str, user: str, group: str, owner: str) -> tuple[Step, ...]:
    """Plan the steps that create the shared group and add both users to it.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Chief's account name.
        group: Name of the shared group.
        owner: The installing owner's account name.

    Returns:
        The steps, in order.
    """
    if platform == "darwin":
        add = (
            Step(
                f"add {member} to the shared group",
                ("dseditgroup", "-o", "edit", "-a", member, "-t", "user", group),
                run_as="root",
            )
            for member in (user, owner)
        )
        return (
            Step(
                "create the shared group",
                ("dseditgroup", "-o", "create", group),
                run_as="root",
            ),
            *add,
        )
    return (
        Step(
            "create the shared group",
            ("groupadd", "--force", group),
            run_as="root",
        ),
        *(
            Step(
                f"add {member} to the shared group",
                ("usermod", "-aG", group, member),
                run_as="root",
            )
            for member in (user, owner)
        ),
    )


def remove_steps(platform: str, user: str, group: str) -> tuple[Step, ...]:
    """Plan the steps that delete chief's account, its home and the shared group.

    Destructive and never the default: chief's home holds its message store.

    Args:
        platform: ``sys.platform`` value; ``"darwin"`` selects the macOS commands.
        user: Name of the account to delete.
        group: Name of the shared group to delete.

    Returns:
        The steps, in order.
    """
    if platform == "darwin":
        return (
            Step(
                f"delete the {user} account and its home",
                ("sysadminctl", "-deleteUser", user, "-secure"),
                run_as="root",
            ),
            Step(
                "delete the shared group",
                ("dseditgroup", "-o", "delete", group),
                run_as="root",
            ),
        )
    return (
        Step(
            f"delete the {user} account and its home",
            ("userdel", "--remove", user),
            run_as="root",
        ),
        Step(
            "delete the shared group",
            ("groupdel", "--force", group),
            run_as="root",
        ),
    )


def record_path(platform: str) -> Path:
    """Return where the sealed account record lives on this platform.

    Args:
        platform: ``sys.platform`` value.

    Returns:
        The record's path, in a root-owned system directory.
    """
    return _RECORD_PATHS.get(platform, _RECORD_PATHS["linux"])


def record_steps(platform: str, source: Path) -> tuple[Step, ...]:
    """Plan the steps that seal the account record as root.

    Args:
        platform: ``sys.platform`` value.
        source: The owner-written file holding the record's contents.

    Returns:
        The steps, in order.
    """
    dest = record_path(platform)
    return (
        Step(
            "make a root-owned home for the account record",
            ("install", "-d", "-o", "root", "-m", "0755", str(dest.parent)),
            run_as="root",
        ),
        Step(
            # install(1) swaps the file in rather than writing through a link.
            "seal the account record where chief cannot rewrite it",
            ("install", "-o", "root", "-m", "0644", str(source), str(dest)),
            run_as="root",
        ),
    )
