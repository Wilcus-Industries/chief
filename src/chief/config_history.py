"""Timestamped copies of every ``config.yaml`` that booted healthy.

The self-edit seatbelt is git, and git can only restore what it tracks.
``config.yaml`` is gitignored — it holds ``owner_handles`` and this repo is
published, so tracking it would push the owner's handles upstream — which
leaves a bad config write with **no undo at all**: it is absent from
``git status``, never enters the commit, and ``git reset --hard`` steps right
past it.

This is the recovery path git cannot provide, kept deliberately dumber than
git: plain files in a directory, so ``ls`` is the history, ``diff`` is the
diff, and ``cp`` is the restore. No repo, no index, nothing to learn.

Written where the boot healthcheck passes, so the directory holds only configs
that actually came all the way up — a config too broken to boot never enters
the history it would have to be recovered from. A snapshot is skipped when the
content matches the newest one already there, which makes the directory a
record of every *change* rather than of every restart.

Stdlib only, and outside the ``chief.config`` package on purpose: the
boot-failure rollback restores from here, so a self-edit that breaks the config
loader must not be able to break the undo too.
"""

import os
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

#: Snapshots kept before the oldest are trimmed. Config moves rarely (this
#: only writes on a *change*), so this is many changes deep, not many days.
KEEP = 20

#: Colons are not portable in filenames; dashes keep the stamp sortable, which
#: is what makes plain name order the same as write order.
STAMP_FORMAT = "%Y-%m-%dT%H-%M-%SZ"

#: The history's directory name under the data dir. One name, so the boot that
#: writes snapshots and the boot that restores from them cannot drift apart.
HISTORY_DIR = "config-history"

#: Under the data dir beside the history: each config a failed boot was rolled
#: back *from*, one file per rollback, never overwritten.
FAILED_DIR = "config-failed"


def snapshots(history_dir: Path) -> list[Path]:
    """List the snapshots in a history directory.

    Args:
        history_dir: The history directory; may not exist.

    Returns:
        Every file named by :data:`STAMP_FORMAT`, oldest first. Anything else
        in the directory (a hand-copied ``known-good.yaml``) is not a snapshot.
    """
    if not history_dir.is_dir():
        return []
    return sorted(path for path in history_dir.glob("*.yaml") if _is_stamped(path))


def booted_snapshot(history_dir: Path, config: bytes) -> Path | None:
    """Find the newest snapshot holding exactly ``config``.

    Args:
        history_dir: The history directory; may not exist.
        config: The config the running daemon booted on.

    Returns:
        The snapshot, or ``None`` when that config was never recorded.
    """
    # By content, not by position: a future-stamped entry or a failed snapshot
    # write makes "the last file" a config this daemon never ran.
    for path in reversed(snapshots(history_dir)):
        if path.read_bytes() == config:
            return path
    return None


def restore_snapshot(
    snapshot_path: Path,
    config_path: Path,
    failed_dir: Path,
    scratch_dir: Path | None,
    now: datetime,
) -> Path | None:
    """Put a snapshot back as the live config, keeping the config it replaces.

    The replaced config is kept as a new file in ``failed_dir``, never
    overwriting an earlier one. Both files are written no looser than the live
    config, and each lands by an atomic rename, so an interrupted restore leaves
    the old file whole.

    Args:
        snapshot_path: The snapshot to restore.
        config_path: The live ``config.yaml``; if a symlink, its target is
            restored and the link kept.
        failed_dir: Where the replaced config is kept; created if absent.
        scratch_dir: Where the live config's temp file is written: gitignored
            and on the filesystem of the file ``config_path`` resolves to.
            None puts it beside that file.
        now: The timestamp for the kept copy's name.

    Returns:
        The kept copy, or ``None`` when the config already matches the
        snapshot and nothing was written.

    Raises:
        OSError: A file could not be read or written.
    """
    restored = snapshot_path.read_bytes()
    mode = snapshot_path.stat().st_mode & 0o777
    current = config_path.read_bytes() if config_path.is_file() else b""
    if current == restored:
        return None
    if config_path.is_file():
        # The narrower of the two: an owner who ran ``chmod 600 config.yaml``
        # must not have it widened again by a snapshot taken before they did.
        mode &= config_path.stat().st_mode & 0o777
    # Kept, not discarded: it may hold a hand edit the owner still wants.
    kept = _unused_name(failed_dir, now.strftime(STAMP_FORMAT))
    write_private(kept, current, mode)
    write_private(config_path, restored, mode, scratch_dir)
    return kept


def snapshot(config_path: Path, history_dir: Path, now: datetime) -> Path | None:
    """Copy a config into the history, unless it is already the newest.

    Args:
        config_path: The config file to copy.
        history_dir: Where snapshots are kept; created if absent.
        now: The timestamp for the new snapshot's name.

    Returns:
        The file written, or None when there was no config to copy or it had
        not changed.
    """
    if not config_path.is_file():
        return None
    # Bytes, not text: a hand-edited config with a stray non-UTF-8 byte must not
    # raise on the boot path (#220). Writing the bytes already read, rather
    # than copying the file, keeps the snapshot exactly what was compared and
    # avoids ``copyfile``'s mode handling, which would widen a ``chmod 600``.
    return record_snapshot(
        config_path.read_bytes(),
        config_path.stat().st_mode & 0o777,
        history_dir,
        now,
    )


def record_snapshot(
    config: bytes, mode: int, history_dir: Path, now: datetime
) -> Path | None:
    """Record config bytes in the history, unless they are already the newest.

    Args:
        config: The config's bytes.
        mode: The permission bits for the snapshot.
        history_dir: Where snapshots are kept; created if absent.
        now: The timestamp for the new snapshot's name.

    Returns:
        The file written, or None when the newest snapshot already holds it.
    """
    kept = snapshots(history_dir)
    if kept and kept[-1].read_bytes() == config:
        return None
    history_dir.mkdir(parents=True, exist_ok=True)
    # ponytail: same-second boots collide on the name and the later wins.
    # Two *distinct* configs booting inside one second is not a real case;
    # add a counter suffix if it ever becomes one.
    written = history_dir / f"{now.strftime(STAMP_FORMAT)}.yaml"
    write_private(written, config, mode)
    # Skip the file just written: a box that boots with its clock set ahead
    # leaves a future-stamped entry sorting last forever, and once KEEP of
    # them exist this loop would otherwise unlink the live snapshot.
    for stale in snapshots(history_dir)[:-KEEP]:
        if stale != written:
            stale.unlink()
    return written


def is_snapshot(path: Path) -> bool:
    """Tell whether a path names a snapshot in a config-history directory.

    Args:
        path: The path to check; it need not exist.

    Returns:
        True for a :data:`STAMP_FORMAT` ``.yaml`` name directly inside a
        :data:`HISTORY_DIR` directory.
    """
    return (
        path.suffix == ".yaml" and path.parent.name == HISTORY_DIR and _is_stamped(path)
    )


def _is_stamped(path: Path) -> bool:
    try:
        datetime.strptime(path.stem, STAMP_FORMAT)
    except ValueError:
        return False
    return True


def _unused_name(directory: Path, stem: str) -> Path:
    """Return ``directory/<stem>.yaml``, or a numbered variant not yet taken."""
    path = directory / f"{stem}.yaml"
    count = 1
    while path.exists():
        path = directory / f"{stem}-{count}.yaml"
        count += 1
    return path


def write_private(
    path: Path,
    data: bytes,
    mode: int,
    scratch_dir: Path | None = None,
    check: Callable[[Path], object] | None = None,
) -> None:
    """Write ``data`` to ``path`` at ``mode`` by an fsynced temp file and rename.

    The file is never readable wider than ``mode``, and an interrupted write
    leaves the old ``path`` whole.

    Args:
        path: The file to replace. A symlink is followed: its target is
            replaced and the link kept.
        data: Its new contents.
        mode: Its permission bits.
        scratch_dir: Where the temp file goes; default beside the file
            ``path`` resolves to. It must be on that file's filesystem.
        check: Runs on the temp file before the rename; when it raises,
            ``path`` is left as it was.

    Raises:
        OSError: The write or the rename failed.
        Exception: Whatever ``check`` raised. Either way the temp file is gone.
    """
    path = path.resolve()  # renaming onto a link would replace the link
    # mkstemp creates it 0600 — not chmod'd after the write, as these files
    # hold ``owner_handles`` — under a name no other writer holds, so a second
    # write landing meanwhile cannot delete or overwrite it.
    scratch = scratch_dir if scratch_dir is not None else path.parent
    scratch.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=scratch, prefix=f".{path.name}.")
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if check is not None:
            check(tmp)
        tmp.chmod(mode)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
