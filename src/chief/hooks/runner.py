"""Resilient hook execution, the <hook> render format, and system assembly.

Every hook runs under a timeout; a slow or raising hook is logged at ERROR and
dropped, never propagated into the turn. Context hooks (pre_turn,
session_start) return text collected as ``(package, text)``; observers
(post_turn) return nothing. ``assemble_system`` composes the per-turn system
message so the session stays thin.
"""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from chief.agent.loop import TurnResult
from chief.hooks.context import TurnContext

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry

ContextEntry = tuple[str, Callable[[TurnContext], Awaitable[str | None]]]
PostEntry = tuple[str, Callable[[TurnResult, list[dict[str, Any]]], Awaitable[None]]]


async def run_context_hooks(
    entries: list[ContextEntry],
    turn: TurnContext,
    timeout: float,
    logger: logging.Logger,
) -> list[tuple[str, str]]:
    """Run each context hook under a timeout, collecting non-empty text.

    A hook that raises or exceeds the timeout is logged and dropped; the other
    contributions are unaffected. Used for both pre_turn and session_start.

    Args:
        entries: The ``(package, hook)`` pairs to run.
        turn: The per-turn context handed to every hook.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        ``(package, text)`` for each hook that returned text.
    """
    contributions: list[tuple[str, str]] = []
    for name, fn in entries:
        try:
            text = await asyncio.wait_for(fn(turn), timeout)
        except Exception:
            logger.error("hook %r failed; dropping contribution", name, exc_info=True)
            continue
        if text:
            contributions.append((name, text))
    return contributions


async def run_post_turn(
    entries: list[PostEntry],
    result: TurnResult,
    messages: list[dict[str, Any]],
    timeout: float,
    logger: logging.Logger,
) -> None:
    """Run each post_turn observer under a timeout, logging and dropping failures.

    Args:
        entries: The ``(package, hook)`` pairs to run.
        result: The finished turn.
        messages: The thread's transcript after the turn.
        timeout: Seconds each observer may take.
        logger: Where failed observers are logged.
    """
    for name, fn in entries:
        try:
            await asyncio.wait_for(fn(result, messages), timeout)
        except Exception:
            logger.error("post_turn hook %r failed", name, exc_info=True)


# The block delimiter and the name-attribution attribute are trusted structure;
# no untrusted text may be able to forge either. Contributed text *and* tool
# payloads may be attacker-influenced (retrieved/relayed content, e.g. #207),
# so a ``<hook``/``</hook`` in them is neutralized and a name is reduced to a
# slug.
_HOOK_TAG = re.compile(r"<(/?hook)", re.IGNORECASE)
_UNSAFE_NAME_CHAR = re.compile(r"[^a-zA-Z0-9._-]")


def neutralize_hook_tags(text: str) -> str:
    """Entity-escape ``<hook`` and ``</hook`` sequences in untrusted text.

    Args:
        text: Text that may be attacker-influenced.

    Returns:
        ``text`` with only those sequences escaped, so it cannot forge or
        close a delimiter; everything else is verbatim.
    """
    return _HOOK_TAG.sub(r"&lt;\1", text)


def _sanitize_package_name(name: str) -> str:
    """Reduce a package name to the slug charset ``[a-zA-Z0-9._-]``.

    A crafted name can then neither break the ``source="..."`` attribute nor
    carry a path separator.

    Args:
        name: The package name.

    Returns:
        ``name`` with every other character dropped.
    """
    return _UNSAFE_NAME_CHAR.sub("", name)


def is_safe_package_name(name: str) -> bool:
    """Check that a package name is already a clean, non-traversal slug.

    The loader skips packages that fail this before any mkdir.

    Args:
        name: The package name.

    Returns:
        True when ``name`` is non-empty, unchanged by sanitizing, and not
        ``.`` or ``..``.
    """
    return (
        bool(name) and name == _sanitize_package_name(name) and name not in (".", "..")
    )


def render_block(package: str, text: str) -> str:
    """Render a context contribution as a delimited, name-attributed block.

    The block format is fixed structure; ``package`` and ``text`` are
    sanitized so neither can forge attribution or a delimiter.

    Args:
        package: The contributing package's name.
        text: The contributed text.

    Returns:
        The ``<hook source="...">`` block, with leading blank lines.
    """
    source = _sanitize_package_name(package)
    body = neutralize_hook_tags(text)
    return f'\n\n<hook source="{source}">\n{body}\n</hook>'


async def assemble_system(
    *,
    base: str,
    soul_reader: Callable[[], str],
    hooks: "HookRegistry | None",
    turn: TurnContext,
    first_turn: bool,
    timeout: float,
    logger: logging.Logger,
) -> str:
    """Compose the per-turn system message.

    Soul on top, then base + origin note, then each package contribution as a
    name-sorted <hook> block.

    Args:
        base: The base system prompt.
        soul_reader: Returns the soul text.
        hooks: Registry of context hooks, or None for just soul + base.
        turn: Forwarded to every context hook.
        first_turn: Whether to also run the session_start hooks.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The assembled system message.
    """
    # Soul keeps its legacy "{soul}\n\n{base}" placement, never a <hook> block,
    # but still runs through the same resilient runner.
    soul = await run_context_hooks(
        [("soul", _sync(soul_reader))], turn, timeout, logger
    )
    system = f"{soul[0][1]}\n\n{base}" if soul else base
    if hooks is None:
        return system
    blocks = await run_context_hooks(hooks.pre_turn(), turn, timeout, logger)
    if first_turn:
        blocks += await run_context_hooks(hooks.session_start(), turn, timeout, logger)
    for package, text in sorted(blocks, key=lambda block: block[0]):
        system += render_block(package, text)
    return system


def _sync(
    reader: Callable[[], str],
) -> Callable[[TurnContext], Awaitable[str | None]]:
    """Adapt the sync soul reader to the async one-arg context-hook seam."""

    async def read(_turn: TurnContext) -> str | None:
        return reader()

    return read
