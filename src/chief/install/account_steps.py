"""The ``Step`` primitive, and the account/group commands that differ by OS.

Split from :mod:`.account` so that module stays under the file-length cap: the
plan (what runs, in what order) lives there, the platform-divergent argv lives
here. Both halves stay pure — nothing in this file touches the machine.

``run_as`` says whose authority a step needs: ``None`` is the owner running the
installer, ``"root"`` escalates, and chief's own name is used for the steps that
must land in chief's home (its git identity).
"""

from dataclasses import dataclass
from pathlib import Path

__all__ = ["Step", "create_steps", "group_steps", "remove_steps"]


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

    @property
    def privileged(self) -> bool:
        """Report whether this step needs root."""
        return self.run_as == "root"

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
