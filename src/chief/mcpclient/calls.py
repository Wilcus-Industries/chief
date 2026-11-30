"""Running one tool on a live MCP session."""

import asyncio
from dataclasses import dataclass
from typing import Any

from mcp import ClientSession
from mcp.types import TextContent


@dataclass
class Live:
    """The open session of one connection, and a flag that it has ended."""

    session: ClientSession
    gone: asyncio.Event


async def call_tool(
    live: Live,
    tool_name: str,
    arguments: dict[str, Any],
    meta: dict[str, Any] | None = None,
) -> str | None:
    """Call one tool on a live session and return its text.

    Args:
        live: The open session and its ended flag.
        tool_name: The server's own name for the tool.
        arguments: Arguments to pass to the tool.
        meta: Sent on the request as ``_meta`` (the calling chief session, for a
            ``session_context`` server).

    Returns:
        The tool's text (``error: ...`` when it reports one), or ``None`` if the
        connection ended before it answered.
    """
    # A request in flight when its transport dies is never answered (the SDK's
    # session cannot deliver its "connection closed" error from inside the very
    # teardown that raised), so race against ``gone`` or the call waits forever.
    work = asyncio.ensure_future(
        live.session.call_tool(tool_name, arguments, meta=meta)
    )
    watch = asyncio.ensure_future(live.gone.wait())
    try:
        await asyncio.wait({work, watch}, return_when=asyncio.FIRST_COMPLETED)
    finally:
        watch.cancel()
        if not work.done():
            work.cancel()
    if not work.done() or work.cancelled():
        return None
    result = work.result()
    text = "\n".join(c.text for c in result.content if isinstance(c, TextContent))
    return f"error: {text}" if result.isError else text
