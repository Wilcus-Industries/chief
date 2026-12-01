"""Whether a directory the owner offers may be granted to chief.

The grant is root running ``chgrp`` and ``chmod`` over the whole tree, so
anything another account can change on the way there or inside it — a swapped
path component, a file it can already write, a hard link to some other file
under a write grant — would hand chief's group more than the owner chose. The
check runs before the grant, interactively, over a directory the owner chose.
"""

import errno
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


def grant_reason(path: Path, home: Path, *, write: bool) -> str | None:
    """Vet a directory the owner offers to grant chief.

    Only an existing directory strictly inside the owner's home may be granted,
    given as its resolved path, with nothing above or inside it that another
    account can change, and nothing inside it the grant would reach past.

    Args:
        path: The directory, already resolved; it is what the grant will name.
        home: The owner's home directory.
        write: Whether chief is to write there, not only read.

    Returns:
        Why it may not be granted, ending in what to do about it, or ``None``
        if it may.
    """
    if not path.is_absolute():
        return f"{path} is not an absolute path — type the full path"
    # The caller resolves once and plans exactly this path, so a path that is
    # not already resolved is not one this check can vouch for.
    if path != path.resolve():
        return f"{path} is not a resolved path — type the real directory"
    # Strictly inside the home also rules out every system root: `chmod -R
    # g+rwX /etc` hands chief group-write on sudoers, the escalation
    # docs/SECURITY.md promises against.
    root = home.resolve()
    if path == root or not path.is_relative_to(root):
        return f"{path} is not inside {root} — grant a directory of your own"
    # A missing directory's chgrp would fail mid-plan, after the account and
    # tree steps have already landed.
    if not path.is_dir():
        return f"{path} is not an existing directory — check the path"
    try:
        return _above_reason(path) or _inside_reason(path, write)
    except OSError as exc:
        return (
            f"{exc.filename or path} could not be checked ({exc.strerror}) — "
            "make it readable to you, or pick another directory"
        )


def _above_reason(path: Path) -> str | None:
    """Say which directory above the grant another account could change."""
    # Whoever can write a directory above it can swap the rest of the path; a
    # sticky one still lets them place their own target there.
    for directory in path.parents:
        info = os.stat(directory)
        if not trusted_inode(info, sticky_ok=False) or _has_acl(directory):
            return (
                f"{directory} can be changed by another account — fix its "
                "permissions, or pick a directory elsewhere"
            )
    return None


def _unreadable(exc: OSError) -> None:
    """Stop the walk: os.walk would otherwise skip what it cannot list."""
    raise exc


def _inside_reason(top: Path, write: bool) -> str | None:
    """Walk the tree without following links; say what in it is unsafe."""
    me, seen = os.getuid(), 0
    for parent, dirs, files in os.walk(top, onerror=_unreadable):
        for entry in (Path(parent), *(Path(parent) / n for n in dirs + files)):
            seen += 1
            if seen > MAX_GRANT_ENTRIES:
                return (
                    f"{top} has over {MAX_GRANT_ENTRIES} entries — "
                    "grant a smaller directory"
                )
            reason = _entry_reason(entry, os.lstat(entry), top, me, write)
            if reason:
                return reason
    return None


def _entry_reason(
    entry: Path, info: os.stat_result, top: Path, me: int, write: bool
) -> str | None:
    """Say why one entry of a grant is unsafe, if it is."""
    if info.st_uid != me:
        return f"{entry} is owned by another account — move it out first"
    # Never followed: `chgrp -R -P -h`, `chmod -R` and `find ! -type l` all
    # leave a link met while walking alone, so where it points does not matter.
    if stat.S_ISLNK(info.st_mode):
        return None
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        return f"{entry} is a socket, pipe or device — move it out first"
    if info.st_mode & 0o022 or _has_acl(entry):
        if stat.S_ISDIR(info.st_mode):
            # A tree another account can write can gain a link between this
            # walk and the chgrp, so no check can clear it — an earlier write
            # grant to chief leaves exactly this.
            return (
                f"{entry} is writable by others (an earlier write grant?) — "
                f"run `chmod -R go-w {top}` first"
            )
        # chmod g+rX never takes a write bit away, so this would be chief's.
        return f"{entry} is writable by others — run `chmod go-w {entry}` first"
    # A second name means a write grant reaches a file outside the tree.
    if write and stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        return (
            f"{entry} has another name elsewhere (a hard link) — copy it to "
            "break the link, or grant the directory read-only"
        )
    return None


def _has_acl(path: Path) -> bool:
    """Say whether a POSIX ACL may give others access the mode bits hide."""
    # macOS has no stdlib way to see its ACLs; docs/SECURITY.md says so.
    if not hasattr(os, "listxattr"):
        return False
    try:
        names = os.listxattr(path, follow_symlinks=False)
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EOPNOTSUPP):
            return False  # a filesystem without xattrs has no ACLs either
        raise
    return bool({"system.posix_acl_access", "system.posix_acl_default"} & set(names))
