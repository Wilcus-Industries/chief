"""The restart notice: who asked for a restart, so the reboot reports back.

A restart replaces the process mid-conversation, and the owner had no way to
tell when chief was serving again short of poking the thread. The controller
writes the requesting thread here in the breath before ``os.execv``; the fresh
daemon consumes the file once its adapters are up and posts the outcome there.

Two rules keep the report honest, because a notice on disk is claimed by
whatever boots next — not necessarily the restart that wrote it:

* written as late as possible (at the exec, not when the restart is requested
  — those are a whole turn plus the drain apart), so the window in which an
  unrelated crash or ``launchctl kickstart`` could claim it is microseconds;
* stamped, and dropped unread past :data:`NOTICE_TTL_SECONDS` — a notice whose
  exec never happened expires instead of congratulating a later reboot.

Written under gitignored ``data/`` so it never lands in a self-edit commit,
and consumed on read so a later crash-restart can't resurrect a stale
"restart success".
"""

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

NOTICE_PATH = Path("data") / "restart_notice.json"

# A restart's own reboot lands in seconds (the done-check ran before the exec).
# Anything older means the exec never happened and something else is booting.
NOTICE_TTL_SECONDS = 300.0


@dataclass(frozen=True)
class RestartNotice:
    """Who asked for the restart, and how it turned out.

    Attributes:
        channel: The channel the restart was asked on.
        thread_key: The thread it was asked in.
        rationale: The restart's commit message.
        rolled_back: Whether the new code failed to boot and was rolled back.
        undone: What the rollback put back, as reported by the recovery.
    """

    channel: str
    thread_key: str
    rationale: str = ""
    rolled_back: bool = False
    # A restart moves the commit, the config, or both, so the report names
    # what moved instead of assuming a previous commit.
    undone: str = ""

    def text(self) -> str:
        """Phrase what the fresh daemon says on the requesting thread.

        Returns:
            The success or rollback message.
        """
        if self.rolled_back:
            what = self.undone or "it was rolled back"
            return f"⚠️ restart failed — the new code did not boot, so {what}."
        detail = f" ({self.rationale})" if self.rationale else ""
        return f"✅ restart success — back up{detail}"


def write_restart_notice(repo_root: Path, notice: RestartNotice) -> None:
    """Record the requesting thread, stamped now.

    Call it at the exec, not when the restart is requested, so the window in
    which an unrelated boot could claim it stays tiny.

    Args:
        repo_root: The chief checkout.
        notice: The notice to write.
    """
    path = repo_root / NOTICE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "channel": notice.channel,
                "thread_key": notice.thread_key,
                "rationale": notice.rationale,
                "rolled_back": notice.rolled_back,
                "undone": notice.undone,
                "written_at": time.time(),
            }
        )
    )


def take_restart_notice(repo_root: Path) -> RestartNotice | None:
    """Read and consume the restart notice.

    Args:
        repo_root: The chief checkout.

    Returns:
        The notice, or ``None`` when no restart is owed a report or it expired
        or is unreadable. The file is always removed.
    """
    path = repo_root / NOTICE_PATH
    if not path.exists():
        return None
    # Always removed below: a notice this boot won't report is one no later
    # boot should report either.
    notice = None
    try:
        data = json.loads(path.read_text())
        age = time.time() - float(data.get("written_at", 0.0))
        if age > NOTICE_TTL_SECONDS:
            logger.warning("dropping restart notice written %.0fs ago", age)
        else:
            notice = RestartNotice(
                channel=str(data["channel"]),
                thread_key=str(data["thread_key"]),
                rationale=str(data.get("rationale", "")),
                rolled_back=bool(data.get("rolled_back", False)),
                undone=str(data.get("undone", "")),
            )
    except Exception:
        # A corrupt notice is dropped, not raised: it must never block a boot.
        logger.exception("unreadable restart notice at %s", path)
    path.unlink()
    return notice


def mark_notice_rolled_back(repo_root: Path, undone: str = "") -> None:
    """Turn the pending notice into one that reports a rollback.

    Args:
        repo_root: The chief checkout.
        undone: What the recovery put back, named in the report.
    """
    notice = take_restart_notice(repo_root)
    if notice is None:
        return
    write_restart_notice(
        repo_root,
        RestartNotice(
            channel=notice.channel,
            thread_key=notice.thread_key,
            rationale=notice.rationale,
            rolled_back=True,
            undone=undone,
        ),
    )
