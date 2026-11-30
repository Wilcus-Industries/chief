"""A config-only restart must leave an undo behind.

`config.yaml` is gitignored, so `git reset --hard` steps past it. And a
config-only restart commits nothing, so before this it wrote no rollback
marker either — meaning that restart had no boot-failure recovery for
*anything*. The undo it needs is the newest config-history snapshot, which by
construction is the last config that booted (#301).
"""

import inspect
import json
import subprocess
from pathlib import Path

import pytest

from chief import entrypoint
from chief.config.history import restore_newest, snapshot
from chief.selfedit.recovery import (
    FAILED_CONFIG_NAME,
    MARKER_NAME,
    rollback_if_marked,
)
from tests.config.test_config_history import at, write_config
from tests.selfedit.test_selfedit import RestartSpy, git

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def marker(repo: Path, **fields: object) -> None:
    (repo / MARKER_NAME).write_text(json.dumps(fields))


def test_restore_newest_puts_the_last_booted_config_back(tmp_path: Path) -> None:
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")

    restored = restore_newest(history, config, tmp_path / "failed.yaml")

    assert restored is not None
    assert config.read_text() == "good\n"


def test_restore_newest_keeps_the_config_it_replaced(tmp_path: Path) -> None:
    """The config being rolled back may hold a hand edit the owner still
    wants; the boot failed, so it is replaced, but never simply discarded."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("hand edited but broken\n")
    failed = tmp_path / "failed.yaml"

    restore_newest(history, config, failed)

    assert failed.read_text() == "hand edited but broken\n"


def test_restore_newest_is_a_noop_when_config_already_matches(
    tmp_path: Path,
) -> None:
    config = write_config(tmp_path, "same\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    failed = tmp_path / "failed.yaml"

    assert restore_newest(history, config, failed) is None
    assert not failed.exists()


def test_restore_newest_with_no_history_does_nothing(tmp_path: Path) -> None:
    config = write_config(tmp_path, "only\n")

    assert restore_newest(tmp_path / "nope", config, tmp_path / "f.yaml") is None
    assert config.read_text() == "only\n"


def test_restored_and_failed_copies_are_no_looser_than_the_config(
    tmp_path: Path,
) -> None:
    """Both files hold ``owner_handles``. An owner who narrowed config.yaml
    after the snapshot was taken must not have it widened by the restore."""
    config = write_config(tmp_path, "good\n")
    config.chmod(0o644)
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")
    config.chmod(0o600)
    failed = tmp_path / "failed.yaml"

    restore_newest(history, config, failed)

    assert config.stat().st_mode & 0o777 == 0o600
    assert failed.stat().st_mode & 0o777 == 0o600


def test_a_restore_that_dies_mid_write_leaves_the_config_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live config is only ever replaced by a rename, so a crash before it
    cannot leave config.yaml empty or half-written."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad but whole\n")
    real_replace = __import__("os").replace

    def crash_on_config(src: Path, dst: Path) -> None:
        if Path(dst) == config:
            raise OSError("killed mid-restore")
        real_replace(src, dst)

    monkeypatch.setattr("chief.config.history.os.replace", crash_on_config)

    with pytest.raises(OSError):
        restore_newest(history, config, tmp_path / "failed.yaml")

    assert config.read_text() == "bad but whole\n"


@pytest.mark.parametrize(
    "name",
    [FAILED_CONFIG_NAME, f"{FAILED_CONFIG_NAME}.tmp", "config.yaml.tmp"],
)
def test_the_config_copies_are_gitignored(name: str) -> None:
    """They hold ``owner_handles``; the next self-edit's ``git add -A`` must
    never commit one into the published repo — including a write's temp file
    left behind by a crash."""
    result = subprocess.run(
        ["git", "-C", str(PROJECT_ROOT), "check-ignore", "-q", name],
        capture_output=True,
    )
    assert result.returncode == 0, f"{name} is not gitignored"


def test_config_only_marker_rolls_the_config_back(tmp_path: Path) -> None:
    """The whole point: nothing was committed, so there is no git undo — the
    recovery is the snapshot, and the caller must still be told to reboot."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")
    marker(tmp_path, committed=False)

    undone = rollback_if_marked(tmp_path, history)

    assert "config.yaml is back" in undone
    assert config.read_text() == "good\n"
    assert not (tmp_path / MARKER_NAME).exists()


def test_a_marker_with_nothing_to_undo_does_not_reboot(tmp_path: Path) -> None:
    """Returning True here would crash-loop: restarting into the identical
    tree and identical config reproduces the same failed boot forever."""
    config = write_config(tmp_path, "same\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    marker(tmp_path, committed=False)

    assert rollback_if_marked(tmp_path, history) == ""
    assert not (tmp_path / MARKER_NAME).exists()


def test_absent_marker_undoes_nothing(tmp_path: Path) -> None:
    assert rollback_if_marked(tmp_path, tmp_path / "history") == ""


def test_legacy_marker_without_the_new_fields_still_resets(tmp_path: Path) -> None:
    """A marker written by the previous version is on disk across exactly the
    upgrade this ships in — it must not KeyError on the boot-failure path."""
    calls: list[list[str]] = []
    marker(tmp_path, rollback_to="deadbeef", rationale="old")

    assert rollback_if_marked(tmp_path, None, calls.append)
    assert calls == [["reset", "--hard", "deadbeef"]]


def test_nothing_committed_never_resets_over_uncommitted_work(tmp_path: Path) -> None:
    """Always writing a bare ``rollback_to`` would be wrong: with nothing
    committed, a bad boot would ``reset --hard`` over work still in the tree."""
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.email", "test@test")
    git(repo, "config", "user.name", "test")
    (repo / "notes.txt").write_text("committed\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "initial")
    head = git(repo, "rev-parse", "HEAD").strip()
    (repo / "notes.txt").write_text("uncommitted work\n")
    marker(repo, rollback_to=head, committed=False)

    assert rollback_if_marked(repo, tmp_path / "no-history") == ""
    assert (repo / "notes.txt").read_text() == "uncommitted work\n"


def test_both_halves_undo_and_are_both_reported(tmp_path: Path) -> None:
    """A restart that changed code *and* config must undo both, and the text
    the owner is shown must name both — it used to claim only the commit."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True)

    undone = rollback_if_marked(tmp_path, history, lambda args: None)

    assert "cafe1234" in undone and "config.yaml is back" in undone
    assert config.read_text() == "good\n"


def test_a_failed_git_reset_still_lets_the_config_half_run(tmp_path: Path) -> None:
    """The marker is already consumed, so an exception here would spend the
    seatbelt and undo nothing — while the config may be the actual culprit."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True)

    def explode(args: list[str]) -> None:
        raise subprocess.CalledProcessError(1, args)

    undone = rollback_if_marked(tmp_path, history, explode)

    assert "cafe1234" not in undone
    assert "config.yaml is back" in undone
    assert config.read_text() == "good\n"


def test_a_restore_that_cannot_write_does_not_replace_the_boot_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk must not turn a recoverable boot failure into a crash the
    caller cannot even report — same reasoning as the snapshot side."""
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("bad\n")
    marker(tmp_path, committed=False)

    def full_disk(*args: object) -> Path:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.recovery.restore_newest", full_disk)

    assert rollback_if_marked(tmp_path, history) == ""


def test_the_config_that_failed_is_kept_where_the_owner_is_told(
    tmp_path: Path,
) -> None:
    config = write_config(tmp_path, "good\n")
    history = tmp_path / "history"
    snapshot(config, history, at(1))
    config.write_text("hand edited but broken\n")
    marker(tmp_path, committed=False)

    undone = rollback_if_marked(tmp_path, history)

    assert FAILED_CONFIG_NAME in undone
    assert (tmp_path / FAILED_CONFIG_NAME).read_text() == "hand edited but broken\n"


def test_the_history_only_holds_configs_that_booted(tmp_path: Path) -> None:
    """The whole basis for restoring the *newest* entry rather than the
    second-to-last: entrypoint snapshots strictly after the healthcheck, so a
    config that failed to boot never reaches the directory at all."""
    source = inspect.getsource(entrypoint.amain)
    assert source.index("clear_marker(repo_root)") < source.index("record_config(")
    assert "rollback_if_marked" in source[: source.index("clear_marker(repo_root)")]


async def test_a_failed_boot_with_no_snapshot_does_not_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No history and nothing committed: nothing to undo, so the boot failure
    propagates instead of rebooting into the same failure forever."""
    import chief.boot.app

    (tmp_path / "config.yaml").write_text("{}\n")
    marker(tmp_path, committed=False)

    async def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("boot exploded")

    restarted = RestartSpy()
    monkeypatch.setattr(chief.boot.app, "build_app", boom)
    monkeypatch.setattr(entrypoint, "restart_daemon", restarted)
    monkeypatch.chdir(tmp_path)

    with pytest.raises(RuntimeError):
        await entrypoint.amain()

    assert not restarted.called
    assert (tmp_path / "config.yaml").read_text() == "{}\n"
    assert not (tmp_path / FAILED_CONFIG_NAME).exists()
