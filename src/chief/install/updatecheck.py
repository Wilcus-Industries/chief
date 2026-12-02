"""Is a newer core release out? A cached verdict chief can act on.

The check never runs inside a turn. ``session_start`` reads a cached answer
off disk — zero network, zero latency — and schedules a refresh in the
background when that answer has gone stale, so the *next* session sees fresh
news. A ``git fetch`` in the turn path would put the network between the owner
and a reply, and an unbounded git call already wedged the whole daemon once.

It speaks in **releases**, not in commits behind a branch: a self-editing
install is permanently ahead of and behind any branch at once, so a commit
count never meant anything. What a box has is a pinned release plus its own
layer, and the only question is whether a newer release exists.
"""

import asyncio
import json
import logging
import subprocess
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from chief.gitrun import run_git
from chief.hooks.context import TurnContext
from chief.install import basepin, releases

logger = logging.getLogger(__name__)

#: Relative to the repo, never the cwd: a background refresh outlives the turn
#: and the cwd may have moved (or belong to another install) by the time it lands.
STATUS_PATH = Path("data/update_status.json")

#: Bounded like every other git call chief makes: a stalled network or an auth
#: prompt must degrade to "no news", never to a hang.
FETCH_TIMEOUT_SECONDS = 20.0

#: How old a cached verdict may be before a background refresh is scheduled.
STALE_AFTER_SECONDS = 6 * 60 * 60

_refreshing = False


@dataclass(frozen=True)
class UpdateStatus:
    """The release this box is pinned at, and the newest one published.

    Attributes:
        current: Tag the box is pinned at; empty when not on a release commit.
        latest: Newest published release tag.
        checked_at: Unix time the verdict was computed.
    """

    current: str
    latest: str
    checked_at: float

    @property
    def stale(self) -> bool:
        """Report whether the verdict is old enough to refresh."""
        return (time.time() - self.checked_at) > STALE_AFTER_SECONDS

    @property
    def behind(self) -> bool:
        """Report whether a newer release than the pinned one is out."""
        return bool(self.latest) and self.latest != self.current


def refresh(repo_dir: Path, *, status_path: Path | None = None) -> UpdateStatus | None:
    """Fetch tags, re-resolve the newest release and write the cache.

    Args:
        repo_dir: The box's git checkout.
        status_path: Where the cached verdict is written; defaults to
            ``STATUS_PATH`` under ``repo_dir``.

    Returns:
        The fresh verdict, or ``None`` if git cannot answer.
    """
    try:
        fetched = run_git(
            repo_dir,
            "fetch",
            "--quiet",
            "--tags",
            "origin",
            timeout=FETCH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        logger.warning("update check timed out after %ss", FETCH_TIMEOUT_SECONDS)
        return None
    if fetched.returncode != 0:
        logger.warning("update check fetch failed: %s", fetched.stderr.strip())
        return None
    latest = releases.newest_release(repo_dir)
    if latest is None:
        return None
    status = UpdateStatus(
        current=_pinned_tag(repo_dir),
        latest=latest.tag,
        checked_at=time.time(),
    )
    _write(status, status_path or repo_dir / STATUS_PATH)
    return status


def _pinned_tag(repo_dir: Path) -> str:
    """The tag of the pinned base, or ``""`` when it is not a release commit."""
    base = basepin.read_base(repo_dir)
    if base is None:
        return ""
    for release in releases.all_releases(repo_dir):
        if release.commit == base:
            return release.tag
    return ""


def _write(status: UpdateStatus, status_path: Path) -> None:
    try:
        status_path.parent.mkdir(parents=True, exist_ok=True)
        status_path.write_text(
            json.dumps(
                {
                    "current": status.current,
                    "latest": status.latest,
                    "checked_at": status.checked_at,
                }
            )
        )
    except OSError as exc:  # a read-only or full disk must not break a turn
        logger.warning("could not write %s: %s", status_path, exc)


def read_status(status_path: Path) -> UpdateStatus | None:
    """Load the cached verdict.

    Args:
        status_path: Where the verdict was cached.

    Returns:
        The verdict, or ``None`` when the cache is missing or corrupt.
    """
    try:
        raw = json.loads(status_path.read_text())
        return UpdateStatus(
            current=str(raw["current"]),
            latest=str(raw["latest"]),
            checked_at=float(raw["checked_at"]),
        )
    except (OSError, ValueError, KeyError, TypeError):
        return None


def notice(status: UpdateStatus | None) -> str | None:
    """Phrase the update notice chief sees.

    Args:
        status: The cached verdict, if any.

    Returns:
        The notice line, or ``None`` when there is nothing worth saying.
    """
    if status is None or not status.behind:
        return None
    running = f"on {status.current}" if status.current else "on an unrecorded base"
    return (
        f"A new core release is out: {status.latest} (you are {running}). "
        "You update yourself — load the `self-update` skill and follow it. "
        "Mention it if it is relevant; otherwise wait for the schedule or for "
        "the owner to ask."
    )


def session_start_notice(
    repo_dir: Path, *, status_path: Path | None = None
) -> Callable[[TurnContext], Awaitable[str | None]]:
    """Build the ``session_start`` hook that reports a pending core release.

    The hook only reads the cache. When the verdict has aged out it kicks off a
    background refresh and still returns the old answer at once, so a session
    never waits on git.

    Args:
        repo_dir: The box's git checkout.
        status_path: Where the verdict is cached; defaults to ``STATUS_PATH``
            under ``repo_dir``.

    Returns:
        The async hook.
    """
    status_path = status_path or repo_dir / STATUS_PATH

    async def hook(turn: TurnContext) -> str | None:
        status = read_status(status_path)
        if status is None or status.stale:
            _schedule_refresh(repo_dir, status_path)
        return notice(status)

    return hook


def _schedule_refresh(repo_dir: Path, status_path: Path) -> None:
    """Run one refresh off the turn path; never more than one at a time."""
    global _refreshing
    if _refreshing:
        return
    _refreshing = True

    async def run() -> None:
        global _refreshing
        try:
            await asyncio.to_thread(refresh, repo_dir, status_path=status_path)
        except Exception:
            logger.exception("background update check failed")
        finally:
            _refreshing = False

    try:
        asyncio.get_running_loop().create_task(run())
    except RuntimeError:  # no running loop (CLI, tests) — nothing to schedule
        _refreshing = False
