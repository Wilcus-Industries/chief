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
"""

import os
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


def snapshots(history_dir: Path) -> list[Path]:
    """List the snapshots in a history directory.

    Args:
        history_dir: The history directory; may not exist.

    Returns:
        Every snapshot, oldest first. Only a config that booted is ever
        written, so the last is the last config known to come up.
    """
    if not history_dir.is_dir():
        return []
    return sorted(history_dir.glob("*.yaml"))


def restore_newest(
    history_dir: Path, config_path: Path, failed_copy: Path
) -> Path | None:
    """Put the newest snapshot back, keeping the config it replaces.

    The replaced config is saved to ``failed_copy`` first. Both files are
    written no looser than the live config, and each lands by an atomic
    rename, so an interrupted restore leaves the old file whole.

    Args:
        history_dir: The history directory; may not exist.
        config_path: The live ``config.yaml``.
        failed_copy: Where the replaced config is kept.

    Returns:
        The snapshot restored, or ``None`` when there is no history or the
        config already matches it.

    Raises:
        OSError: A file could not be read or written.
    """
    # The newest, not the second-to-last: a config that failed to boot was
    # never snapshotted, so the last entry is still the last one that came up.
    kept = snapshots(history_dir)
    if not kept:
        return None
    newest = kept[-1]
    restored = newest.read_bytes()
    mode = newest.stat().st_mode & 0o777
    if config_path.is_file():
        current = config_path.read_bytes()
        if current == restored:
            return None
        live = config_path.stat().st_mode & 0o777
        # Kept, not discarded: it may hold a hand edit the owner still wants.
        _write_private(failed_copy, current, live)
        # The narrower of the two: an owner who ran ``chmod 600 config.yaml``
        # must not have it widened again by a snapshot taken before they did.
        mode &= live
    _write_private(config_path, restored, mode)
    return newest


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
    # raise on the boot path (#220).
    current = config_path.read_bytes()
    kept = snapshots(history_dir)
    if kept and kept[-1].read_bytes() == current:
        return None
    history_dir.mkdir(parents=True, exist_ok=True)
    # ponytail: same-second boots collide on the name and the later wins.
    # Two *distinct* configs booting inside one second is not a real case;
    # add a counter suffix if it ever becomes one.
    written = history_dir / f"{now.strftime(STAMP_FORMAT)}.yaml"
    # Write the bytes already read, rather than copying the file again: the
    # snapshot is then exactly what was compared, and it does not inherit
    # ``copyfile``'s mode handling — which drops the source's bits, so a
    # ``chmod 600 config.yaml`` would have yielded a 0644 copy of the handles
    # the owner had just narrowed.
    _write_private(written, current, config_path.stat().st_mode & 0o777)
    # Skip the file just written: a box that boots with its clock set ahead
    # leaves a future-stamped entry sorting last forever, and once KEEP of
    # them exist this loop would otherwise unlink the live snapshot.
    for stale in snapshots(history_dir)[:-KEEP]:
        if stale != written:
            stale.unlink()
    return written


def _write_private(path: Path, data: bytes, mode: int) -> None:
    """Write ``data`` to ``path`` at ``mode`` by an fsynced temp file and rename."""
    # Created at 0600 rather than chmod'd after the write: these files hold
    # ``owner_handles``, and a plain write would sit at the umask default for
    # the breath in between. A leftover temp file is removed first, since
    # O_CREAT on an existing file keeps its old (possibly looser) mode.
    tmp = path.with_name(path.name + ".tmp")
    tmp.unlink(missing_ok=True)
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    tmp.chmod(mode)
    os.replace(tmp, path)
