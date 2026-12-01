"""Daemon entrypoint: build the app from config and serve until signalled."""

import asyncio
import logging
import signal
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from chief.config_history import HISTORY_DIR, snapshot
from chief.install.basepin import resolve_pending
from chief.install.migrate import migrate_instance
from chief.instance_lock import AlreadyRunning, acquire_instance_lock
from chief.jsonlog import JsonFormatter
from chief.selfedit.notice import mark_notice_rolled_back, take_restart_notice
from chief.selfedit.recovery import clear_marker, restart_daemon
from chief.selfedit.resume import resume_interrupted, resume_plan
from chief.selfedit.rollback import rollback_if_marked
from chief.subagents.notices import take_notices

if TYPE_CHECKING:  # the runtime import stays inside the seatbelt below.
    from chief.daemon import App

logger = logging.getLogger(__name__)


async def report_restart(app: "App", repo_root: Path) -> None:
    """Tell the thread that asked for the restart that chief is back.

    A thread whose surface reaches a non-owner never gets the notice; the
    owner's primary surface does instead, naming the thread. Best effort: a
    send failure is logged, never raised.

    Args:
        app: The running daemon, whose adapters carry the notice.
        repo_root: Repo root where the restart notice was left.
    """
    from chief.owner import primary_target  # inside the boot seatbelt
    from chief.policy import owner_audience

    notice = take_restart_notice(repo_root)
    if notice is None:
        return
    channel, thread, text = notice.channel, notice.thread_key, notice.text()
    handles = app.config.imessage_owner_handles
    # PRD #308: nothing auto-sends to a non-owner surface.
    if not owner_audience(channel, thread, owner_handles=handles):
        channel, thread = primary_target(app.config)
        text = f"{text} [asked in thread {notice.thread_key}]"
    try:
        await app.dispatcher.adapter(channel).send(thread, text)
    except Exception:
        logger.exception("could not report the restart on %s", notice.channel)


async def deliver_subagent_notices(app: "App", data_dir: Path) -> None:
    """Tell each parent whose subagent died with the old process.

    Each notice reaches the parent like any peer message, injected or waking
    it, so the parent decides whether to respawn.

    Args:
        app: The running daemon, whose peer router delivers the notices.
        data_dir: Directory the dead subagents' notices were left in.
    """
    if app.peers is None:
        return
    for notice in take_notices(data_dir):
        app.peers.router.deliver(
            notice["parent_key"], notice["parent_channel"], notice["text"]
        )


def record_config(config_path: Path, data_dir: Path) -> None:
    """Keep a copy of the config this boot came up on; failures are logged only.

    Args:
        config_path: The live ``config.yaml``.
        data_dir: Directory holding the ``config-history`` copies.
    """
    # Call only once the boot is proven: the previous entry is what a bad config
    # write is restored from, since git cannot roll back an untracked file.
    # OSError is swallowed because a full disk must not crash-loop a healthy
    # box; the marker is already cleared and the rollback handler is lexically
    # above, so an escape here would not be mistaken for a bad self-edit.
    try:
        written = snapshot(config_path, data_dir / HISTORY_DIR, datetime.now(UTC))
    except OSError:
        logger.exception("could not snapshot config.yaml")
        return
    if written is not None:
        logger.info("kept a copy of the changed config at %s", written)


async def amain() -> None:
    """Run the daemon until SIGINT/SIGTERM."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    # Every model/screen request logs a line at INFO — noise that buries the
    # daemon's own log. Their warnings and errors still come through.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    repo_root = Path.cwd()
    # Only for a marker that names no snapshot (written before markers did).
    # Never derived from the config being booted: that may be the bad one.
    history = repo_root / "data" / HISTORY_DIR
    try:
        # Imported inside the seatbelt: a self-edit that breaks chief.boot.app's
        # import (yet somehow passes the done-check) still rolls back instead
        # of crashing before main() runs.
        from chief.boot.app import build_app
        from chief.config import load_config

        # Before anything is served: the one-time crossover onto the
        # release-based update system (untrack installed skills, seed core's
        # own, record the base pin). Idempotent, and a no-op once done.
        for step in migrate_instance(repo_root):
            logger.info("update migration: %s", step)
        config = load_config()
        # One daemon per data dir: a stray second instance would double-poll
        # chat.db and answer every iMessage twice. Held for the whole process.
        _lock = acquire_instance_lock(config.db_path.parent / "chief.lock")
        app = await build_app(config)
        # The messages the last process died holding. Their threads are held
        # before any adapter starts, so nothing sent since overtakes them.
        plan = resume_plan(app.inflight.take_interrupted() if app.inflight else [])
        app.dispatcher.hold(list(plan))
        await app.start()
    except AlreadyRunning:
        logger.error("another chief instance is already running — refusing to start")
        raise SystemExit(1) from None
    except Exception:
        # A failed boot right after a restart undoes it and re-execs: the
        # commit via git, the config from the snapshot this one booted on.
        if undone := rollback_if_marked(repo_root, history):
            # The next boot reports the rollback on the requesting thread
            # instead of a "restart success" that never happened.
            mark_notice_rolled_back(repo_root, undone)
            restart_daemon()
        raise
    clear_marker(repo_root)
    record_config(repo_root / "config.yaml", config.db_path.parent)
    # The box is up on the new code, so an update that landed is now proven.
    # Only here does the base pin advance; a rollback or an abandoned update
    # leaves HEAD where it was and the pin unmoved.
    if (version := resolve_pending(repo_root)) is not None:
        logger.info("now running %s", version)
    await report_restart(app, repo_root)
    await deliver_subagent_notices(app, config.db_path.parent)
    # Held on to until shutdown; each releases its thread when done.
    resuming = (
        resume_interrupted(app.dispatcher, app.inflight, plan) if app.inflight else []
    )
    logger.info("chief up — socket at %s", config.socket_path)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    # A resumed turn still running is cut off like any other; its record
    # survives the cancel, and the next boot gives up on it (one retry).
    for task in resuming:
        task.cancel()
    await app.stop()
    logger.info("chief stopped")


def main() -> None:
    """Run the daemon until it is signalled to stop."""
    asyncio.run(amain())


if __name__ == "__main__":
    main()
