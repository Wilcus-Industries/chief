"""The local layer: a box's self-edits, three-way applied onto a release.

A box's local layer is the **tree difference** between its pinned base and its
working tree — deliberately not a commit range. An update commits as one
squashed change, so after the first update HEAD's parent is the previous box
commit, not the release it came from; a rebase or a commit range could no
longer tell the local layer from all of history. A tree diff against a pinned
base is immune to both that and to upstream rewriting its own history.

The application is a real three-way merge (``git merge-tree``) with the pin
supplied as an explicit merge base, so it never asks git for a common
ancestor. The merged tree is then written into the index and working tree with
HEAD left alone, which is what leaves the result as uncommitted changes on the
pre-update commit — exactly the shape the self-edit seatbelt already commits.

Collisions are left as conflict markers on purpose. Resolving them with a
strategy flag is the bug this replaces: ``-X theirs`` discarded self-edits
silently.
"""

import subprocess
from pathlib import Path

from chief.gitrun import run_git

#: Exit code for "applied, but some files collided and need resolving".
CONFLICTS_EXIT = 2

#: Local git work is fast; a fetch is not, so it carries its own bound.
GIT_TIMEOUT_SECONDS = 60.0
FETCH_TIMEOUT_SECONDS = 120.0


class GitError(RuntimeError):
    """A git command failed in a way the update cannot continue past."""


def git(repo_dir: Path, *args: str, timeout: float = GIT_TIMEOUT_SECONDS) -> str:
    """Run git in a checkout.

    Args:
        repo_dir: The git checkout.
        *args: Arguments to ``git``.
        timeout: Seconds before the call is abandoned.

    Returns:
        Git's stdout.

    Raises:
        GitError: Git exited non-zero or timed out.
    """
    code, out, err = _run(repo_dir, args, timeout)
    if code != 0:
        raise GitError(f"git {' '.join(args)} failed: {(err or out).strip()}")
    return out


def head(repo_dir: Path) -> str:
    """Resolve HEAD to a commit hash.

    Args:
        repo_dir: The git checkout.

    Returns:
        The commit hash.

    Raises:
        GitError: Git failed.
    """
    return git(repo_dir, "rev-parse", "HEAD").strip()


def dirty_tracked(repo_dir: Path) -> str:
    """List modified tracked files; untracked instance data never counts.

    Args:
        repo_dir: The git checkout.

    Returns:
        Porcelain status lines, empty when the tracked tree is clean.

    Raises:
        GitError: Git failed.
    """
    return git(repo_dir, "status", "--porcelain", "--untracked-files=no").strip()


#: uv's lockfile: regenerated state, owned by the release. Any box-local deps
#: are re-locked from the merged ``pyproject.toml`` by the done-check's plain
#: ``uv run`` before the update commits.
LOCKFILE = "uv.lock"


def discard_lock_drift(repo_dir: Path) -> None:
    """Throw away an uncommitted rewrite of the lockfile.

    A ``uv run`` on a box whose uv differs from upstream's rewrites the lock;
    that is not an edit anyone made, and left in place it blocks every update
    (#157). Only when it is the sole change: beside other edits (an update
    applied but not yet committed among them) the lock is left alone and the
    dirty guard refuses as usual.

    Args:
        repo_dir: The git checkout.

    Raises:
        GitError: Git failed.
    """
    dirty = git(repo_dir, "status", "--porcelain", "--untracked-files=no")
    if [line[3:] for line in dirty.splitlines()] == [LOCKFILE]:
        git(repo_dir, "checkout", "HEAD", "--", LOCKFILE)


def take_release_lock(repo_dir: Path, release: str) -> None:
    """Resolve a lockfile conflict by taking the release's side.

    Args:
        repo_dir: The git checkout.
        release: The release tag being applied.

    Raises:
        GitError: Git failed.
    """
    git(repo_dir, "checkout", release, "--", LOCKFILE)


def fetch(repo_dir: Path) -> str | None:
    """Fetch branches and tags from origin.

    Args:
        repo_dir: The git checkout.

    Returns:
        An error message, or ``None`` on success.
    """
    # ``--force`` because upstream may have moved a tag; no ``--prune-tags``,
    # which would delete the box's record of a release it still runs.
    code, out, err = _run(
        repo_dir,
        ("fetch", "--force", "--tags", "origin"),
        FETCH_TIMEOUT_SECONDS,
    )
    return None if code == 0 else (err or out).strip()


def merge_layer(
    repo_dir: Path, *, base: str, ours: str, theirs: str
) -> tuple[str, list[str]]:
    """Three-way merge two sides over an explicit base.

    Args:
        repo_dir: The git checkout.
        base: The merge base, supplied rather than computed.
        ours: The local side. It doubles as a conflict-marker label, so pass a
            readable name such as ``HEAD`` rather than a raw object id.
        theirs: The incoming side; likewise, pass the release tag.

    Returns:
        The merged tree's object id and the conflicted paths.

    Raises:
        GitError: The merge failed outright or wrote no tree.
    """
    code, out, err = _run(
        repo_dir,
        (
            "merge-tree",
            "--write-tree",
            "-z",
            f"--merge-base={base}",
            ours,
            theirs,
        ),
        GIT_TIMEOUT_SECONDS,
    )
    if code > 1:
        raise GitError(f"git merge-tree failed: {(err or out).strip()}")
    records = out.split("\0")
    tree = records[0].strip()
    if not tree:
        raise GitError("git merge-tree wrote no tree")
    return tree, _conflicted_paths(records[1:])


def checkout_tree(repo_dir: Path, tree: str) -> None:
    """Put a tree into the index and working tree, leaving HEAD where it is.

    That stages the update as ordinary uncommitted changes on the pre-update
    commit. Paths no release tracks (skills, config, secrets, ``data/``) are
    untouched.

    Args:
        repo_dir: The git checkout.
        tree: Tree-ish to check out.

    Raises:
        GitError: Git failed.
    """
    # ``--reset`` overwrites a path the release starts tracking that the install
    # holds untracked. The gitignored instance dirs are safe, but a new top-level
    # tracked file colliding with local scratch would be clobbered.
    git(repo_dir, "read-tree", "-u", "--reset", tree)


def _conflicted_paths(records: list[str]) -> list[str]:
    """Extract the distinct conflicted paths from merge-tree's records."""
    # Records run until an empty one, after which merge-tree emits informational
    # messages; each conflicted path appears once per stage.
    paths: list[str] = []
    for record in records:
        if not record:
            break
        _, _, path = record.partition("\t")
        if path and path not in paths:
            paths.append(path)
    return paths


def _run(repo_dir: Path, args: tuple[str, ...], timeout: float) -> tuple[int, str, str]:
    """Run git and return its exit code, stdout and stderr."""
    # stderr stays separate: merge-tree's stdout is parsed record-by-record, so
    # a warning must never land inside it.
    try:
        result = run_git(repo_dir, *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 1, "", f"git {args[0]} timed out after {timeout:.0f}s"
    return result.returncode, result.stdout, result.stderr
