"""Standing chief up as its own system user: ask, show the plan, run it.

A scripted run refuses outright — creating a system account is not something
an unattended installer should do behind the owner's back. Declining anywhere
falls back to exactly today's single-user install, which stays supported.

Escalation prompts land on the terminal rather than on this process's stdin,
which is what lets the whole thing work under ``curl … | bash``: ``sudo``
reads the tty directly, so the piped installer never has to forward it.
"""

import pwd
import shlex
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chief.config.write import set_dedicated_mode
from chief.install.account import DEFAULT_TREE, Step, account_plan, grant_steps
from chief.install.account_steps import record_steps
from chief.install.dedicated_ask import (
    CREATE,
    DECLINED,
    EXISTING,
    Answers,
    ask,
)
from chief.install.session import (
    NO_SESSION,
    SessionPlan,
    disk_encrypted,
    session_plan,
)
from chief.install.wizard_io import WizardIO

REFUSED = "refused"

#: Runs one step for real, letting sudo talk to the terminal.
StepRunner = Callable[[Step], "subprocess.CompletedProcess[str]"]

__all__ = ["REFUSED", "Setup", "existing_home", "setup_account", "tree_belongs_to"]


def tree_belongs_to(tree: Path, user: str) -> bool:
    """Whether ``user`` already owns the top of ``tree``.

    Args:
        tree: The chief checkout.
        user: The account name.

    Returns:
        ``True`` only when the account exists and owns the tree.
    """
    try:
        return tree.stat().st_uid == pwd.getpwnam(user).pw_uid
    except (KeyError, OSError):
        return False


def existing_home(user: str) -> Path | None:
    """Look up an existing account's real home directory.

    Args:
        user: The account name.

    Returns:
        The home from the password database, or ``None`` if there is no such user.
    """
    # Read, never guessed: ``account_plan`` falls back to ``/Users/<user>``, so a
    # guess would write the launchd plist somewhere the agent never loads from.
    try:
        return Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        return None


def default_step_runner(step: Step) -> "subprocess.CompletedProcess[str]":
    """Run one step for real, leaving sudo free to prompt on the terminal.

    Args:
        step: The step to run.

    Returns:
        The finished process.
    """
    return subprocess.run(
        list(step.command()), input=step.stdin, text=True, check=False
    )


@dataclass(frozen=True)
class Setup:
    """What the install ended up with, and what is left for the human.

    Attributes:
        mode: Which path was taken: create, existing, declined or refused.
        user: The account chief runs as.
        session: How chief gets a graphical login session.
        manual: Steps the human must still do by hand.
        home: The account's home directory, when known.
    """

    mode: str
    user: str
    session: str
    manual: tuple[str, ...]

    home: Path | None = None

    @property
    def dedicated(self) -> bool:
        """Report whether chief runs as its own account."""
        return self.mode in (CREATE, EXISTING)

    def report(self) -> str:
        """Render the facts install.sh needs.

        Returns:
            ``key=value`` lines.
        """
        return (
            f"mode={self.mode}\nuser={self.user}\n"
            f"home={self.home or ''}\nsession={self.session}\n"
        )


def _run(steps: tuple[Step, ...], io: WizardIO, execute: StepRunner) -> None:
    for step in steps:
        io.say(f"  {step.description}")
        result = execute(step)
        if result.returncode != 0:
            raise RuntimeError(
                f"{shlex.join(step.command())} failed ({result.returncode})"
            )


def setup_account(
    *,
    platform: str,
    owner: str,
    home: Path,
    io: WizardIO,
    interactive: bool,
    tree: Path = DEFAULT_TREE,
    config_path: Path = Path("config.yaml"),
    report: Path | None = None,
    encrypted: bool | None = None,
    execute: StepRunner = default_step_runner,
) -> Setup:
    """Offer the dedicated account and, if taken, build it.

    Args:
        platform: ``sys.platform`` value.
        owner: The installing owner's account name.
        home: The owner's home directory.
        io: The wizard's terminal surface.
        interactive: Whether a human is at the terminal; if not, nothing is made.
        tree: The chief checkout the account is granted access to.
        config_path: The config file that gets ``imessage.mode`` set.
        report: Where to write the ``key=value`` facts for install.sh, if anywhere.
        encrypted: Overrides the disk-encryption probe (tests, and a caller
            that already asked).
        execute: Runs each step; replaceable in tests.

    Returns:
        What the install ended up with.

    Raises:
        RuntimeError: A step failed; a half-built account is worse when silent.
    """
    if not interactive:
        io.say(
            "account: a non-interactive run will not create a system "
            "account — chief runs as you. Re-run `chief wizard` on a "
            "terminal to change that."
        )
        return Setup(REFUSED, owner, NO_SESSION, ())
    # Resolved once: the overlap check and the account plan must name the same
    # directory, and a symlinked checkout would hide its real ancestors.
    tree = tree.resolve()
    answers = ask(io, home=home, tree=tree)
    if answers.choice == DECLINED:
        return Setup(DECLINED, owner, NO_SESSION, ())
    if encrypted is None:
        encrypted = disk_encrypted(platform)
    session = session_plan(
        platform=platform,
        encrypted=encrypted,
        user=answers.user,
        password=answers.password or None,
    )
    plan = account_plan(
        platform=platform,
        owner=owner,
        create=answers.choice == CREATE,
        password=answers.password or None,
        user=answers.user,
        tree=tree,
        home=existing_home(answers.user) if answers.choice == EXISTING else None,
        take_tree=not tree_belongs_to(tree, answers.user),
    )
    steps = (
        *plan.steps,
        *grant_steps(group=plan.group, read=answers.read, write=answers.write),
        *session.steps,
    )
    # Owner-written outside the tree, then copied into place by root once the
    # account exists and its uid can be recorded.
    source = Path(tempfile.mkstemp(prefix="chief-account.")[1])
    try:
        return _build(
            Setup(
                answers.choice,
                answers.user,
                session.mechanism,
                _manual(answers, session),
                home=plan.home,
            ),
            steps,
            record_steps(platform, source),
            source,
            io=io,
            config_path=config_path,
            report=report,
            owner=owner,
            execute=execute,
        )
    finally:
        source.unlink(missing_ok=True)


def _build(
    setup: Setup,
    steps: tuple[Step, ...],
    seal: tuple[Step, ...],
    source: Path,
    *,
    io: WizardIO,
    config_path: Path,
    report: Path | None,
    owner: str,
    execute: StepRunner,
) -> Setup:
    """Show every step, and on a yes run them and seal the account record."""
    io.say(f"About to run {len(steps) + len(seal)} steps as root — sudo will prompt:")
    for step in (*steps, *seal):
        io.say(f"    {shlex.join(step.command())}")
        if step.stdin:
            io.say("      (a password is passed on stdin, not shown)")
    if io.prompt("  run them? [y/N]: ").strip().lower() not in ("y", "yes"):
        io.say("account: declined — chief runs as you, exactly as before.")
        return Setup(DECLINED, owner, NO_SESSION, ())
    # Both writes land in the tree, so both must happen BEFORE the permission
    # steps chown it to chief: group membership does not reach this already-
    # running process, so afterwards the owner cannot write its own tree.
    # A failed step aborts the installer, which never reads either file.
    if not set_dedicated_mode(config_path):
        io.say("  note: could not set imessage.mode — set it to `dedicated`.")
    if report is not None:
        # install.sh reads this rather than parsing stdout, which is busy
        # carrying the wizard's own prompts.
        report.write_text(setup.report())
    _run(steps, io, execute)
    try:
        uid = pwd.getpwnam(setup.user).pw_uid
    except KeyError:
        io.say(
            f"  note: {setup.user} is not in passwd, so no account record was "
            "sealed — uninstall will not offer to remove it."
        )
        return setup
    source.write_text(f"{setup.report()}uid={uid}\n")
    _run(seal, io, execute)
    return setup


def _manual(answers: Answers, session: SessionPlan) -> tuple[str, ...]:
    return (
        "group membership does not reach already-open shells — open a new "
        "one, or log out and back in, before editing chief's tree",
        f"sign {answers.user} into its own Apple ID in Messages, from its "
        f"own login session — imessage.mode is already `dedicated`",
        f"make sure `uv` is on {answers.user}'s PATH — the service runs the "
        f"launcher, which runs uv",
        *session.manual,
        f"the daemon is not started: its service loads at {answers.user}'s next login",
    )
