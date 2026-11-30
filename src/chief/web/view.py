"""Pure view helpers: turn stored wire messages into display rows."""

import json
from typing import Any


def _content_text(content: Any) -> str:
    """Return the text of a wire message's content, ignoring non-text blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            block.get("text", "")
            for block in content
            if isinstance(block, dict) and block.get("type") == "text"
        )
    return ""


def render_transcript(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map stored wire messages to display rows the UI renders, in order.

    A user/assistant message with text becomes an ``{role: owner|chief, text}``
    row. Each tool call becomes its own ``{role: tool, call_id, name}`` row with
    no args or result (see :func:`find_tool_call`), so the payload tracks message
    count, not tool-output size. System prompts and bare tool-result messages
    drop out.

    Args:
        messages: Stored wire messages, oldest first.

    Returns:
        The display rows.
    """
    rows: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        # Stored reasoning (display only) leads the step it produced.
        thinking = str(message.get("reasoning") or "").strip()
        if thinking:
            rows.append({"role": "thinking", "text": thinking})
        text = _content_text(message.get("content")).strip()
        if text:
            rows.append({"role": "owner" if role == "user" else "chief", "text": text})
        for call in message.get("tool_calls") or []:
            function = call.get("function", {})
            rows.append(
                {
                    "role": "tool",
                    "call_id": call.get("id", ""),
                    "name": function.get("name", ""),
                }
            )
    return rows


def find_tool_call(
    messages: list[dict[str, Any]], call_id: str
) -> tuple[str, dict[str, Any], str | None] | None:
    """Find one tool call's name, parsed args, and result in a transcript.

    Args:
        messages: Stored wire messages, oldest first.
        call_id: The tool call's id.

    Returns:
        ``(name, args, result)``, where ``result`` is None while the call has
        no result yet (the turn is still running, or a crash left it unrepaired).
        None outright when the call id is absent: the turn has not reached it,
        or compaction folded it away.
    """
    name: str | None = None
    args: dict[str, Any] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls") or []:
            if call.get("id") == call_id:
                function = call.get("function", {})
                name = function.get("name", "")
                args = _parse_args(function.get("arguments"))
    if name is None:
        return None
    for message in messages:
        if message.get("role") == "tool" and message.get("tool_call_id") == call_id:
            return name, args, str(message.get("content", ""))
    return name, args, None


def tool_call_response(
    messages: list[dict[str, Any]], call_id: str, busy: bool
) -> dict[str, Any]:
    """Build the lazy tool-call endpoint's JSON body.

    Args:
        messages: Stored wire messages, oldest first.
        call_id: The tool call's id.
        busy: Whether the thread's live session is mid-turn; the only signal
            left once the call id is not in the transcript at all.

    Returns:
        ``ok`` with name, args and result, or a ``pending`` / ``compacted``
        status (see :func:`find_tool_call`).
    """
    found = find_tool_call(messages, call_id)
    if found is None:
        return {"status": "pending" if busy else "compacted"}
    name, args, result = found
    if result is None:
        return {"status": "pending"}
    return {"status": "ok", "name": name, "args": args, "result": result}


def _parse_args(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, str):
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}
