"""Releases: the version a box runs, and which release is the newest.

A release is a ``vX.Y.Z`` tag on core's repository. Only that exact shape
counts — a pre-release or a stray ``v1.2`` tag is not something a box may
update itself onto, so it is not a release at all.

Versions order numerically, never lexically: ``v0.10.0`` is newer than
``v0.9.0``, and a string sort gets that backwards.
"""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from chief.gitrun import run_git

#: Bounded like every other git call chief makes — a stalled repo must degrade
#: to "no answer", never to a hung dispatcher.
GIT_TIMEOUT_SECONDS = 30.0

_TAG_PATTERN = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")
_PYPROJECT_VERSION = re.compile(r'^version\s*=\s*"\d+\.\d+\.\d+"', re.MULTILINE)
_LOCK_VERSION = re.compile(r'^(name = "chief"\nversion = ")[^"]*"', re.MULTILINE)


@dataclass(frozen=True, order=True)
class Version:
    """A released version. Ordered by ``(major, minor, patch)``."""

    major: int
    minor: int
    patch: int

    def __str__(self) -> str:
        """Render as the release tag, ``vX.Y.Z``."""
        return f"v{self.number}"

    @property
    def number(self) -> str:
        """Return the bare ``X.Y.Z`` as it appears in ``pyproject.toml``."""
        return f"{self.major}.{self.minor}.{self.patch}"

    def bump(self, part: str) -> "Version":
        """Return the next version.

        Args:
            part: Which part to bump: ``major``, ``minor`` or ``patch``.

        Returns:
            The bumped version, with lower parts reset to zero.

        Raises:
            ValueError: ``part`` is not one of the three.
        """
        if part == "major":
            return Version(self.major + 1, 0, 0)
        if part == "minor":
            return Version(self.major, self.minor + 1, 0)
        if part == "patch":
            return Version(self.major, self.minor, self.patch + 1)
        raise ValueError(f"unknown release part: {part!r}")


@dataclass(frozen=True)
class Release:
    """A released version and the commit its tag points at."""

    version: Version
    commit: str

    @property
    def tag(self) -> str:
        """Return the release's tag name, ``vX.Y.Z``."""
        return str(self.version)


def parse_version(tag: str) -> Version | None:
    """Parse a release tag.

    Args:
        tag: Candidate tag name.

    Returns:
        The version for an exact ``vX.Y.Z`` tag, otherwise ``None``.
    """
    match = _TAG_PATTERN.match(tag.strip())
    if match is None:
        return None
    return Version(*(int(part) for part in match.groups()))


def all_releases(repo_dir: Path) -> list[Release]:
    """List every ``vX.Y.Z`` tag in the repo.

    Args:
        repo_dir: The git checkout.

    Returns:
        The releases, oldest first; empty if git gives no answer.
    """
    listed = _git(repo_dir, "tag", "--list", "v*")
    if listed is None:
        return []
    found = []
    for line in listed.splitlines():
        version = parse_version(line)
        if version is None:
            continue
        # Dereference: an annotated tag's own object is not the commit.
        commit = _git(repo_dir, "rev-list", "-n", "1", line.strip())
        if commit:
            found.append(Release(version=version, commit=commit.strip()))
    return sorted(found, key=lambda release: release.version)


def newest_release(repo_dir: Path) -> Release | None:
    """Find the highest-versioned release.

    Args:
        repo_dir: The git checkout.

    Returns:
        The newest release, or ``None`` if there are none.
    """
    found = all_releases(repo_dir)
    return found[-1] if found else None


def read_project_version(pyproject: Path) -> Version:
    """Read the version declared in ``pyproject.toml``.

    Args:
        pyproject: Path to the ``pyproject.toml``.

    Returns:
        The declared version.

    Raises:
        ValueError: There is no ``version = "X.Y.Z"`` line.
    """
    match = _PYPROJECT_VERSION.search(pyproject.read_text())
    if match is None:
        raise ValueError(f'no version = "X.Y.Z" line in {pyproject}')
    version = parse_version("v" + match.group(0).split('"')[1])
    if version is None:  # pragma: no cover — the pattern already pinned the shape
        raise ValueError(f"unparsable version in {pyproject}")
    return version


def write_project_version(pyproject: Path, version: Version) -> None:
    """Rewrite the declared version in place, leaving the rest untouched.

    Args:
        pyproject: Path to the ``pyproject.toml``.
        version: The version to write.

    Raises:
        ValueError: There is no ``version = "X.Y.Z"`` line.
    """
    text = pyproject.read_text()
    replaced, count = _PYPROJECT_VERSION.subn(
        f'version = "{version.number}"', text, count=1
    )
    if count != 1:
        raise ValueError(f'no version = "X.Y.Z" line in {pyproject}')
    pyproject.write_text(replaced)


def write_lock_version(lock: Path, version: Version) -> None:
    """Match ``uv.lock``'s copy of chief's version to ``version``, if present.

    A lock naming an older version is stale, so every ``uv run`` rewrites it,
    and a box's update then refuses the dirty tree (#157).

    Args:
        lock: Path to ``uv.lock``; absent is a no-op.
        version: The version to write.
    """
    if lock.exists():
        lock.write_text(
            _LOCK_VERSION.sub(rf'\g<1>{version.number}"', lock.read_text(), count=1)
        )


def _git(repo_dir: Path, *args: str) -> str | None:
    try:
        result = run_git(repo_dir, *args, timeout=GIT_TIMEOUT_SECONDS, no_prompt=False)
    except subprocess.TimeoutExpired:
        return None
    return result.stdout if result.returncode == 0 else None
