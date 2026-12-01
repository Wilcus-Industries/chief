"""Native tool: end an iMessage turn without sending the owner anything.

The handler only decides whether the call is allowed; the tool loop
(:mod:`chief.agent.loop`) sees an accepted call and ends the turn there, and
the dispatcher sends nothing for a silent result.
"""

from chief.provider.base import ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry

END_TURN_SILENT = "end_turn_silent"
# The loop tells an accepted call from a refused one by this exact result.
ACCEPTED = "ok: turn ended, nothing sent"

_SPEC = ToolSpec(
    name=END_TURN_SILENT,
    description=(
        "End this turn WITHOUT sending a message. iMessage threads only. Use "
        "it when nothing is worth the owner's attention — a stale or duplicate "
        "alert, a wake that needs no action. Call it alone, as your last "
        "action: the turn stops at once and any text beside it is not sent. "
        "Other tool calls earlier in the turn are still announced as usual."
    ),
    parameters={"type": "object", "properties": {}},
    read_only=True,  # sends and changes nothing, so it needs no approval card
    announce=False,  # a "tool ran" notice is itself a message to the owner
)


def register_end_turn_silent_tool(registry: ToolRegistry) -> None:
    """Register ``end_turn_silent``.

    Args:
        registry: Registry to add the tool to.
    """

    async def end_turn_silent(context: ToolContext | None = None) -> str:
        if context is None or context.subagent is not None:
            return "error: end_turn_silent is for a session's own turn"
        if context.channel != "imessage":
            return "error: end_turn_silent only works on iMessage threads"
        return ACCEPTED

    registry.register(Tool(_SPEC, end_turn_silent, wants_context=True))
