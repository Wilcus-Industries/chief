"""Lifecycle basics: health polling and uninstall.

``update`` is big enough to own a module — see :mod:`.update`. The CLI
wrapping these lives in :mod:`.commands`.
"""

import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path

import httpx

from chief.config import load_config
from chief.install.account import DEFAULT_GROUP, DEFAULT_USER
from chief.install.account_steps import Step, record_path, remove_steps
from chief.install.dedicated import StepRunner, _run, default_step_runner
from chief.install.posture import ACCOUNT_REPORT, UntrustedRecord, chief_account
from chief.install.service import ServiceManager
from chief.install.wizard_io import WizardIO

DEFAULT_LAUNCHER = Path.home() / ".local" / "bin" / "chief"


def web_url(port: int | None = None) -> str:
    """Build the web UI's local URL.

    Args:
        port: Port override; defaults to the configured ``web_port``.

    Returns:
        The URL, with a trailing slash.
    """
    config = load_config()
    return f"http://127.0.0.1:{port or config.web_port}/"


def wait_for_health(url: str, *, timeout: float, interval: float = 0.25) -> bool:
    """Poll until the web UI answers; a login redirect counts.

    Args:
        url: The URL to poll.
        timeout: Seconds to keep trying.
        interval: Seconds between attempts.

    Returns:
        ``True`` once any answer below 500 arrives, ``False`` on timeout.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            response = httpx.get(
                url,
                timeout=min(2.0, max(0.1, deadline - time.monotonic())),
                follow_redirects=False,
            )
            if response.status_code < 500:
                return True
        except httpx.HTTPError:
            pass
        time.sleep(max(0.0, min(interval, deadline - time.monotonic())))
    return False


def uninstall(
    *,
    service: ServiceManager,
    launcher: Path,
    repo_dir: Path,
    purge_data: bool,
    assume_yes: bool,
    remove_account: bool = False,
    keep_account: bool = False,
    group: str = DEFAULT_GROUP,
    confirm: Callable[[str], str] = input,
    say: Callable[[str], None] = print,
    execute: StepRunner = default_step_runner,
) -> int:
    """Remove the service and launcher, and optionally data and the account.

    Only the account named by the root-sealed account record is ever offered
    for removal, and only when no other account could have written or swapped
    that record; a single-user install has none and is never asked. A name
    other than the default must be typed back, so ``--yes`` never removes one.

    Args:
        service: The autostart service to remove.
        launcher: The launcher script to delete.
        repo_dir: The checkout whose ``data/`` and ``secrets/`` may be purged.
        purge_data: Also delete ``data/`` and ``secrets/``.
        assume_yes: Skip confirmation; the account is then kept unless
            ``remove_account`` is set.
        remove_account: Delete the dedicated account without asking.
        keep_account: Keep the dedicated account without asking.
        group: The shared group's name.
        confirm: Prompts the owner and returns their answer.
        say: Sink for progress lines.
        execute: Runs each account-removal step.

    Returns:
        ``0`` on success, ``1`` if the owner declined the data purge, or asked
        for the account's removal and it was refused or a step failed.
    """
    # The account is removed only on request: its home holds chief's own
    # message store.
    if purge_data and not assume_yes:
        answer = confirm(
            f"Delete {repo_dir / 'data'} and {repo_dir / 'secrets'} too? [y/N] "
        )
        if answer.strip().lower() not in ("y", "yes"):
            say("aborted — nothing removed.")
            return 1
    record = record_path(service.platform)
    account, refusal = _recorded(record, repo_dir / ACCOUNT_REPORT)
    service.uninstall()
    launcher.unlink(missing_ok=True)
    say("service + launcher removed.")
    if purge_data:
        shutil.rmtree(repo_dir / "data", ignore_errors=True)
        shutil.rmtree(repo_dir / "secrets", ignore_errors=True)
        say("data + secrets removed.")
    else:
        say("data + secrets kept (pass --purge-data to remove them).")
    # Only the sealed record names the account chief was set up with; a bare
    # `chief` in passwd may be someone else's, and userdel --remove takes the
    # home with it. No record, no question and no steps.
    if refusal is not None:
        say(f"system account left alone: {refusal}. Remove it by hand if you meant to.")
        return 1 if remove_account else 0
    if account is None:
        say("no dedicated system account is recorded for this install.")
        return 0
    user = account[0]
    steps = (
        *remove_steps(service.platform, user, group),
        # Last, once the account it names is gone; _run stops before it if not.
        Step(
            "forget the sealed account record",
            ("rm", "-f", str(record)),
            run_as="root",
        ),
    )
    if keep_account or not _account_wanted(remove_account, assume_yes, user, confirm):
        say(f"system account kept (pass --remove-account to delete {user}).")
        if remove_account and assume_yes and user != DEFAULT_USER:
            say(f"  {user} is not the default name: run without --yes and type it.")
        return 0
    try:
        _run(steps, WizardIO(say=say), execute)
    except RuntimeError as exc:
        say(f"system account {user} not removed: {exc}.")
        return 1
    say(f"system account {user} removed.")
    return 0


def _recorded(record: Path, legacy: Path) -> tuple[tuple[str, int] | None, str | None]:
    """Read the sealed record: the account it names, or why it is refused."""
    try:
        account = chief_account(record, sealed=True)
    except UntrustedRecord as exc:
        return None, str(exc)
    if account is None and legacy.exists():
        # Installs before the sealed record kept it in the tree chief owns, so
        # nothing in it can be trusted to pick an account for userdel.
        return None, f"its only record is {legacy}, which chief could rewrite"
    return account, _refusal(account)


def _refusal(account: tuple[str, int] | None) -> str | None:
    """Say why a recorded account must never be removed, if it must not."""
    if account is not None and account[1] in (0, os.getuid()):
        return f"{account[0]} is root or the account running this"
    return None


def _account_wanted(
    remove_account: bool,
    assume_yes: bool,
    user: str,
    confirm: Callable[[str], str],
) -> bool:
    if user != DEFAULT_USER:
        # A custom name came from a file on disk, so the owner types it back
        # rather than a flag or a "y" sending userdel at it.
        if assume_yes:
            return False
        answer = confirm(
            f"Type {user} to delete that system account, its home and its "
            "message store (anything else keeps it): "
        )
        return answer.strip() == user
    if remove_account:
        return True
    if assume_yes:
        return False
    answer = confirm(
        f"Delete the {user} system account, its home and its message store too? [y/N] "
    )
    return answer.strip().lower() in ("y", "yes")
