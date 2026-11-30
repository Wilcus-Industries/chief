"""Thin unix-socket client for the daemon.

Shared wire encoding for the interactive ``chief-cli`` REPL and one-shot control
commands like ``chief compact``. The protocol is newline-delimited JSON:
outbound ``{"thread", "text"}``; inbound ``{"type": "delta"|"final", "text", ...}``.
"""

import asyncio
import json


def encode(thread: str, text: str) -> bytes:
    """Frame one outbound message for the daemon socket.

    Args:
        thread: Conversation thread name.
        text: The message text.

    Returns:
        The newline-terminated JSON bytes to write.
    """
    return json.dumps({"thread": thread, "text": text}).encode() + b"\n"


async def send_once(
    socket_path: str, thread: str, text: str, *, read_timeout: float = 300.0
) -> str:
    """Send one message, return the daemon's final reply text, and disconnect.

    Deltas (if any) are accumulated; the final frame's own text wins when set.

    Args:
        socket_path: The daemon's unix socket.
        thread: Conversation thread name.
        text: The message text.
        read_timeout: Seconds the daemon may stay silent, so a manual ``chief
            compact`` at a terminal can't hang forever.

    Returns:
        The reply text.

    Raises:
        ConnectionError: If the daemon is unreachable, sends a malformed frame,
            closes early, or stays silent past ``read_timeout``.
    """
    try:
        reader, writer = await asyncio.open_unix_connection(socket_path)
    except (ConnectionRefusedError, FileNotFoundError) as exc:
        raise ConnectionError(
            f"cannot reach daemon at {socket_path} — is chief running?"
        ) from exc
    try:
        writer.write(encode(thread, text))
        await writer.drain()
        streamed: list[str] = []
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), timeout=read_timeout)
            except TimeoutError as exc:
                raise ConnectionError(
                    f"daemon silent for {read_timeout:.0f}s — giving up"
                ) from exc
            if not line:
                raise ConnectionError("daemon closed the connection before replying")
            try:
                frame = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ConnectionError(f"daemon sent a malformed frame: {exc}") from exc
            if frame.get("type") == "delta":
                streamed.append(frame.get("text", ""))
            else:
                return frame.get("text") or "".join(streamed)
    finally:
        writer.close()
