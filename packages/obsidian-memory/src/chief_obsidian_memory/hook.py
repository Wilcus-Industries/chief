"""The obsidian-memory agent-loop hooks: ambient recall + a standing reminder.

``register`` is the package entry point the boot loader calls. It stays light —
config only — and defers every heavy import (the index, the gate, and through
them sqlite-vec/model2vec) to the moment the recall hook actually fires, so boot
never pays for the vector stack. Recall is owner-gated first of all: a non-owner
turn (a monitor/cron ``system`` wake, a stranger) never reaches the vault, save
a ``system`` wake on a thread the owner listed in ``ambient_threads``.

``ambient_threads`` lists *wake sessions*, not content sources: the check is on
the thread a ``system`` wake lands in. Every monitor or schedule whose wake
targets a listed thread gets recall, whichever thread its triggering text came
from (a stranger's chat included), and that text is the recall query. What the
session sees is still pointers only, never note bodies.

The relevance gate is core's classifier primitive, reached through
``context.classifier`` — the package configures no judge model of its own, so
the prompt lives in an owner-editable ``classifiers/memory-relevance.md``.
Recall emits pointers (path + heading) and never note bodies; see ``judge``.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import TYPE_CHECKING

from chief_obsidian_memory.config import MemorySettings, index_home_for

if TYPE_CHECKING:
    from chief.hooks import HookContext, PackageHookRegistrar, TurnContext
    from chief_obsidian_memory.retrieval import SearchHit

STANDING_REMINDER = (
    "You keep an Obsidian memory vault. To recall, call the `shell` tool with "
    '`uv run chief-memory search "<query>"` — it is a shell command, NOT a '
    "native tool; there is no `obsidian-memory`/`memory_search` tool to call. "
    "See the obsidian-memory skill. Save durable facts the owner shares as vault "
    "notes when your writable paths allow it."
)


def register(context: HookContext, hooks: PackageHookRegistrar) -> None:
    """Wire the ambient recall pre_turn hook and the session-start reminder.

    Args:
        context: Boot context carrying the config, data dir and classifier.
        hooks: Registrar the hooks are attached to.
    """
    settings = MemorySettings.from_config(context.config.get("obsidian_memory"))
    index_home = index_home_for(context.data_dir)
    counters: dict[str, int] = {}
    # Guards the index build/rebuild once two thread firings genuinely
    # run in parallel; unrelated (non-recall) turns never touch it.
    build_lock = threading.Lock()

    @hooks.pre_turn
    async def recall(turn: TurnContext) -> str | None:
        # Owner-gate + cadence stay on the event loop, first and cheap: private
        # vault data never enters a non-owner turn and a refused turn never
        # advances any cadence or reaches the thread. The one exception is a
        # system wake on an ambient_threads thread, which recalls and counts.
        if not _recall_allowed(turn, settings):
            return None
        counters[turn.thread_key] = counters.get(turn.thread_key, 0) + 1
        if (counters[turn.thread_key] - 1) % settings.ambient_n != 0:
            return None
        vault = _vault(settings)
        if vault is None:
            return None
        return await _recall(context, settings, index_home, vault, turn, build_lock)

    @hooks.session_start
    async def reminder(_turn: TurnContext) -> str | None:
        # No vault data, so no owner-gate needed — just a standing capability
        # note the agent sees once per thread.
        return STANDING_REMINDER


def _recall_allowed(turn: TurnContext, settings: MemorySettings) -> bool:
    """Report whether this turn may recall memory.

    Owner turns always; a ``system`` wake only on a thread the owner listed in
    ``ambient_threads`` (a group chat he is in). Strangers never.
    """
    if turn.sender == "owner":
        return True
    return turn.sender == "system" and turn.thread_key in settings.ambient_threads


async def _recall(
    context: HookContext,
    settings: MemorySettings,
    index_home: Path,
    vault: Path,
    turn: TurnContext,
    build_lock: threading.Lock,
) -> str | None:
    from chief_obsidian_memory.judge import format_transcript, run_judge

    # The heavy, blocking work — opening the store, a possible full vault build
    # (embedding every chunk, worst case a model2vec weight download), and the
    # in-process candidate fetch — runs off the event loop. asyncio.wait_for
    # (#208's per-hook timeout) still can't cancel an in-flight thread, but the
    # loop — every other turn, channel, and monitor — is no longer blocked;
    # that is the property this restores. The async judge call stays awaited.
    candidates = await asyncio.to_thread(
        _fetch_candidates, vault, index_home, settings, turn.user_text, build_lock
    )
    transcript = format_transcript(turn.messages, turn.user_text, settings.window)
    return await run_judge(
        context.classifier,
        transcript,
        candidates,
        settings.injection_cap_tokens,
        vault,
    )


def _fetch_candidates(
    vault: Path,
    index_home: Path,
    settings: MemorySettings,
    query: str,
    build_lock: threading.Lock,
) -> list[SearchHit]:
    # Heavy imports live here: importing this module at boot must not pull in
    # sqlite_vec/model2vec (asserted by the test suite).
    from chief_obsidian_memory.index import VaultIndex

    index = VaultIndex(vault, index_home, settings)
    # ambient_candidates(), not search(): the gate judges each candidate alone,
    # so coverage across both halves of the index beats a ranked list here.
    # It may build/self-heal the store, so serialize — two parallel firings
    # must not race a concurrent create/rebuild of the same SQLite file.
    with build_lock:
        return index.ambient_candidates(query, settings.top_k)


def _vault(settings: MemorySettings) -> Path | None:
    """The first configured vault path that exists, or None (recall no-ops)."""
    for candidate in settings.vault_paths:
        path = Path(candidate)
        if path.is_dir():
            return path
    return None
