"""A config-only restart must leave an undo behind.

`config.yaml` is gitignored, so `git reset --hard` steps past it. And a
config-only restart commits nothing, so before this it wrote no rollback
marker either — meaning that restart had no boot-failure recovery for
*anything*. The undo it needs is the config-history snapshot the running
daemon booted on, recorded in the marker (#301).
"""

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chief import entrypoint
from chief.audit import AuditLog
from chief.config_history import (
    FAILED_DIR,
    booted_snapshot,
    restore_snapshot,
    snapshot,
    snapshots,
)
from chief.selfedit.notice import (
    RestartNotice,
    take_restart_notice,
    write_restart_notice,
)
from chief.selfedit.pipeline import SelfEditPipeline
from chief.selfedit.recovery import MARKER_NAME
from chief.selfedit.rollback import rollback_if_marked
from tests.selfedit.test_selfedit import RestartSpy, git
from tests.test_config_history import MOMENT, at, write_config


def marker(repo: Path, **fields: object) -> None:
    (repo / MARKER_NAME).write_text(json.dumps(fields))


def booted(tmp_path: Path, text: str = "good\n") -> tuple[Path, Path, Path]:
    """A box that booted on ``text``: its config, history and that snapshot."""
    config = write_config(tmp_path, text)
    history = tmp_path / "data" / "config-history"
    written = snapshot(config, history, at(1))
    assert written is not None
    return config, history, written


def failed_copies(tmp_path: Path) -> list[Path]:
    return sorted((tmp_path / "data" / FAILED_DIR).glob("*.yaml"))


def make_repo(root: Path) -> Path:
    root.mkdir()
    git(root, "init", "-b", "main")
    git(root, "config", "user.email", "test@test")
    git(root, "config", "user.name", "test")
    (root / "notes.txt").write_text("committed\n")
    (root / ".gitignore").write_text("/config.yaml\n")
    git(root, "add", "-A")
    git(root, "commit", "-m", "initial")
    return root


# --- config_history: picking and restoring a snapshot ----------------------


def test_restore_puts_the_snapshot_back(tmp_path: Path) -> None:
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")

    kept = restore_snapshot(
        good, config, tmp_path / "failed", tmp_path / "data", MOMENT
    )

    assert kept is not None
    assert config.read_text() == "good\n"


def test_restore_keeps_the_config_it_replaced(tmp_path: Path) -> None:
    """The config being rolled back may hold a hand edit the owner still
    wants; the boot failed, so it is replaced, but never simply discarded."""
    config, history, good = booted(tmp_path)
    config.write_text("hand edited but broken\n")

    kept = restore_snapshot(good, config, tmp_path / "f", tmp_path / "data", MOMENT)

    assert kept is not None
    assert kept.read_text() == "hand edited but broken\n"


def test_a_second_rollback_never_overwrites_the_first_kept_copy(
    tmp_path: Path,
) -> None:
    config, history, good = booted(tmp_path)
    failed = tmp_path / "failed"
    config.write_text("first hand edit\n")
    first = restore_snapshot(good, config, failed, tmp_path / "data", MOMENT)
    config.write_text("second hand edit\n")
    second = restore_snapshot(good, config, failed, tmp_path / "data", MOMENT)

    assert first is not None and second is not None and first != second
    assert first.read_text() == "first hand edit\n"
    assert second.read_text() == "second hand edit\n"


def test_restore_is_a_noop_when_config_already_matches(tmp_path: Path) -> None:
    config, history, good = booted(tmp_path, "same\n")
    failed = tmp_path / "failed"

    assert restore_snapshot(good, config, failed, tmp_path / "data", MOMENT) is None
    assert not failed.exists()


def test_restored_and_failed_copies_are_no_looser_than_the_config(
    tmp_path: Path,
) -> None:
    """Both files hold ``owner_handles``. An owner who narrowed config.yaml
    after the snapshot was taken must not have it widened by the restore."""
    config = write_config(tmp_path, "good\n")
    config.chmod(0o644)
    good = snapshot(config, tmp_path / "history", at(1))
    assert good is not None
    config.write_text("bad\n")
    config.chmod(0o600)

    kept = restore_snapshot(good, config, tmp_path / "f", tmp_path / "data", MOMENT)

    assert kept is not None
    assert config.stat().st_mode & 0o777 == 0o600
    assert kept.stat().st_mode & 0o777 == 0o600


def test_a_restore_that_dies_mid_write_leaves_the_config_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live config is only ever replaced by a rename, so a crash before it
    cannot leave config.yaml empty or half-written."""
    config, history, good = booted(tmp_path)
    config.write_text("bad but whole\n")
    real_replace = os.replace

    def crash_on_config(src: Path, dst: Path) -> None:
        if Path(dst) == config:
            raise OSError("killed mid-restore")
        real_replace(src, dst)

    monkeypatch.setattr("chief.config_history.os.replace", crash_on_config)

    with pytest.raises(OSError):
        restore_snapshot(good, config, tmp_path / "f", tmp_path / "data", MOMENT)

    assert config.read_text() == "bad but whole\n"


def test_every_temp_file_of_a_restore_is_under_a_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crash can leave a temp file behind. Under ``data/`` it is ignored by
    every version of .gitignore — including one a ``reset --hard`` just rewound
    to — so the next ``git add -A`` can never commit the handles it holds."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    sources: list[Path] = []
    real_replace = os.replace

    def spy(src: Path, dst: Path) -> None:
        sources.append(Path(src))
        real_replace(src, dst)

    monkeypatch.setattr("chief.config_history.os.replace", spy)

    restore_snapshot(
        good, config, tmp_path / "data" / FAILED_DIR, tmp_path / "data", MOMENT
    )

    assert len(sources) == 2
    assert all(src.is_relative_to(tmp_path / "data") for src in sources)


def test_only_stamped_files_are_snapshots(tmp_path: Path) -> None:
    """A hand-copied ``known-good.yaml`` sorts after every timestamp; taken as
    a snapshot it would be restored, and would block real ones as a dupe."""
    config, history, good = booted(tmp_path, "one\n")
    (history / "known-good.yaml").write_text("two\n")

    assert snapshots(history) == [good]
    config.write_text("two\n")
    assert snapshot(config, history, at(2)) is not None


def test_the_booted_snapshot_is_found_by_content_not_position(
    tmp_path: Path,
) -> None:
    """A future-stamped entry sorts last forever; "the newest file" would then
    be a config this daemon never ran."""
    config, history, good = booted(tmp_path, "running\n")
    (history / "2099-01-01T00-00-00Z.yaml").write_text("from the future\n")

    assert booted_snapshot(history, b"running\n") == good
    assert booted_snapshot(history, b"never recorded\n") is None


# --- recovery: the marker drives the undo -----------------------------------


def test_config_only_marker_rolls_the_config_back(tmp_path: Path) -> None:
    """The whole point: nothing was committed, so there is no git undo — the
    recovery is the snapshot, and the caller must still be told to reboot."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))

    undone = rollback_if_marked(tmp_path)

    assert "config.yaml is back" in undone
    assert config.read_text() == "good\n"
    assert not (tmp_path / MARKER_NAME).exists()


def test_the_marker_snapshot_wins_over_the_callers_history(tmp_path: Path) -> None:
    """The new config may move ``db_path``; the caller's guess at the history
    then points somewhere empty, but the marker names the real file."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))

    rollback_if_marked(tmp_path, tmp_path / "elsewhere" / "config-history")

    assert config.read_text() == "good\n"


def test_a_marker_naming_no_snapshot_leaves_the_config(tmp_path: Path) -> None:
    """The running config was never recorded, so no file is known to be the
    one it booted on — restoring "the newest" could be the wrong config."""
    config, history, good = booted(tmp_path)
    config.write_text("unrecorded\n")
    marker(tmp_path, committed=False, config_snapshot=None)

    assert rollback_if_marked(tmp_path, history) == ""
    assert config.read_text() == "unrecorded\n"


def test_a_marker_with_nothing_to_undo_does_not_reboot(tmp_path: Path) -> None:
    """A truthy return here would crash-loop: restarting into the identical
    tree and identical config reproduces the same failed boot forever."""
    config, history, good = booted(tmp_path, "same\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))

    assert rollback_if_marked(tmp_path) == ""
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


def test_legacy_marker_falls_back_to_the_newest_snapshot(tmp_path: Path) -> None:
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="deadbeef")

    undone = rollback_if_marked(tmp_path, history, lambda args: None)

    assert "config.yaml is back" in undone
    assert config.read_text() == "good\n"


def test_a_legacy_marker_with_no_history_undoes_no_config(tmp_path: Path) -> None:
    config = write_config(tmp_path, "only\n")
    marker(tmp_path, committed=False)

    assert rollback_if_marked(tmp_path, tmp_path / "nope") == ""
    assert config.read_text() == "only\n"


def test_nothing_committed_never_resets_over_uncommitted_work(tmp_path: Path) -> None:
    """Always writing a bare ``rollback_to`` would be wrong: with nothing
    committed, a bad boot would ``reset --hard`` over work still in the tree."""
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD").strip()
    (repo / "notes.txt").write_text("uncommitted work\n")
    marker(repo, rollback_to=head, committed=False, config_snapshot=None)

    assert rollback_if_marked(repo, tmp_path / "no-history") == ""
    assert (repo / "notes.txt").read_text() == "uncommitted work\n"


def test_both_halves_undo_and_are_both_reported(tmp_path: Path) -> None:
    """A restart that changed code *and* config must undo both, and the text
    the owner is shown must name both — it used to claim only the commit."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=str(good))

    undone = rollback_if_marked(tmp_path, None, lambda args: None)

    assert "cafe1234" in undone and "config.yaml is back" in undone
    assert config.read_text() == "good\n"


def test_a_failed_git_reset_still_lets_the_config_half_run(tmp_path: Path) -> None:
    """A git failure must not skip the config half, which may be the actual
    culprit."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=str(good))

    def explode(args: list[str]) -> None:
        raise subprocess.CalledProcessError(1, args)

    undone = rollback_if_marked(tmp_path, None, explode)

    assert "cafe1234" not in undone
    assert "config.yaml is back" in undone
    assert config.read_text() == "good\n"


def test_a_crash_mid_undo_leaves_the_marker_for_the_next_boot(
    tmp_path: Path,
) -> None:
    """The undo is idempotent; consuming the marker first would let a crash
    part-way through spend the seatbelt with nothing undone."""
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=None)

    def crash(args: list[str]) -> None:
        raise RuntimeError("killed")

    with pytest.raises(RuntimeError):
        rollback_if_marked(tmp_path, None, crash)

    assert (tmp_path / MARKER_NAME).exists()


def test_a_restore_that_cannot_write_does_not_replace_the_boot_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk must not turn a recoverable boot failure into a crash the
    caller cannot even report — same reasoning as the snapshot side."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))

    def full_disk(*args: object) -> Path:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", full_disk)

    assert rollback_if_marked(tmp_path) == ""


def test_the_config_that_failed_is_kept_where_the_owner_is_told(
    tmp_path: Path,
) -> None:
    config, history, good = booted(tmp_path)
    config.write_text("hand edited but broken\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))

    undone = rollback_if_marked(tmp_path)

    [kept] = failed_copies(tmp_path)
    assert str(kept.relative_to(tmp_path)) in undone
    assert kept.read_text() == "hand edited but broken\n"


def test_a_reset_git_refuses_keeps_the_code_half_owed(tmp_path: Path) -> None:
    """A stale ``.git/index.lock`` makes the reset fail. Deleting the marker
    anyway would leave the bad commit to relaunch forever with no undo; kept,
    the next boot finishes the job once git is free again."""
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD").strip()
    (repo / "notes.txt").write_text("bad code\n")
    git(repo, "commit", "-am", "self-edit: bad")
    marker(repo, rollback_to=head, committed=True, config_snapshot=None)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")

    assert rollback_if_marked(repo) == ""

    owed = json.loads((repo / MARKER_NAME).read_text())
    bad = git(repo, "rev-parse", "HEAD").strip()
    assert owed == {
        "rollback_to": head,
        "committed": True,
        "head": bad,
        "config_snapshot": None,
    }
    lock.unlink()
    assert head in rollback_if_marked(repo)
    assert (repo / "notes.txt").read_text() == "committed\n"
    assert not (repo / MARKER_NAME).exists()


def owe_a_reset(tmp_path: Path) -> tuple[Path, str]:
    """A bad commit whose reset a stale ``index.lock`` blocked: still owed."""
    repo = make_repo(tmp_path / "repo")
    (repo / "other.txt").write_text("other\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "second file")
    good = git(repo, "rev-parse", "HEAD").strip()
    (repo / "notes.txt").write_text("bad code\n")
    git(repo, "commit", "-am", "self-edit: bad")
    marker(repo, rollback_to=good, committed=True, config_snapshot=None)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    assert rollback_if_marked(repo) == ""
    lock.unlink()
    return repo, good


def test_a_retried_reset_never_rewinds_a_commit_made_since(tmp_path: Path) -> None:
    """The owner fixed the box by hand before the next relaunch; the owed
    reset is for a HEAD that is gone, so it is dropped, not run over them."""
    repo, good = owe_a_reset(tmp_path)
    (repo / "notes.txt").write_text("owner's fix\n")
    git(repo, "commit", "-am", "owner fix")
    fixed = git(repo, "rev-parse", "HEAD").strip()

    assert rollback_if_marked(repo) == ""

    assert git(repo, "rev-parse", "HEAD").strip() == fixed
    assert (repo / "notes.txt").read_text() == "owner's fix\n"
    assert not (repo / MARKER_NAME).exists()


def test_a_retried_reset_never_overwrites_an_uncommitted_edit(
    tmp_path: Path,
) -> None:
    repo, good = owe_a_reset(tmp_path)
    (repo / "notes.txt").write_text("owner is mid-fix\n")

    bad = git(repo, "rev-parse", "HEAD").strip()

    assert rollback_if_marked(repo) == ""

    assert (repo / "notes.txt").read_text() == "owner is mid-fix\n"
    # Still owed for the same HEAD: dropped only once the owner commits.
    owed = json.loads((repo / MARKER_NAME).read_text())
    assert owed["rollback_to"] == good and owed["head"] == bad


def test_a_retry_while_git_is_still_locked_keeps_the_undo_owed(
    tmp_path: Path,
) -> None:
    """The relaunch comes seconds later, often with the lock still there; a
    failed retry dropping the undo would leave nothing for when it clears."""
    repo = make_repo(tmp_path / "repo")
    good = git(repo, "rev-parse", "HEAD").strip()
    (repo / "notes.txt").write_text("bad code\n")
    git(repo, "commit", "-am", "self-edit: bad")
    bad = git(repo, "rev-parse", "HEAD").strip()
    marker(repo, rollback_to=good, committed=True, config_snapshot=None)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    assert rollback_if_marked(repo) == ""

    assert rollback_if_marked(repo) == ""

    owed = json.loads((repo / MARKER_NAME).read_text())
    assert owed["rollback_to"] == good and owed["head"] == bad
    lock.unlink()
    assert good in rollback_if_marked(repo)
    assert (repo / "notes.txt").read_text() == "committed\n"


def test_a_reset_already_done_is_not_redone_on_the_next_failed_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept marker could not be rewritten, so the next failed boot finds
    the old one. HEAD is already on its target: reporting the code as rolled
    back again would re-exec forever."""
    repo = make_repo(tmp_path / "repo")
    good = git(repo, "rev-parse", "HEAD").strip()
    config = repo / "config.yaml"
    config.write_text("good\n")
    snap = snapshot(config, repo / "data" / "config-history", at(1))
    config.write_text("bad\n")
    (repo / "notes.txt").write_text("bad code\n")
    git(repo, "commit", "-am", "self-edit: bad")
    marker(repo, rollback_to=good, committed=True, config_snapshot=str(snap))

    def full_disk(*args: object, **kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", full_disk)
    monkeypatch.setattr("chief.selfedit.rollback.write_private", full_disk)
    assert good in rollback_if_marked(repo)

    assert rollback_if_marked(repo) == ""
    assert git(repo, "rev-parse", "HEAD").strip() == good


def test_a_git_that_cannot_run_still_lets_the_config_half_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=str(good))

    def hung(*args: object, **kwargs: object) -> None:
        raise subprocess.TimeoutExpired(["git"], 60)

    monkeypatch.setattr("chief.selfedit.rollback.run_git", hung)

    assert "config.yaml is back" in rollback_if_marked(tmp_path, None, lambda a: None)
    assert config.read_text() == "good\n"


def test_a_retried_reset_keeps_an_edit_to_an_untouched_file(tmp_path: Path) -> None:
    repo, good = owe_a_reset(tmp_path)
    (repo / "other.txt").write_text("owner's note\n")

    assert good in rollback_if_marked(repo)

    assert git(repo, "rev-parse", "HEAD").strip() == good
    assert (repo / "notes.txt").read_text() == "committed\n"
    assert (repo / "other.txt").read_text() == "owner's note\n"


def test_a_marker_that_cannot_be_rewritten_stays_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A full disk while rewriting the owed marker must neither raise out of
    the boot handler (skipping the notice and the re-exec) nor leave a
    truncated marker; the old one is whole, and repeating it is safe."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=str(good))
    before = (tmp_path / MARKER_NAME).read_text()

    def full_disk(*args: object, **kwargs: object) -> None:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", full_disk)
    monkeypatch.setattr(Path, "write_text", full_disk)
    monkeypatch.setattr("chief.config_history.os.replace", full_disk)

    assert "cafe1234" in rollback_if_marked(tmp_path, None, lambda args: None)
    assert (tmp_path / MARKER_NAME).read_text() == before


def test_an_unreadable_marker_undoes_nothing_and_does_not_raise(
    tmp_path: Path,
) -> None:
    (tmp_path / MARKER_NAME).write_text("")

    assert rollback_if_marked(tmp_path) == ""


def test_a_restore_that_hits_a_full_disk_keeps_the_config_half_owed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))
    real = restore_snapshot

    def full_disk(*args: object) -> Path:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", full_disk)
    assert rollback_if_marked(tmp_path) == ""

    owed = json.loads((tmp_path / MARKER_NAME).read_text())
    assert owed == {"committed": False, "config_snapshot": str(good)}
    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", real)
    assert "config.yaml is back" in rollback_if_marked(tmp_path)
    assert config.read_text() == "good\n"
    assert not (tmp_path / MARKER_NAME).exists()


def test_only_the_half_still_owed_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reset went through, so a retry must not reset again over whatever
    the tree holds by then — only the config half is still owed."""
    config, history, good = booted(tmp_path)
    config.write_text("bad\n")
    marker(tmp_path, rollback_to="cafe1234", committed=True, config_snapshot=str(good))

    def full_disk(*args: object) -> Path:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.rollback.restore_snapshot", full_disk)

    assert "cafe1234" in rollback_if_marked(tmp_path, None, lambda args: None)
    owed = json.loads((tmp_path / MARKER_NAME).read_text())
    assert owed == {"committed": False, "config_snapshot": str(good)}


@pytest.mark.parametrize(
    "named",
    [
        "outside.yaml",
        "config-history/known-good.yaml",
        "elsewhere/2026-08-18T14-22-01Z.yaml",
    ],
)
def test_a_marker_snapshot_outside_the_history_is_not_restored(
    tmp_path: Path, named: str
) -> None:
    config = write_config(tmp_path, "current\n")
    target = tmp_path / named
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("something else\n")
    marker(tmp_path, committed=False, config_snapshot=str(target))

    assert rollback_if_marked(tmp_path) == ""
    assert config.read_text() == "current\n"


def renames(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, Path]]:
    """Record each (temp file, destination) rename config_history makes."""
    moves: list[tuple[Path, Path]] = []
    real_replace = os.replace

    def spy(src: Path, dst: Path) -> None:
        moves.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr("chief.config_history.os.replace", spy)
    return moves


def test_recovery_writes_its_temp_files_under_the_repo_data_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live config's temp file lands in ``repo_root/data``: ignored by
    every .gitignore, on the same filesystem as config.yaml."""
    repo = tmp_path / "repo"
    repo.mkdir()
    config = write_config(repo, "good\n")
    good = snapshot(config, tmp_path / "elsewhere" / "config-history", at(1))
    assert good is not None
    config.write_text("bad\n")
    marker(repo, committed=False, config_snapshot=str(good))
    moves = renames(monkeypatch)

    rollback_if_marked(repo)

    [config_tmp] = [src for src, dst in moves if dst == config.resolve()]
    assert config_tmp.parent == repo / "data"


def test_recovery_writes_through_a_config_linked_from_outside_the_repo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The link stays and its target gets the snapshot back, by a temp file
    beside the target: the repo's ``data/`` may be another filesystem, and a
    rename cannot cross one."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "dotfiles").mkdir()
    target = write_config(tmp_path / "dotfiles", "good\n").resolve()
    config = repo / "config.yaml"
    config.symlink_to(target)
    good = snapshot(config, tmp_path / "elsewhere" / "config-history", at(1))
    assert good is not None
    target.write_text("bad\n")
    marker(repo, committed=False, config_snapshot=str(good))
    moves = renames(monkeypatch)

    rollback_if_marked(repo)

    assert config.is_symlink()
    assert target.read_text() == "good\n"
    [config_tmp] = [src for src, dst in moves if dst == target]
    assert config_tmp.parent == target.parent


def test_the_history_only_holds_configs_that_booted(tmp_path: Path) -> None:
    """The basis for trusting a snapshot as a known-good config: entrypoint
    snapshots strictly after the healthcheck, so a config that failed to boot
    never reaches the directory at all."""
    source = inspect.getsource(entrypoint.amain)
    assert source.index("clear_marker(repo_root)") < source.index("record_config(")
    assert "rollback_if_marked" in source[: source.index("clear_marker(repo_root)")]


@pytest.mark.parametrize("module", ["chief.selfedit.rollback", "chief.entrypoint"])
def test_the_rollback_path_does_not_import_the_config_package(module: str) -> None:
    """A self-edit that breaks ``chief.config`` must still roll back, so nothing
    that runs before the boot-failure handler may import it."""
    probe = (
        f"import sys, {module}; "
        "print(sorted(m for m in sys.modules if m.split('.')[:2] == "
        "['chief', 'config']))"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"


# --- pipeline: what the marker records --------------------------------------


def pipeline_for(repo: Path, tmp_path: Path, history: Path | None) -> SelfEditPipeline:
    return SelfEditPipeline(
        repo,
        AuditLog(tmp_path / "audit.jsonl"),
        RestartSpy(),
        checks=(("true",),),
        validate_config=lambda: None,
        config_history=history,
    )


async def test_the_marker_names_the_snapshot_this_daemon_booted_on(
    tmp_path: Path,
) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "config.yaml").write_text("running\n")
    history = tmp_path / "data" / "config-history"
    good = snapshot(repo / "config.yaml", history, at(1))
    (history / "2099-01-01T00-00-00Z.yaml").write_text("from the future\n")
    pipeline = pipeline_for(repo, tmp_path, history)
    (repo / "config.yaml").write_text("changed before the restart\n")

    await pipeline.restart("reload config")

    record = json.loads((repo / MARKER_NAME).read_text())
    assert record["config_snapshot"] == str(good)


async def test_a_second_restart_keeps_the_first_ones_code_undo(
    tmp_path: Path,
) -> None:
    """Restart A commits and waits for turns to drain; restart B then finds
    nothing to commit. B's marker must not replace A's, or the bad commit
    boots with no reset owed and the daemon stays down on it."""
    repo = make_repo(tmp_path / "repo")
    before = git(repo, "rev-parse", "HEAD").strip()
    pipeline = pipeline_for(repo, tmp_path, None)
    (repo / "notes.txt").write_text("bad code\n")
    await pipeline.restart("first", confirm=True)
    await pipeline.restart("second, nothing to commit")

    record = json.loads((repo / MARKER_NAME).read_text())
    assert record["committed"] is True
    assert record["rollback_to"] == before

    assert rollback_if_marked(repo)
    assert (repo / "notes.txt").read_text() == "committed\n"


async def test_a_stale_marker_from_the_previous_boot_is_not_merged(
    tmp_path: Path,
) -> None:
    """Adapters serve before boot clears the marker; a restart in that window
    must not inherit the last boot's ``rollback_to`` and rewind past a healthy
    commit."""
    repo = make_repo(tmp_path / "repo")
    head = git(repo, "rev-parse", "HEAD").strip()
    marker(repo, rollback_to="stale", committed=True)

    await pipeline_for(repo, tmp_path, None).restart("reload")

    record = json.loads((repo / MARKER_NAME).read_text())
    assert record["rollback_to"] == head
    assert record["committed"] is False


async def test_an_unrecorded_booted_config_is_recorded_for_the_marker(
    tmp_path: Path,
) -> None:
    """This boot's snapshot write failed, or the restart beat it: the pipeline
    still holds the booted bytes, so it records them rather than leave the
    restart with no config undo."""
    repo = make_repo(tmp_path / "repo")
    (repo / "config.yaml").write_text("running\n")
    history = tmp_path / "data" / "config-history"
    pipeline = pipeline_for(repo, tmp_path, history)

    await pipeline.restart("reload config")

    named = Path(json.loads((repo / MARKER_NAME).read_text())["config_snapshot"])
    assert named in snapshots(history)
    assert named.read_text() == "running\n"
    assert named.stat().st_mode & 0o777 == 0o600


async def test_a_restart_with_no_config_undo_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = make_repo(tmp_path / "repo")
    (repo / "config.yaml").write_text("running\n")
    pipeline = pipeline_for(repo, tmp_path, tmp_path / "data" / "config-history")

    def full_disk(*args: object) -> Path:
        raise OSError("no space left on device")

    monkeypatch.setattr("chief.selfedit.pipeline.booted_snapshot", full_disk)
    monkeypatch.setattr("chief.selfedit.pipeline.record_snapshot", full_disk)

    result = await pipeline.restart("reload config")

    assert "restarting" in result
    assert "config.yaml has no undo" in result
    assert json.loads((repo / MARKER_NAME).read_text())["config_snapshot"] is None


# --- through the real boot ---------------------------------------------------


async def test_a_failed_boot_after_a_config_change_restores_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end through ``amain``: a config that loads but takes the boot
    down is put back, the daemon re-execs, and the owner is told."""
    import chief.boot.app

    monkeypatch.chdir(tmp_path)
    config, history, good = booted(tmp_path, "{}\n")
    config.write_text("shell_timeout_seconds: 7\n")
    marker(tmp_path, committed=False, config_snapshot=str(good))
    write_restart_notice(tmp_path, RestartNotice("cli", "cli:t", "tweak"))

    async def boom(*args: object, **kwargs: object) -> object:
        raise RuntimeError("boot exploded")

    restarted = RestartSpy()
    monkeypatch.setattr(chief.boot.app, "build_app", boom)
    monkeypatch.setattr(entrypoint, "restart_daemon", restarted)

    with pytest.raises(RuntimeError, match="boot exploded"):
        await entrypoint.amain()

    assert restarted.called
    assert config.read_text() == "{}\n"
    notice = take_restart_notice(tmp_path)
    assert notice is not None
    assert notice.text().startswith("⚠️ restart failed — the restart did not boot")
    assert "config.yaml is back" in notice.text()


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
    assert failed_copies(tmp_path) == []
