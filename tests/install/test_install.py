"""Installer plumbing: wizard steps, service rendering, the cached update check.

The update *flow* itself lives in ``test_update.py``, against real git repos.
What is left here is the cached-verdict plumbing — a hook that must answer
without touching the network, however git misbehaves.
"""

import asyncio
import getpass
import json
import os
import plistlib
import pwd
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from chief.config.write import set_dedicated_mode
from chief.hooks.context import TurnContext
from chief.install import (
    dedicated_ask,
    grant_check,
    lifecycle,
    updatecheck,
    wizard_steps,
)
from chief.install.account import Step, account_plan, default_home, grant_steps
from chief.install.commands import ensure_config, main
from chief.install.dedicated import existing_home, setup_account, tree_belongs_to
from chief.install.dedicated_ask import ask
from chief.install.grant_check import grant_reason
from chief.install.lifecycle import uninstall
from chief.install.posture import ON, UNKNOWN, Posture, chief_account, read_posture
from chief.install.service import ServiceManager
from chief.install.session import (
    AUTO_LOGIN,
    NO_SESSION,
    SCREEN_SHARING,
    SessionPlan,
    disk_encrypted,
    password_conflict,
    session_plan,
)
from chief.install.units import default_path_env, launchd_plist, systemd_unit
from chief.install.updatecheck import UpdateStatus
from chief.install.wizard import WizardIO, run_wizard

CONFIG = "budget:\n  cap_usd: 0\n  warn_ratio: 0.8\n"


def test_ensure_config_creates_from_template_when_missing(tmp_path: Path) -> None:
    template = tmp_path / "config.default.yaml"
    template.write_text(CONFIG)
    config = tmp_path / "config.yaml"
    assert ensure_config(config, template) is True
    assert config.read_text() == CONFIG


def test_compact_subcommand_reports_a_dead_daemon(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # No daemon listening on the socket → the one-shot client fails cleanly
    # with a non-zero exit rather than a traceback.
    # Use /tmp directly: pytest's deep tmp_path exceeds macOS's 104-char AF_UNIX limit.
    with tempfile.TemporaryDirectory(dir="/tmp") as td:
        sock_path = os.path.join(td, "no.sock")
    rc = main(["compact", "+15551234567", "--socket", sock_path])
    assert rc == 1
    assert "is chief running?" in capsys.readouterr().err


def test_ensure_config_keeps_existing_config(tmp_path: Path) -> None:
    # config.yaml is install-local state: the wizard edits it in place, so a
    # re-run must never clobber the owner's configured values.
    template = tmp_path / "config.default.yaml"
    template.write_text(CONFIG)
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 25\n")
    assert ensure_config(config, template) is False
    assert "cap_usd: 25" in config.read_text()


def make_io(
    answers: list[str] | None = None, secrets: list[str] | None = None
) -> tuple[WizardIO, list[str]]:
    said: list[str] = []
    prompts = iter(answers or [])
    hidden = iter(secrets or [])
    return (
        WizardIO(
            prompt=lambda _: next(prompts),
            prompt_secret=lambda _: next(hidden, ""),
            say=said.append,
        ),
        said,
    )


def test_wizard_offers_an_update_schedule(tmp_path: Path) -> None:
    """Install offers it; chief owns it from then on."""
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG + 'update:\n  autonomy: clean-only\n  schedule: ""\n')
    io, said = make_io(answers=["25", ""], secrets=["p" * 8, "p" * 8, "sk-or-a"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert result.auto_update == "set"
    assert f'schedule: "{wizard_steps.DEFAULT_UPDATE_SPEC}"' in config.read_text()
    assert "autonomy: clean-only" in config.read_text()  # untouched
    assert any("auto-update" in line for line in said)


def test_wizard_declined_update_schedule_stays_off(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG + 'update:\n  schedule: ""\n')
    io, _ = make_io(answers=["25", "n"], secrets=["p" * 8, "p" * 8, "sk-or-a"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert result.auto_update == "skipped"
    assert 'schedule: ""' in config.read_text()


def test_wizard_keeps_an_existing_update_schedule(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG + 'update:\n  schedule: "0 4 * * *"\n')
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={},
        validate=lambda key: None,
    )
    assert result.auto_update == "kept"
    assert '"0 4 * * *"' in config.read_text()


def test_wizard_update_schedule_reads_env_headless(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG + 'update:\n  schedule: ""\n')
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={"CHIEF_UPDATE_SCHEDULE": "30 2 * * 0"},
        validate=lambda key: None,
    )
    assert result.auto_update == "set"
    assert 'schedule: "30 2 * * 0"' in config.read_text()


def test_wizard_interactive_sets_everything(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, _ = make_io(answers=["25"], secrets=["hunter22", "hunter22", "sk-or-abc"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert (result.password, result.model_auth, result.budget) == (
        "set",
        "set",
        "set",
    )
    assert (tmp_path / "secrets" / "web_password").read_text() == "hunter22\n"
    assert (tmp_path / "secrets" / "openrouter_api_key").read_text() == "sk-or-abc\n"
    assert "cap_usd: 25" in config.read_text()
    assert "warn_ratio: 0.8" in config.read_text()


def test_wizard_rerun_keeps_existing_state(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 25\n")
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "web_password").write_text("x")
    (secrets / "openrouter_api_key").write_text("y")
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: "should never be called",
    )
    assert (result.password, result.model_auth, result.budget) == (
        "kept",
        "kept",
        "kept",
    )


def test_wizard_headless_reads_env(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={
            "CHIEF_OWNER_PASSWORD": "longenough",
            "CHIEF_OPENROUTER_KEY": "sk-or-env",
            "CHIEF_BUDGET_CAP": "10",
        },
        validate=lambda key: None,
    )
    assert (result.password, result.model_auth, result.budget) == (
        "set",
        "set",
        "set",
    )
    assert "cap_usd: 10" in config.read_text()


def test_wizard_rejected_key_retries(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("budget:\n  cap_usd: 5\n")
    verdicts = iter(["OpenRouter rejected the key", None])
    io, said = make_io(secrets=["pw12345678", "pw12345678", "bad", "good"])
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: next(verdicts),
    )
    assert result.model_auth == "set"
    assert (tmp_path / "secrets" / "openrouter_api_key").read_text() == "good\n"
    assert any("rejected" in line for line in said)


def test_wizard_typesafe_key_is_optional(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    secrets = tmp_path / "secrets"
    io, said = make_io(
        answers=["", ""], secrets=["pw12345678", "pw12345678", "sk-or", "ts-key"]
    )
    result = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=io,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert result.screen == "set"
    assert (secrets / "typesafe_api_key").read_text() == "ts-key\n"
    rerun, _ = make_io(answers=[""])  # the budget cap is still unset
    again = run_wizard(
        secrets_dir=secrets,
        config_path=config,
        io=rerun,
        interactive=True,
        env={},
        validate=lambda key: None,
    )
    assert again.screen == "kept"


def test_wizard_skipped_typesafe_says_the_fallback(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(CONFIG)
    io, said = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "secrets",
        config_path=config,
        io=io,
        interactive=False,
        env={"CHIEF_OPENROUTER_KEY": "sk"},
        validate=lambda k: None,
    )
    assert result.screen == "skipped"
    assert any("screen_fallback" in line for line in said)
    headless, _ = make_io()
    result = run_wizard(
        secrets_dir=tmp_path / "s2",
        config_path=config,
        io=headless,
        interactive=False,
        env={"CHIEF_TYPESAFE_KEY": "ts-env"},
        validate=lambda k: None,
    )
    assert (tmp_path / "s2" / "typesafe_api_key").read_text() == "ts-env\n"


def test_service_definitions_wrap_the_launcher(tmp_path: Path) -> None:
    launcher = tmp_path / "bin" / "chief"
    path_env = default_path_env(launcher)
    assert path_env.startswith(str(launcher.parent))
    unit = systemd_unit(launcher=launcher, repo_dir=tmp_path, path_env=path_env)
    assert f"ExecStart={launcher} run" in unit
    assert f"WorkingDirectory={tmp_path}" in unit
    plist = launchd_plist(launcher=launcher, repo_dir=tmp_path, path_env=path_env)
    assert "com.chief.daemon" in plist
    # Apple's bash runs the launcher: its Full Disk Access grant survives a
    # Homebrew upgrade, which renames the Cellar path of brew's bash or uv.
    args = plistlib.loads(plist.encode())["ProgramArguments"]
    assert args == ["/bin/bash", str(launcher), "run"]


class FakeRunner:
    """Records argv calls; scripted stdout/returncode per command substring."""

    def __init__(
        self,
        stdout: dict[str, str] | None = None,
        fails: dict[str, str] | None = None,
    ) -> None:
        self.calls: list[list[str]] = []
        self._stdout = stdout or {}
        self._fails = fails or {}

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for key, err in self._fails.items():
            if key in joined:
                return subprocess.CompletedProcess(list(argv), 1, "", err)
        for key, out in self._stdout.items():
            if key in joined:
                return subprocess.CompletedProcess(list(argv), 0, out, "")
        return subprocess.CompletedProcess(list(argv), 0, "", "")


def test_linux_service_install_writes_unit_and_enables(tmp_path: Path) -> None:
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    manager.install(repo_dir=tmp_path, launcher=tmp_path / "chief")
    assert manager.unit_path.is_file()
    joined = [" ".join(c) for c in runner.calls]
    assert "systemctl --user daemon-reload" in joined
    assert "systemctl --user enable --now chief.service" in joined


def test_darwin_restart_kickstarts_without_booting_out(tmp_path: Path) -> None:
    """`kickstart -k` is atomic. A bootout first leaves the draining daemon
    half-holding the label, the bootstrap that follows fails, and chief stays
    down while the caller sees success — a real outage, once."""
    runner = FakeRunner()
    manager = ServiceManager(platform="darwin", home=tmp_path, runner=runner, uid=501)
    manager.restart()
    joined = [" ".join(c) for c in runner.calls]
    assert joined == ["launchctl kickstart -k gui/501/com.chief.daemon"]
    assert not any("bootout" in c for c in joined)


def test_darwin_restart_bootstraps_when_the_label_is_gone(
    tmp_path: Path,
) -> None:
    runner = FakeRunner(fails={"kickstart -k": "no such service"})
    manager = ServiceManager(platform="darwin", home=tmp_path, runner=runner, uid=501)
    manager.restart()
    joined = [" ".join(c) for c in runner.calls]
    assert any("bootstrap gui/501" in c for c in joined)


def test_uninstall_purge_needs_confirmation(tmp_path: Path) -> None:
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    (tmp_path / "data").mkdir()
    said: list[str] = []
    code = uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=True,
        assume_yes=False,
        confirm=lambda _: "n",
        say=said.append,
    )
    assert code == 1
    assert (tmp_path / "data").is_dir()


# --- update check -----------------------------------------------------------
# The hook must never put git between the owner and a reply: it answers from
# the cache and refreshes behind the turn. Every test below pins one half of
# that split, or a way git can fail without the daemon noticing.


def _cache(tmp_path: Path, *, current: str, latest: str, age: float = 0.0) -> Path:
    path = tmp_path / "update_status.json"
    path.write_text(
        json.dumps(
            {
                "current": current,
                "latest": latest,
                "checked_at": time.time() - age,
            }
        )
    )
    return path


def _turn() -> TurnContext:
    return TurnContext(
        user_text="hi", messages=[], sender="owner", thread_key="t", channel="cli"
    )


async def _drain() -> None:
    pending = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
    if pending:
        await asyncio.gather(*pending)


def test_notice_is_silent_when_there_is_no_news() -> None:
    assert updatecheck.notice(None) is None
    assert updatecheck.notice(UpdateStatus("v0.4.0", "v0.4.0", time.time())) is None


def test_notice_names_both_releases_and_tells_chief_it_updates_itself() -> None:
    """It used to say the owner runs `chief update` and chief never does. That
    is the behaviour this whole system inverts."""
    line = updatecheck.notice(UpdateStatus("v0.3.0", "v0.4.0", time.time()))
    assert line is not None
    assert "v0.4.0" in line and "v0.3.0" in line
    assert "self-update" in line
    assert "never update yourself" not in line


def test_notice_handles_a_box_with_no_recorded_release() -> None:
    line = updatecheck.notice(UpdateStatus("", "v0.4.0", time.time()))
    assert line is not None and "unrecorded" in line


def test_read_status_treats_corrupt_or_missing_cache_as_no_news(
    tmp_path: Path,
) -> None:
    assert updatecheck.read_status(tmp_path / "nope.json") is None
    corrupt = tmp_path / "update_status.json"
    corrupt.write_text("{not json")
    assert updatecheck.read_status(corrupt) is None
    corrupt.write_text('{"latest": "v1.0.0"}')  # well-formed JSON, wrong shape
    assert updatecheck.read_status(corrupt) is None


def test_refresh_returns_none_when_git_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # An unbounded git call once wedged the daemon; a slow one must read as
    # "no news", never as an exception escaping into the caller.
    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd, 20)

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert updatecheck.refresh(tmp_path, status_path=tmp_path / "s.json") is None


def test_refresh_returns_none_when_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "update_status.json"

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, 1, "", "boom")

    monkeypatch.setattr(subprocess, "run", fake_run)
    assert updatecheck.refresh(tmp_path, status_path=path) is None
    assert not path.exists()


async def test_session_start_answers_from_cache_without_touching_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    calls: list[list[str]] = []

    def record(cmd: list[str], **kwargs: object) -> None:
        calls.append(cmd)

    monkeypatch.setattr(subprocess, "run", record)
    hook = updatecheck.session_start_notice(
        tmp_path, status_path=_cache(tmp_path, current="v0.3.0", latest="v0.4.0")
    )
    line = await hook(_turn())
    assert line is not None and "v0.4.0" in line
    await _drain()
    assert calls == []  # fresh cache: no refresh scheduled at all


async def test_concurrent_sessions_do_not_stampede_the_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    refreshes: list[Path] = []

    def counting_refresh(repo_dir: Path, *, status_path: Path) -> UpdateStatus | None:
        refreshes.append(repo_dir)
        return None

    monkeypatch.setattr(updatecheck, "refresh", counting_refresh)
    hook = updatecheck.session_start_notice(
        tmp_path, status_path=tmp_path / "missing.json"
    )
    assert await hook(_turn()) is None
    assert await hook(_turn()) is None
    await _drain()
    assert len(refreshes) == 1


async def test_default_status_path_is_anchored_to_the_repo_not_the_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relative default once let a background refresh land after cwd moved and
    overwrite another install's verdict."""
    monkeypatch.setattr(updatecheck, "_refreshing", False)
    refreshed: list[Path] = []

    def recording_refresh(repo_dir: Path, *, status_path: Path) -> UpdateStatus | None:
        refreshed.append(status_path)
        return None

    monkeypatch.setattr(updatecheck, "refresh", recording_refresh)
    box, elsewhere = tmp_path / "box", tmp_path / "elsewhere"
    (box / "data").mkdir(parents=True)
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    hook = updatecheck.session_start_notice(box)
    assert await hook(_turn()) is None  # no cache under the box yet
    await _drain()
    assert refreshed == [box / "data" / "update_status.json"]
    _cache(box / "data", current="v0.3.0", latest="v0.4.0")
    assert await hook(_turn()) is not None  # read from the box, not the cwd


# --- dedicated account plan (#286)


def test_darwin_account_plan_is_pinned() -> None:
    plan = account_plan(
        platform="darwin", owner="owner", password="hunter2", email="c@l"
    )
    assert [list(step.command()) for step in plan.steps] == [
        [
            "sudo",
            "sysadminctl",
            "-addUser",
            "chief",
            "-fullName",
            "chief",
            "-home",
            "/Users/chief",
            "-shell",
            "/bin/zsh",
            "-password",
            "-",
        ],
        ["sudo", "dseditgroup", "-o", "create", "chief"],
        ["sudo", "dseditgroup", "-o", "edit", "-a", "chief", "-t", "user", "chief"],
        ["sudo", "dseditgroup", "-o", "edit", "-a", "owner", "-t", "user", "chief"],
        ["sudo", "chown", "-R", "chief:chief", "/opt/chief"],
        ["sudo", "chmod", "-R", "g+rwX", "/opt/chief"],
        [
            "sudo",
            "find",
            "/opt/chief",
            "-type",
            "d",
            "-exec",
            "chmod",
            "g+s",
            "{}",
            "+",
        ],
        ["sudo", "chmod", "-R", "go-rwx", "/opt/chief/secrets"],
        ["sudo", "-u", "chief", "git", "config", "--global", "user.name", "chief"],
        ["sudo", "-u", "chief", "git", "config", "--global", "user.email", "c@l"],
        ["git", "config", "--global", "--add", "safe.directory", "/opt/chief"],
    ]
    assert plan.home == Path("/Users/chief")


def test_linux_account_plan_is_pinned() -> None:
    plan = account_plan(
        platform="linux", owner="owner", password="hunter2", email="c@l"
    )
    assert [list(step.command()) for step in plan.steps] == [
        [
            "sudo",
            "useradd",
            "--create-home",
            "--home-dir",
            "/home/chief",
            "--shell",
            "/bin/bash",
            "chief",
        ],
        ["sudo", "chpasswd"],
        ["sudo", "groupadd", "--force", "chief"],
        ["sudo", "usermod", "-aG", "chief", "chief"],
        ["sudo", "usermod", "-aG", "chief", "owner"],
        ["sudo", "chown", "-R", "chief:chief", "/opt/chief"],
        ["sudo", "chmod", "-R", "g+rwX", "/opt/chief"],
        [
            "sudo",
            "find",
            "/opt/chief",
            "-type",
            "d",
            "-exec",
            "chmod",
            "g+s",
            "{}",
            "+",
        ],
        ["sudo", "chmod", "-R", "go-rwx", "/opt/chief/secrets"],
        ["sudo", "-u", "chief", "git", "config", "--global", "user.name", "chief"],
        ["sudo", "-u", "chief", "git", "config", "--global", "user.email", "c@l"],
        ["git", "config", "--global", "--add", "safe.directory", "/opt/chief"],
        ["sudo", "loginctl", "enable-linger", "chief"],
    ]


def test_the_account_password_never_reaches_an_argv() -> None:
    """A pinned argv is printed, logged and diffed — the password must not be
    in one. It rides stdin instead."""
    for platform in ("darwin", "linux"):
        plan = account_plan(platform=platform, owner="owner", password="hunter2")
        assert not any("hunter2" in arg for s in plan.steps for arg in s.command())
        assert any(s.stdin and "hunter2" in s.stdin for s in plan.steps)


def test_using_an_existing_account_skips_creation_but_keeps_the_rest() -> None:
    plan = account_plan(platform="linux", owner="owner", create=False)
    joined = [" ".join(s.command()) for s in plan.steps]
    assert not any("useradd" in c or "chpasswd" in c for c in joined)
    assert "sudo usermod -aG chief owner" in joined
    assert "sudo chmod -R go-rwx /opt/chief/secrets" in joined
    assert "sudo loginctl enable-linger chief" in joined


def test_secrets_are_carved_out_after_the_group_sweep() -> None:
    """Ordering is the whole point: a later g+rwX sweep would re-open them."""
    plan = account_plan(platform="linux", owner="owner", create=False)
    joined = [" ".join(s.command()) for s in plan.steps]
    assert joined.index("sudo chmod -R g+rwX /opt/chief") < joined.index(
        "sudo chmod -R go-rwx /opt/chief/secrets"
    )


def test_a_tree_chief_already_owns_gets_no_recursive_root_pass() -> None:
    """Chief could plant a hard link or symlink for root's -R pass to hit (#323)."""
    plan = account_plan(platform="linux", owner="owner", create=False, take_tree=False)
    joined = [" ".join(s.command()) for s in plan.steps]
    assert not any("-R" in c or " -exec " in c for c in joined)
    assert "sudo usermod -aG chief owner" in joined


def test_tree_belongs_to_reads_the_real_owner(tmp_path: Path) -> None:
    assert tree_belongs_to(tmp_path, getpass.getuser())
    assert not tree_belongs_to(tmp_path, "root")
    assert not tree_belongs_to(tmp_path, "no-such-user-xyz")


def test_account_plan_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        account_plan(platform="plan9", owner="owner", password="x")
    with pytest.raises(ValueError, match="needs a password"):
        account_plan(platform="linux", owner="owner")


# --- login-session mechanism (#286)


def test_filevault_state_decides_the_session_mechanism() -> None:
    on = FakeRunner(stdout={"fdesetup": "FileVault is On.\n"})
    off = FakeRunner(stdout={"fdesetup": "FileVault is Off.\n"})
    assert disk_encrypted("darwin", on) is True
    assert disk_encrypted("darwin", off) is False
    assert disk_encrypted("linux", on) is None
    assert not on.calls[1:]  # one probe, no retries


def test_unreadable_filevault_state_is_treated_as_encrypted() -> None:
    """Automatic login on an encrypted disk silently does nothing, so an
    unknown answer must take the branch with the human step, not the one that
    looks like it worked."""
    broken = FakeRunner(fails={"fdesetup": "boom"})
    assert disk_encrypted("darwin", broken) is None
    plan = session_plan(platform="darwin", encrypted=None, user="chief", password="pw")
    assert plan.mechanism == SCREEN_SHARING
    assert any("assuming encrypted" in line for line in plan.manual)


def test_unencrypted_mac_gets_pinned_auto_login() -> None:
    plan = session_plan(
        platform="darwin", encrypted=False, user="chief", password="hunter2"
    )
    assert plan.mechanism == AUTO_LOGIN
    assert [list(s.command()) for s in plan.steps] == [
        [
            "sudo",
            "sysadminctl",
            "-autologin",
            "set",
            "-userName",
            "chief",
            "-password",
            "-",
        ],
    ]
    assert not any("hunter2" in a for s in plan.steps for a in s.command())
    assert plan.steps[0].stdin == "hunter2\n"


def test_encrypted_mac_gets_pinned_screen_sharing_and_a_human_step() -> None:
    plan = session_plan(platform="darwin", encrypted=True, user="chief")
    assert plan.mechanism == SCREEN_SHARING
    assert [list(s.command()) for s in plan.steps] == [
        ["sudo", "launchctl", "enable", "system/com.apple.screensharing"],
        [
            "sudo",
            "launchctl",
            "load",
            "-w",
            "/System/Library/LaunchDaemons/com.apple.screensharing.plist",
        ],
    ]
    assert any("vnc://127.0.0.1" in line for line in plan.manual)
    assert any("log in as chief" in line for line in plan.manual)


def test_linux_needs_no_session_mechanism() -> None:
    plan = session_plan(platform="linux", encrypted=None, user="chief")
    assert plan == SessionPlan(NO_SESSION, (), ())


def test_session_plan_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="unsupported platform"):
        session_plan(platform="plan9", encrypted=False, user="chief")
    with pytest.raises(ValueError, match="needs chief's login password"):
        session_plan(platform="darwin", encrypted=False, user="chief")


def test_auto_login_refuses_a_password_matching_the_apple_id() -> None:
    assert password_conflict("same", "same") is not None
    assert password_conflict("login", "appleid") is None
    assert password_conflict("", "") is None


# --- boot check (#286)


def _posture_runner(*, filevault: str, auto: str | None, session: bool) -> "FakeRunner":
    fails = {} if auto is not None else {"autoLoginUser": "does not exist"}
    if not session:
        fails["launchctl print"] = "could not find service"
    return FakeRunner(
        stdout={"fdesetup": filevault, "autoLoginUser": (auto or "") + "\n"},
        fails=fails,
    )


def test_posture_reads_the_three_facts() -> None:
    runner = _posture_runner(filevault="FileVault is On.\n", auto=None, session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert (state.encryption, state.auto_login, state.session) == (
        "on",
        "off",
        "present",
    )
    assert state.summary() == "ok"
    assert ["launchctl", "print", "gui/502"] in runner.calls


def test_posture_catches_the_silent_auto_login_breakage() -> None:
    """The whole reason the check exists: an OS update clears autoLoginUser,
    chief never comes back after the next reboot, and nothing says so."""
    runner = _posture_runner(filevault="FileVault is Off.\n", auto=None, session=False)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    problems = state.problems()
    assert any("no graphical session" in p for p in problems)
    assert any("automatic login is not set to chief" in p for p in problems)
    assert state.summary() != "ok"


def test_posture_flags_auto_login_that_an_encrypted_disk_will_ignore() -> None:
    runner = _posture_runner(filevault="FileVault is On.\n", auto="chief", session=True)
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert any("macOS ignores it" in p for p in state.problems())


def test_posture_is_quiet_on_a_healthy_unencrypted_mac() -> None:
    runner = _posture_runner(
        filevault="FileVault is Off.\n", auto="chief", session=True
    )
    state = read_posture(platform="darwin", user="chief", uid=502, runner=runner)
    assert state.problems() == ()


def test_posture_on_linux_probes_nothing() -> None:
    runner = FakeRunner()
    state = read_posture(platform="linux", user="chief", uid=1000, runner=runner)
    assert (state.encryption, state.auto_login, state.session) == ("n/a",) * 3
    assert state.problems() == ()
    assert runner.calls == []


# --- dedicated account install flow (#286)


class RecordingRunner:
    """Records the steps it was handed; scripted failure by argv substring."""

    def __init__(self, fail: str | None = None) -> None:
        self.steps: list[Step] = []
        self._fail = fail

    def __call__(self, step: Step) -> "subprocess.CompletedProcess[str]":
        self.steps.append(step)
        joined = " ".join(step.command())
        rc = 1 if self._fail and self._fail in joined else 0
        return subprocess.CompletedProcess(list(step.command()), rc, "", "")


def _answers(*replies: str) -> tuple[WizardIO, list[str], RecordingRunner]:
    said: list[str] = []
    prompts = iter(replies)
    secrets = iter(["hunter22", "hunter22", ""])
    io = WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: next(secrets),
        say=said.append,
    )
    return io, said, RecordingRunner()


def test_a_scripted_run_refuses_to_create_a_system_account(tmp_path: Path) -> None:
    """An unattended installer must not add a system user behind the owner's
    back — it falls back to today's install and says so."""
    io, said, runner = _answers()
    setup = setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=False,
        execute=runner,
    )
    assert setup.mode == "refused"
    assert not setup.dedicated
    assert runner.steps == []
    assert any("will not create a system account" in line for line in said)


def test_declining_leaves_todays_single_user_install(tmp_path: Path) -> None:
    io, said, runner = _answers("n")
    setup = setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        execute=runner,
    )
    assert (setup.mode, setup.user) == ("declined", "owner")
    assert runner.steps == []
    assert any("runs as you" in line for line in said)


def test_declining_at_the_confirmation_runs_nothing(tmp_path: Path) -> None:
    io, _, runner = _answers("c", "", "", "", "n")
    setup = setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        encrypted=None,
        execute=runner,
    )
    assert setup.mode == "declined"
    assert runner.steps == []


def test_creating_the_account_runs_the_plan_and_reports_what_is_left(
    tmp_path: Path,
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text("imessage:\n  enabled: false\n  mode: self\n")
    io, _, runner = _answers("c", "", "", "", "y")
    setup = setup_account(
        platform="darwin",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=config,
        encrypted=True,
        execute=runner,
    )
    assert setup.dedicated and setup.user == "chief"
    assert setup.session == SCREEN_SHARING
    ran = [" ".join(s.command()) for s in runner.steps]
    assert any("sysadminctl -addUser chief" in c for c in ran)
    assert any("go-rwx" in c for c in ran)
    assert any("screensharing" in c for c in ran)
    # The four self-DM compensations only come off in dedicated mode.
    assert "mode: dedicated" in config.read_text()
    assert any("does not reach already-open shells" in m for m in setup.manual)
    assert any("not started" in m for m in setup.manual)


def test_a_rerun_onto_a_tree_chief_owns_skips_roots_recursive_pass(
    tmp_path: Path,
) -> None:
    """The account already owns the tree, so root has nothing to hand over (#323)."""
    tree = tmp_path / "tree"
    tree.mkdir()
    io, _, runner = _answers("e", getpass.getuser(), "", "", "y")
    setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tree,
        config_path=tmp_path / "config.yaml",
        encrypted=False,
        execute=runner,
    )
    ran = [" ".join(s.command()) for s in runner.steps]
    assert ran and not any(" -R " in c or " -exec " in c for c in ran)


def test_a_failed_step_stops_the_run_rather_than_half_building(
    tmp_path: Path,
) -> None:
    prompts = iter(["c", "", "", "", "y"])
    secrets = iter(["hunter22", "hunter22", ""])
    io = WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: next(secrets),
        say=lambda _: None,
    )
    runner = RecordingRunner(fail="chmod -R g+rwX")
    with pytest.raises(RuntimeError, match="failed"):
        setup_account(
            platform="linux",
            owner="owner",
            home=tmp_path,
            io=io,
            interactive=True,
            tree=tmp_path / "tree",
            config_path=tmp_path / "config.yaml",
            encrypted=None,
            execute=runner,
        )
    ran = [" ".join(s.command()) for s in runner.steps]
    assert not any("go-rwx" in c for c in ran)  # nothing after the failure


@pytest.fixture
def home(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Path]:
    """An owner-only home whose ancestors are made to LOOK like the caller's
    and closed to others (their mode, owner and ACLs are faked; a grant is
    refused under anything else). Only the home and below are real."""
    assert request.config.cache is not None
    base = request.config.cache.mkdir("grant-homes")
    made = Path(tempfile.mkdtemp(dir=base)).resolve()
    if hasattr(os, "listxattr"):
        # The machine's own directories above the home may carry an ACL (a CI
        # runner's /home does), which is not what any test here is about.
        real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

        def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
            if Path(path) in made.parents:
                return []
            return real(path, *args, **kwargs)

        monkeypatch.setattr(os, "listxattr", listxattr)
    # Likewise their modes: a dedicated box's checkout is group-writable, and
    # the pytest cache lives inside it.
    # Only mode and owner: each keeps its own inode, which the overlap check
    # compares.
    real_stat = os.stat
    mine = real_stat(made)

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        info = real_stat(path, *args, **kwargs)
        if isinstance(path, (str, Path)) and Path(path) in made.parents:
            fields = list(info[:10])
            fields[0], fields[4] = mine.st_mode, mine.st_uid
            return os.stat_result(fields)
        return info

    monkeypatch.setattr(os, "stat", stat_)
    yield made
    shutil.rmtree(made, ignore_errors=True)


def test_granted_directories_are_group_permissions_and_never_the_home_root(
    tmp_path: Path, home: Path
) -> None:
    (home / "notes").mkdir()
    prompts = iter(["c", "", str(home), f"{home / 'notes'}", "y"])
    secrets = iter(["hunter22", "hunter22", ""])
    io = WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: next(secrets),
        say=lambda _: None,
    )
    runner = RecordingRunner()
    setup_account(
        platform="linux",
        owner="owner",
        home=home,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=tmp_path / "config.yaml",
        encrypted=None,
        execute=runner,
    )
    ran = [" ".join(s.command()) for s in runner.steps]
    assert f"sudo chgrp -R -P -h chief {home / 'notes'}" in ran
    assert (
        f"sudo find {home / 'notes'} -depth ! -type l -exec chmod g+rwX {{}} +" in ran
    )
    # The home root was typed at the read prompt and must have been refused.
    assert not any(c.endswith(f"chief {home}") for c in ran)


def _grant_io(*answers: str, said: list[str] | None = None) -> WizardIO:
    prompts = iter(["e", "", *answers])
    return WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: "",
        say=(said.append if said is not None else lambda _: None),
    )


def test_grants_overlap_by_identity_not_spelling(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS's case-insensitive disk `Projects` and `projects/app` are one
    tree that resolve() leaves spelled two ways. Linux cannot spell one
    directory two ways, so the shared inode is faked on stat alone."""
    (home / "Projects").mkdir()
    (home / "projects" / "app").mkdir(parents=True)
    real_stat = os.stat

    def stat_(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path) == home / "Projects":
            path = home / "projects"
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", stat_)
    read, write = str(home / "Projects"), str(home / "projects" / "app")
    answers = ask(_grant_io(read, write), home=home)
    assert (answers.read, answers.write) == ((home / "Projects",), ())


def test_grants_overlap_on_a_case_insensitive_disk(home: Path) -> None:
    (home / "Projects" / "app").mkdir(parents=True)
    if not (home / "projects").exists():
        pytest.skip("this filesystem tells Projects and projects apart")
    read, write = str(home / "Projects"), str(home / "projects" / "app")
    answers = ask(_grant_io(read, write), home=home)
    assert (answers.read, answers.write) == ((home / "Projects",), ())


@pytest.mark.parametrize("grant", ["code", "code/chief", "code/chief/data"])
def test_a_grant_overlapping_the_install_tree_is_refused(
    home: Path, grant: str
) -> None:
    """Root opens the tree to chief during the account steps; a grant walking
    it after that walks a tree chief can already write."""
    tree = home / "code" / "chief"
    (tree / "data").mkdir(parents=True)
    said: list[str] = []
    answers = ask(_grant_io(str(home / grant), "", said=said), home=home, tree=tree)
    assert answers.read == ()
    assert any(str(tree) in m for m in said)


def test_a_grant_holding_a_symlinked_install_tree_is_refused(home: Path) -> None:
    """install.sh passes the checkout as the shell spelled it; reached through a
    symlink, its real parents are not the link's parents."""
    real = home / "src" / "chief"
    real.mkdir(parents=True)
    (home / "chief-link").symlink_to(real)
    said: list[str] = []
    setup_account(
        platform="linux",
        owner="me",
        home=home,
        io=_grant_io(str(home / "src"), "", "n", said=said),  # n: do not run
        interactive=True,
        tree=home / "chief-link",
        encrypted=False,
        execute=RecordingRunner(),
    )
    assert any("install tree" in m for m in said)


def test_the_hard_link_refusal_warns_against_copying_a_planted_file(
    home: Path,
) -> None:
    notes = home / "notes"
    notes.mkdir()
    (home / "secret").write_text("token")
    os.link(home / "secret", notes / "cache.bin")
    reason = grant_reason(notes, home)
    assert reason is not None
    assert "-samefile" in reason and "delete" in reason


@pytest.mark.parametrize(
    ("read", "write", "granted"),
    [
        ("notes notes", "", (("notes",), ())),  # the same path twice
        ("notes notes/sub", "", (("notes",), ())),  # nested in one list
        ("notes/sub notes", "", (("notes/sub",), ())),  # outer one second
        ("notes", "notes/sub", (("notes",), ())),  # nested across the lists
        ("notes", "notes", (("notes",), ())),  # one path, both modes
    ],
)
def test_overlapping_grants_are_refused_naming_both_paths(
    home: Path, read: str, write: str, granted: tuple[tuple[str, ...], ...]
) -> None:
    """Each grant's ordering only holds inside its own tree: another grant's
    g+w pass over the same directories would open them to chief before this
    one's chgrp and setgid walk them."""
    (home / "notes" / "sub").mkdir(parents=True)

    def typed(answer: str) -> str:
        return " ".join(str(home / p) for p in answer.split())

    said: list[str] = []
    answers = ask(_grant_io(typed(read), typed(write), said=said), home=home)
    assert (answers.read, answers.write) == tuple(
        tuple(home / p for p in paths) for paths in granted
    )
    refusals = [m for m in said if "overlaps" in m]
    assert len(refusals) == 1
    assert "grant only the outer one" in refusals[0]


def test_a_symlinked_grant_names_the_directory_that_was_checked(home: Path) -> None:
    """chgrp -R and chmod -R treat a symlink argument differently on each OS,
    so the command run (and shown) must be the resolved path the check saw."""
    notes = home / "notes"
    notes.mkdir()
    (home / "link").symlink_to(notes)
    assert ask(_grant_io(str(home / "link"), ""), home=home).read == (notes,)


def test_the_path_checked_is_the_path_planned(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolved once: a second resolution could land somewhere the check never
    looked if a link on the way changed in between."""
    (home / "notes").mkdir()
    checked: list[Path] = []

    def spy(path: Path, _home: Path) -> None:
        checked.append(path)

    monkeypatch.setattr(dedicated_ask, "grant_reason", spy)
    planned = ask(_grant_io(str(home / "notes"), ""), home=home).read
    assert len(planned) == 1 and planned[0] is checked[0]


def test_a_grant_under_a_directory_others_can_write_is_refused(home: Path) -> None:
    """Whoever can write a directory on the path can swap the rest of it for a
    symlink between the check and the chgrp."""
    shared = home / "shared"
    (shared / "notes").mkdir(parents=True)
    shared.chmod(0o777)
    assert grant_reason(shared / "notes", home) is not None


def test_a_grant_under_a_sticky_directory_is_refused(home: Path) -> None:
    """Sticky stops others replacing our entries, not putting their own target
    there — and a chief-made target is chief's to fill with hard links."""
    shared = home / "shared"
    (shared / "notes").mkdir(parents=True)
    shared.chmod(0o1777)
    assert grant_reason(shared / "notes", home) is not None


def test_a_hard_link_to_a_file_outside_the_grant_is_refused(home: Path) -> None:
    """Chief can link an outside file into a tree it once could write; a later
    read grant would then hand chief that file. Mode does not matter."""
    notes = home / "notes"
    notes.mkdir()
    (home / "token").write_text("secret")
    os.link(home / "token", notes / "x")
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "x") in reason


def test_hard_links_wholly_inside_the_grant_pass(home: Path) -> None:
    """Two clones inside one grant share objects; that reaches nothing outside."""
    notes = home / "notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "a.txt").write_text("a")
    os.link(notes / "a.txt", notes / "sub" / "b.txt")
    assert grant_reason(notes, home) is None


def test_a_symlink_out_of_a_grant_is_not_refused(home: Path) -> None:
    """chgrp -R, chmod -R and find never follow a link met while walking, so a
    virtualenv's links out of the tree are harmless."""
    notes, elsewhere = home / "notes", home / "elsewhere"
    notes.mkdir()
    elsewhere.mkdir()
    (notes / "out").symlink_to(elsewhere)
    assert grant_reason(notes, home) is None


def test_a_file_others_can_write_is_refused_with_the_fix(home: Path) -> None:
    """chmod g+rX never removes a write bit, so a group-writable script under a
    read grant becomes chief-writable once chgrp hands chief the group."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "run.sh").write_text("x")
    (notes / "run.sh").chmod(0o775)
    reason = grant_reason(notes, home)
    assert reason is not None and f"chmod go-w {notes / 'run.sh'}" in reason


def test_a_fifo_inside_a_grant_is_refused(home: Path) -> None:
    notes = home / "notes"
    notes.mkdir()
    os.mkfifo(notes / "pipe", 0o600)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "pipe") in reason


def test_an_unlistable_tree_is_refused_not_approved(home: Path) -> None:
    """os.walk drops a directory it cannot list without a word, which used to
    pass the whole tree unchecked."""
    notes = home / "notes"
    notes.mkdir()
    notes.chmod(0o333)
    try:
        reason = grant_reason(notes, home)
    finally:
        notes.chmod(0o755)
    assert reason is not None and str(notes) in reason


def test_an_entry_vanishing_mid_walk_is_a_refusal_not_a_crash(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    (notes / "gone").write_text("x")
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        if Path(path).name == "gone":
            raise FileNotFoundError(2, "No such file or directory", str(path))
        return real_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", lstat)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "gone") in reason


@pytest.mark.skipif(not hasattr(os, "listxattr"), reason="no xattrs to read here")
def test_a_posix_acl_inside_a_grant_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ACL can hand others write access that the mode bits never show."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "shared.txt").write_text("x")
    real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

    def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
        if Path(path).name == "shared.txt":
            return ["system.posix_acl_access"]
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "listxattr", listxattr)
    reason = grant_reason(notes, home)
    # chmod cannot clear an ACL, so the advice must be setfacl, not chmod.
    assert reason is not None and f"setfacl -b {notes / 'shared.txt'}" in reason


@pytest.mark.skipif(not hasattr(os, "listxattr"), reason="no xattrs to read here")
def test_a_posix_acl_above_a_grant_is_refused_with_setfacl(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    real: Callable[..., list[str]] = os.listxattr  # type: ignore[attr-defined, unused-ignore]

    def listxattr(path: Any, *args: Any, **kwargs: Any) -> list[str]:
        if Path(path) == home:
            return ["system.posix_acl_default"]
        return real(path, *args, **kwargs)

    monkeypatch.setattr(os, "listxattr", listxattr)
    reason = grant_reason(notes, home)
    assert reason is not None and f"setfacl -b {home}" in reason


def test_a_write_grant_opens_nothing_to_chief_before_its_subtree_is_done() -> None:
    """chmod follows a symlink named as its argument, so a directory must not
    turn chief-writable while root still has paths under it to visit: group
    first, setgid while nothing is writable, then g+w bottom-up."""
    steps = grant_steps(read=[Path("/h/r")], write=[Path("/h/w")])
    assert [" ".join(s.command()) for s in steps] == [
        "sudo chgrp -R -P -h chief /h/r",
        "sudo chmod -R g+rX /h/r",
        "sudo chgrp -R -P -h chief /h/w",
        "sudo find /h/w -type d -exec chmod g+s {} +",
        "sudo find /h/w -depth ! -type l -exec chmod g+rwX {} +",
    ]


def test_an_entry_someone_else_owns_inside_a_grant_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file chief made inside a tree it can write would be chief's; tests
    cannot chown, so its owner is faked on lstat alone."""
    notes = home / "notes"
    notes.mkdir()
    (notes / "planted").write_text("x")
    real_lstat = os.lstat

    def lstat(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        info = real_lstat(path, *args, **kwargs)
        if Path(path).name != "planted":
            return info
        fields = list(info[:10])
        fields[4] = os.getuid() + 1  # st_uid
        return os.stat_result(fields)

    monkeypatch.setattr(os, "lstat", lstat)
    reason = grant_reason(notes, home)
    assert reason is not None and str(notes / "planted") in reason


def test_a_regrant_of_a_tree_chief_can_already_write_is_refused(home: Path) -> None:
    """An earlier write grant leaves the tree group-writable: chief can plant a
    link after the check and before the chgrp, so no check can clear it."""
    notes = home / "notes"
    (notes / "sub").mkdir(parents=True)
    (notes / "sub").chmod(0o2775)
    reason = grant_reason(notes, home)
    assert reason is not None and "chmod -R go-w" in reason


def test_a_tree_too_large_to_check_is_refused(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    notes = home / "notes"
    notes.mkdir()
    for n in range(3):
        (notes / f"{n}.txt").write_text("x")
    monkeypatch.setattr(grant_check, "MAX_GRANT_ENTRIES", 2)
    reason = grant_reason(notes, home)
    assert reason is not None and "smaller" in reason


def test_a_grant_that_reaches_past_the_home_root_is_refused(home: Path) -> None:
    """`grant_reason` backs a promise made in docs/SECURITY.md, and the grant
    it gates is a recursive, irreversible chgrp. `~/..` resolves to the home's
    parent — every account on the box. A typo'd path is refused here rather
    than failing its step after the account and tree steps have landed."""
    (home / "notes").mkdir()
    refused = (
        home / "..",  # resolves to the parent of every account on the box
        home,
        Path("/"),
        Path("notes"),  # relative
        home / "nope",  # a typo, whose chgrp would abort the plan mid-flight
        Path("/etc"),  # group-write on sudoers/shadow is root, not a grant
    )
    for path in refused:
        assert grant_reason(path, home) is not None, path
    assert grant_reason(home / "notes", home) is None


def test_the_account_name_must_be_a_plain_account_name(tmp_path: Path) -> None:
    """It goes straight into argv and is joined onto the home root, where an
    absolute name swallows the join whole: `Path("/Users") / "/etc"` is
    `/etc`, i.e. `sysadminctl -addUser … -home /etc`."""
    prompts = iter(["e", "../etc", "chief bot", "chiefbot", "", ""])
    io = WizardIO(
        prompt=lambda _: next(prompts),
        prompt_secret=lambda _: "",
        say=lambda _: None,
    )
    assert ask(io, home=tmp_path).user == "chiefbot"


def test_the_report_carries_what_install_sh_branches_on(tmp_path: Path) -> None:
    io, _, runner = _answers("c", "", "", "", "y")
    setup = setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=tmp_path / "config.yaml",
        encrypted=None,
        execute=runner,
    )
    report = setup.report()
    assert "mode=create" in report
    assert "user=chief" in report
    assert "home=/home/chief" in report


def test_the_account_record_is_sealed_by_root_outside_the_tree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Uninstall trusts this record to pick the account sudo deletes, so it
    goes where chief cannot write, after the account exists, with its uid."""
    _account_report(tmp_path, monkeypatch)  # fakes passwd for `chief`
    io, _, runner = _answers("c", "", "", "", "y")
    sealed: list[str] = []

    def execute(step: Step) -> "subprocess.CompletedProcess[str]":
        if step.argv[:2] == ("install", "-o"):
            sealed.append(Path(step.argv[-2]).read_text())
        return runner(step)

    setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=tmp_path / "config.yaml",
        encrypted=None,
        execute=execute,
    )
    ran = [" ".join(s.command()) for s in runner.steps]
    assert ran[-2] == "sudo install -d -o root -m 0755 /var/lib/chief"
    assert ran[-1].startswith("sudo install -o root -m 0644 ")
    assert ran[-1].endswith(" /var/lib/chief/account")
    assert len(sealed) == 1
    assert sealed[0].startswith("mode=create\nuser=chief\n")
    assert sealed[0].endswith(f"uid={FAKE_CHIEF_UID}\n")


def test_the_plan_and_its_failures_quote_paths_with_spaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The owner approves the plan as printed, and may paste a failed line to
    retry it: `/Library/Application Support` unquoted is a different command."""
    _account_report(tmp_path, monkeypatch)  # fakes passwd so the seal runs
    io, said, _ = _answers("c", "", "", "", "y")
    with pytest.raises(RuntimeError) as failed:
        setup_account(
            platform="darwin",
            owner="owner",
            home=tmp_path,
            io=io,
            interactive=True,
            tree=tmp_path / "tree",
            config_path=tmp_path / "config.yaml",
            encrypted=True,
            execute=RecordingRunner(fail="install -d"),
        )
    quoted = "'/Library/Application Support/chief'"
    assert any(f"sudo install -d -o root -m 0755 {quoted}" in m for m in said)
    assert quoted in str(failed.value)


def test_no_record_is_sealed_for_an_account_passwd_does_not_know(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without a uid the record could not be checked later, so none is made
    and uninstall will not offer the removal."""

    def unknown(name: str) -> pwd.struct_passwd:
        raise KeyError(name)

    monkeypatch.setattr(pwd, "getpwnam", unknown)
    io, said, runner = _answers("c", "", "", "", "y")
    setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=tmp_path / "config.yaml",
        encrypted=None,
        execute=runner,
    )
    assert not any("install -o root" in " ".join(s.command()) for s in runner.steps)
    assert any("chief is not in passwd" in m for m in said)


def test_the_tree_writes_all_land_before_the_chown_takes_it_away(
    tmp_path: Path,
) -> None:
    """The installer runs as the owner; the plan chowns the tree to chief and
    this process's group membership does not update. Anything it still has to
    write into that tree — config.yaml, the report install.sh branches on —
    must already be on disk by the time the first permission step runs, or the
    install dies mid-plan with a real account and a half-configured box."""
    config = tmp_path / "config.yaml"
    config.write_text("imessage:\n  enabled: false\n  mode: self\n")
    report = tmp_path / "account-setup"
    seen_at_chown: list[tuple[bool, bool]] = []

    def execute(step: Step) -> "subprocess.CompletedProcess[str]":
        if "chown" in step.command():
            seen_at_chown.append(
                ("mode: dedicated" in config.read_text(), report.exists())
            )
        return subprocess.CompletedProcess(list(step.command()), 0, "", "")

    io, _, _ = _answers("c", "", "", "", "y")
    setup_account(
        platform="linux",
        owner="owner",
        home=tmp_path,
        io=io,
        interactive=True,
        tree=tmp_path / "tree",
        config_path=config,
        report=report,
        encrypted=None,
        execute=execute,
    )
    assert seen_at_chown == [(True, True)]
    assert "mode=create" in report.read_text()


def test_the_mode_flip_finds_the_imessage_block_not_the_first_mode_key(
    tmp_path: Path,
) -> None:
    """config.yaml is user-ordered and package-extended: a `mode:` under any
    block above `imessage:` must not be the one that gets flipped."""
    config = tmp_path / "config.yaml"
    config.write_text(
        "update:\n  mode: clean-only\nimessage:\n  enabled: true\n  mode: self\n"
    )
    assert set_dedicated_mode(config)
    assert config.read_text() == (
        "update:\n  mode: clean-only\nimessage:\n  enabled: true\n  mode: dedicated\n"
    )


def test_an_existing_account_keeps_its_real_home() -> None:
    """`existing_home` reads the account rather than guessing /Users/<user>:
    the launchd plist is placed by that value, and a wrong one loads nowhere.
    `root` is the discriminator — its home is never the guessed default."""
    assert existing_home("no-such-user-for-chief-tests") is None
    assert existing_home("root") not in (None, default_home("linux", "root"))
    assert existing_home("root") != default_home("darwin", "root")


def test_chief_status_probes_chiefs_account_not_the_owner_who_typed_it(
    tmp_path: Path,
) -> None:
    """The owner is the only one who ever types `chief status`, so resolving
    the posture user from the caller reports the owner's session as chief's."""
    report = tmp_path / "account-setup"
    report.write_text("mode=declined\nuser=owner\nhome=\nsession=none\n")
    assert chief_account(report) is None  # single-user install: caller is right
    report.write_text(f"mode=create\nuser={getpass.getuser()}\nhome=\n")
    assert chief_account(report) == (getpass.getuser(), os.getuid())
    assert chief_account(tmp_path / "absent") is None


def test_an_unreadable_encryption_probe_still_flags_a_doomed_auto_login() -> None:
    """`disk_encrypted` returns None for unknown and every caller must treat
    that as encrypted — `problems()` was the one that stayed quiet."""
    unknown = Posture("chief", UNKNOWN, "chief", "present")
    assert any("macOS ignores it" in p for p in unknown.problems())
    assert unknown.problems() == Posture("chief", ON, "chief", "present").problems()


class ScriptedRunner:
    """Per-command return codes in order; the last one repeats."""

    def __init__(self, codes: dict[str, list[int]]) -> None:
        self.calls: list[str] = []
        self._codes = codes

    def __call__(self, argv: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        joined = " ".join(argv)
        self.calls.append(joined)
        for key, codes in self._codes.items():
            if key in joined:
                code = codes.pop(0) if len(codes) > 1 else codes[0]
                return subprocess.CompletedProcess(list(argv), code, "", "err 5")
        return subprocess.CompletedProcess(list(argv), 0, "", "")


def darwin(tmp_path: Path, runner: Any) -> ServiceManager:
    return ServiceManager(
        platform="darwin",
        home=tmp_path,
        runner=runner,
        uid=501,
        sleep=lambda seconds: None,
    )


def test_darwin_reinstall_waits_for_bootout_before_bootstrapping(
    tmp_path: Path,
) -> None:
    """`bootout` returns while the old job drains; bootstrapping in that window
    fails with 5: Input/output error and leaves chief down (seen for real)."""
    runner = ScriptedRunner({"launchctl print": [0, 0, 113]})
    darwin(tmp_path, runner).install(repo_dir=tmp_path, launcher=tmp_path / "c")
    prints = [i for i, c in enumerate(runner.calls) if "launchctl print" in c]
    boot = next(i for i, c in enumerate(runner.calls) if "bootstrap" in c)
    assert len(prints) == 3 and boot > prints[-1]
    assert "kickstart" in runner.calls[-1]


def test_darwin_reinstall_retries_a_transient_bootstrap_failure(
    tmp_path: Path,
) -> None:
    runner = ScriptedRunner({"launchctl print": [113], "bootstrap": [5, 5, 0]})
    darwin(tmp_path, runner).install(repo_dir=tmp_path, launcher=tmp_path / "c")
    assert sum("bootstrap" in c for c in runner.calls) == 3
    assert "kickstart" in runner.calls[-1]


def test_darwin_reinstall_still_fails_loud_when_bootstrap_never_works(
    tmp_path: Path,
) -> None:
    runner = ScriptedRunner({"launchctl print": [113], "bootstrap": [5]})
    with pytest.raises(RuntimeError, match="bootstrap"):
        darwin(tmp_path, runner).install(repo_dir=tmp_path, launcher=tmp_path / "c")


def test_the_service_definition_can_be_written_without_starting_it(
    tmp_path: Path,
) -> None:
    """launchd cannot bootstrap into a session that does not exist yet: the
    dedicated install writes the plist and lets chief's first login load it."""
    runner = FakeRunner()
    manager = ServiceManager(platform="darwin", home=tmp_path, runner=runner, uid=502)
    manager.install(repo_dir=tmp_path, launcher=tmp_path / "chief", start=False)
    assert manager.plist_path.is_file()
    assert runner.calls == []


FAKE_CHIEF_UID = 4242


@pytest.fixture(autouse=True)
def _sealed_record_in_tmp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Point uninstall at a record under tmp_path, never the machine's own."""
    monkeypatch.setattr(lifecycle, "record_path", lambda _: _record(tmp_path))


def _record(base: Path) -> Path:
    return base / "sealed" / "account"


def _account_report(
    base: Path,
    monkeypatch: pytest.MonkeyPatch,
    user: str | None = None,
    mode: int = 0o644,
    uid: int | None = None,
) -> Path:
    """Write the sealed account record naming ``user`` (default: a made-up
    ``chief``) under ``base``.

    `chief_account` resolves the name through `pwd.getpwnam`, so passwd is
    faked: `chief` gets a made-up uid, `root` and the caller keep their real
    ones. No real account name ever lands in a record that builds
    `sudo userdel --remove <user>` steps.
    """
    uids = {"chief": FAKE_CHIEF_UID, "custom": FAKE_CHIEF_UID + 1, "root": 0}
    # On a dedicated box the suite runs AS chief: its real uid replaces the
    # made-up one only when the test names the caller on purpose.
    if user == getpass.getuser():
        uids[user] = os.getuid()
    uids.setdefault(getpass.getuser(), os.getuid())
    user = user or "chief"

    def getpwnam(name: str) -> pwd.struct_passwd:
        if name not in uids:
            raise KeyError(name)
        found = uids[name]
        return pwd.struct_passwd(
            (name, "x", found, found, "", f"/home/{name}", "/bin/sh")
        )

    monkeypatch.setattr(pwd, "getpwnam", getpwnam)
    record = _record(base)
    record.parent.mkdir(parents=True, exist_ok=True)
    record.parent.chmod(0o755)
    recorded = uids[user] if uid is None else uid
    record.write_text(f"mode=create\nuser={user}\nuid={recorded}\n")
    record.chmod(mode)
    return record


def test_uninstall_keeps_the_system_account_unless_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    _account_report(tmp_path, monkeypatch)
    said: list[str] = []
    steps = RecordingRunner()
    uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=False,
        assume_yes=True,
        confirm=lambda _: pytest.fail("must not ask with --yes"),
        say=said.append,
        execute=steps,
    )
    assert steps.steps == []
    assert any("system account kept" in line for line in said)


def test_uninstall_removes_the_account_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    _account_report(tmp_path, monkeypatch)
    steps = RecordingRunner()
    uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=False,
        assume_yes=True,
        remove_account=True,
        say=lambda _: None,
        execute=steps,
    )
    # The record goes last, once the account it names is gone: a stale one
    # would name a uid a later account could be given.
    assert [" ".join(s.command()) for s in steps.steps] == [
        "sudo userdel --remove chief",
        "sudo groupdel --force chief",
        f"sudo rm -f {_record(tmp_path)}",
    ]


def test_keep_account_skips_the_question_and_the_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--keep-account is the non-interactive "no", and had no coverage at all
    on either side of this change."""
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    _account_report(tmp_path, monkeypatch)
    said: list[str] = []
    steps = RecordingRunner()
    code = uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=False,
        assume_yes=False,
        keep_account=True,
        confirm=lambda _: pytest.fail("--keep-account already answered this"),
        say=said.append,
        execute=steps,
    )
    assert code == 0
    assert steps.steps == []
    assert any("system account kept" in line for line in said)


def test_purging_data_leaves_the_sealed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The record lives outside the tree, so --purge-data cannot strand a kept
    account with no record left to remove it by."""
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    record = _account_report(tmp_path, monkeypatch)
    uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=True,
        assume_yes=True,
        say=lambda _: None,
        execute=RecordingRunner(),
    )
    assert record.is_file()


def test_uninstall_never_touches_an_account_this_install_did_not_create(
    tmp_path: Path,
) -> None:
    """A single-user install has no dedicated account, so the question must not
    be asked — answering it yes would `userdel --remove` whatever pre-existing
    account happens to be called `chief`."""
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    said: list[str] = []
    steps = RecordingRunner()
    code = uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,  # no data/account-setup: nothing was ever created
        purge_data=False,
        assume_yes=False,
        confirm=lambda _: pytest.fail("must not ask about an absent account"),
        say=said.append,
        execute=steps,
    )
    assert code == 0
    assert steps.steps == []
    assert not any("system account chief removed." in line for line in said)


def test_purging_data_does_not_hide_the_account_from_the_same_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """--purge-data deletes data/, which is where the account report lives. Read
    it before the rmtree or the run that was told to remove the account finds
    no record of one, keeps it, and says it never existed."""
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    _account_report(tmp_path, monkeypatch)
    said: list[str] = []
    steps = RecordingRunner()
    uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=True,
        assume_yes=True,
        remove_account=True,
        say=said.append,
        execute=steps,
    )
    assert "sudo userdel --remove chief" in [" ".join(s.command()) for s in steps.steps]
    assert "system account chief removed." in said


def test_uninstall_stops_and_fails_when_a_removal_step_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """groupdel --force after a failed userdel deletes the group out from under
    an account that still exists, and a scripted uninstall reads exit 0 as
    success."""
    runner = FakeRunner()
    manager = ServiceManager(platform="linux", home=tmp_path, runner=runner, uid=1000)
    _account_report(tmp_path, monkeypatch)
    steps = RecordingRunner(fail="userdel")
    code = uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=False,
        assume_yes=True,
        remove_account=True,
        say=lambda _: None,
        execute=steps,
    )
    assert code == 1
    assert not any("groupdel" in " ".join(s.command()) for s in steps.steps)


def test_uninstall_reports_a_failed_account_removal_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = ServiceManager(
        platform="linux", home=tmp_path, runner=FakeRunner(), uid=1000
    )
    _account_report(tmp_path, monkeypatch)
    said: list[str] = []
    code = uninstall(
        service=manager,
        launcher=tmp_path / "chief",
        repo_dir=tmp_path,
        purge_data=False,
        assume_yes=True,
        remove_account=True,
        say=said.append,
        execute=RecordingRunner(fail="userdel"),
    )
    assert code == 1
    assert not any("system account chief removed" in line for line in said)
    assert any("userdel" in line and "failed" in line for line in said)


def _remove_account(
    tmp_path: Path, **overrides: Any
) -> tuple[int, list[str], RecordingRunner]:
    """Run `uninstall --remove-account --yes` against tmp_path, recording steps."""
    said: list[str] = []
    steps = RecordingRunner()
    kwargs: dict[str, Any] = {
        "service": ServiceManager(
            platform="linux", home=tmp_path, runner=FakeRunner(), uid=1000
        ),
        "launcher": tmp_path / "chief",
        "repo_dir": tmp_path,
        "purge_data": False,
        "assume_yes": True,
        "remove_account": True,
        "say": said.append,
        "execute": steps,
    }
    code = uninstall(**(kwargs | overrides))
    return code, said, steps


@pytest.mark.parametrize("mode", [0o664, 0o646])
def test_a_report_others_can_write_never_drives_userdel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
) -> None:
    """data/ belongs to chief on a dedicated box, so a report chief's group (or
    anyone) could rewrite would let the less-privileged side pick which account
    the owner's sudo deletes."""
    _account_report(tmp_path, monkeypatch, mode=mode)
    code, said, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []
    assert any("left alone" in line for line in said)


def test_a_record_under_directories_owned_by_another_account_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever owns a directory above the record can replace what is below it.
    Seen from another uid, every tmp directory here is someone else's."""
    _account_report(tmp_path, monkeypatch)
    real = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real + 1)
    code, _, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []


def test_a_record_file_owned_by_another_account_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directories all pass; only the record itself belongs to someone
    else — what a record written by chief, not root, looks like."""
    _account_report(tmp_path, monkeypatch)
    real_fstat = os.fstat

    def someone_elses(fd: int) -> os.stat_result:
        info = list(real_fstat(fd)[:10])
        info[4] = os.getuid() + 1  # st_uid
        return os.stat_result(info)

    monkeypatch.setattr(os, "fstat", someone_elses)
    code, said, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []
    assert any("could have been written by another account" in m for m in said)


@pytest.mark.parametrize("link", ["record", "parent"])
def test_a_symlinked_record_or_parent_is_not_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link: str
) -> None:
    """A link planted at the record, or at a directory above it, would let
    another account point the read at any file that happens to parse."""
    elsewhere = _account_report(tmp_path / "elsewhere", monkeypatch)
    record = _record(tmp_path)
    if link == "record":
        record.parent.mkdir(mode=0o755)
        record.symlink_to(elsewhere)
    else:
        record.parent.symlink_to(elsewhere.parent)
    code, said, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []
    assert any("left alone" in line for line in said)


def test_a_hard_linked_record_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Whoever can write the parent can hard-link any root-owned file in; a
    sealed record has exactly one name."""
    record = _account_report(tmp_path, monkeypatch)
    os.link(record, record.parent / "second-name")
    code, _, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []


def test_a_record_in_a_directory_others_can_write_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = _account_report(tmp_path, monkeypatch)
    record.parent.chmod(0o775)
    code, _, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []


def test_a_record_whose_uid_does_not_match_passwd_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A same-named account made after the record is not the one it names."""
    _account_report(tmp_path, monkeypatch, uid=FAKE_CHIEF_UID + 99)
    code, _, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []


def test_an_install_with_only_the_old_in_tree_record_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Before the sealed record, it lived in data/, which chief owns: nothing
    in it can pick an account for userdel, so uninstall says why and stops."""
    _account_report(tmp_path, monkeypatch).unlink()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "account-setup").write_text("mode=create\nuser=chief\n")
    code, said, steps = _remove_account(tmp_path)
    assert code == 1
    assert steps.steps == []
    assert any("chief could rewrite" in line for line in said)


@pytest.mark.parametrize("user", ["root", getpass.getuser()])
def test_root_and_the_caller_are_never_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    _account_report(tmp_path, monkeypatch, user=user)
    code, _, steps = _remove_account(tmp_path, assume_yes=False, confirm=lambda _: user)
    assert code == 1
    assert steps.steps == []


def test_a_custom_account_name_is_never_removed_on_yes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Any name but the default came from a file on disk: a flag is not enough."""
    _account_report(tmp_path, monkeypatch, user="custom")
    code, said, steps = _remove_account(tmp_path)
    assert code == 0
    assert steps.steps == []
    assert any("type it" in line for line in said)


@pytest.mark.parametrize(("typed", "removed"), [("custom", True), ("y", False)])
def test_a_custom_account_name_must_be_typed_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: str, removed: bool
) -> None:
    _account_report(tmp_path, monkeypatch, user="custom")
    _, _, steps = _remove_account(tmp_path, assume_yes=False, confirm=lambda _: typed)
    assert bool(steps.steps) is removed


def test_update_step_edits_only_the_update_blocks_schedule(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        'backups:\n  schedule: ""\nupdate:\n  autonomy: clean-only\n  schedule: ""\n'
    )
    io = WizardIO(say=lambda _: None)
    result = wizard_steps.update_step(
        config, io, interactive=False, env={"CHIEF_UPDATE_SCHEDULE": "0 9 * * *"}
    )
    assert result == "set"
    assert config.read_text() == (
        'backups:\n  schedule: ""\nupdate:\n  autonomy: clean-only\n'
        '  schedule: "0 9 * * *"\n'
    )


def test_the_launcher_never_rewrites_the_lockfile() -> None:
    """A rewritten uv.lock dirties the tree and blocks `chief update` (#157)."""
    launcher = (Path(__file__).parents[2] / "install.sh").read_text()
    runs = re.findall(r'"\\\$UV_BIN" run( --frozen)?', launcher)
    assert runs and all(runs), "every launcher `uv run` must pass --frozen"
