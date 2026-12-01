"""Whether a directory the owner offers may be granted to chief.

The grant is root running ``chgrp -R`` and ``chmod -R`` over it, so anything
another account can change on the way there or inside it — a swapped path
component, a symlink out, a hard link to some other file — would hand chief's
group that other file. The check runs before the grant, interactively, over a
directory the owner chose.
"""

import os
import stat
from pathlib import Path

#: Past this many entries the walk stops and the grant is refused: an owner
#: who picked a whole drive should pick a smaller directory, not wait.
MAX_GRANT_ENTRIES = 100_000

__all__ = ["MAX_GRANT_ENTRIES", "grant_reason", "trusted_inode"]


def trusted_inode(info: os.stat_result, *, sticky_ok: bool) -> bool:
    """Say whether only root or the caller can change this file or directory.

    Args:
        info: Its stat result.
        sticky_ok: Accept a sticky directory others can write, like ``/tmp``:
            they can add entries there but not replace ours.

    Returns:
        True when no other account can change it.
    """
    if info.st_uid not in (0, os.getuid()):
        return False
    return not info.st_mode & 0o022 or (sticky_ok and bool(info.st_mode & stat.S_ISVTX))


def grant_reason(path: Path, home: Path) -> str | None:
    """Vet a directory the owner offers to grant chief.

    Only an existing directory strictly inside the owner's home may be granted,
    given as its resolved path, with nothing above it that another account can
    change and nothing inside it that would carry the grant elsewhere.

    Args:
        path: The directory, already resolved; it is what the grant will name.
        home: The owner's home directory.

    Returns:
        Why it may not be granted, or ``None`` if it may.
    """
    if not path.is_absolute():
        return f"{path} is not an absolute path"
    # The caller resolves once and plans exactly this path, so a path that is
    # not already resolved is not one this check can vouch for.
    if path != path.resolve():
        return f"{path} is not a resolved path"
    # Strictly inside the home also rules out every system root: `chmod -R
    # g+rwX /etc` hands chief group-write on sudoers, the escalation
    # docs/SECURITY.md promises against.
    root = home.resolve()
    if path == root or not path.is_relative_to(root):
        return f"{path} is not inside {root} — grant a directory of your own"
    # A missing directory's chgrp would fail mid-plan, after the account and
    # tree steps have already landed.
    if not path.is_dir():
        return f"{path} is not an existing directory"
    # Whoever can write a directory above it can swap the rest of the path; a
    # sticky one still lets them place their own target there.
    for directory in path.parents:
        if not trusted_inode(os.stat(directory), sticky_ok=False):
            return f"{directory} can be changed by another account"
    return _inside_reason(path)


def _inside_reason(top: Path) -> str | None:
    """Walk the tree without following links; say what in it is unsafe."""
    me, seen = os.getuid(), 0
    for parent, dirs, files in os.walk(top):
        for entry in (Path(parent), *(Path(parent) / n for n in dirs + files)):
            seen += 1
            if seen > MAX_GRANT_ENTRIES:
                return (
                    f"{top} has over {MAX_GRANT_ENTRIES} entries — "
                    "grant a smaller directory"
                )
            info = os.lstat(entry)
            reason = _entry_reason(entry, info, top, me)
            if reason:
                return reason
    return None


def _entry_reason(entry: Path, info: os.stat_result, top: Path, me: int) -> str | None:
    """Say why one entry of a grant is unsafe, if it is."""
    if info.st_uid != me:
        return f"{entry} is owned by another account"
    if stat.S_ISLNK(info.st_mode):
        if not Path(os.path.realpath(entry)).is_relative_to(top):
            return f"{entry} links outside {top}"
        return None
    if stat.S_ISDIR(info.st_mode):
        if info.st_mode & 0o022:
            # A tree another account can write can gain a link between this
            # walk and the chgrp, so no check can clear it — an earlier write
            # grant to chief leaves exactly this.
            return (
                f"{entry} is writable by others (an earlier write grant?) — "
                f"run `chmod -R go-w {top}` first"
            )
        return None
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        return f"{entry} has another name elsewhere (a hard link)"
    return None
