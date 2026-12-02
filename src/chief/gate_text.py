"""The strings the gate emits.

These are the announce line to the owner and the denial back to the model;
``gate.py`` decides and enforces.

The old denial ("denied by the gate") said only that something refused, which
reliably produced the wrong next move — denied ``write_file``, the model
reaches for a ``shell`` heredoc and gets the same effect anyway. So both texts
name the workarounds and forbid them.

They are two texts rather than one because the right next move differs. A card
decline is a decision the owner can revisit, so it may be retried once they
say so; a never-list entry can only be changed by the owner editing config, so
the model must not go looking for another route — including editing that
config itself, which the self-edit skill otherwise teaches it to do.
"""

import json

from chief.provider.base import ToolCall

# Arguments are rendered into the announcement line; a shell heredoc or a
# whole file body would otherwise flood the owner's channel.
ANNOUNCE_ARG_LIMIT = 160

# Marks a refusal; the announcer keeps these lines on channels that mute the rest.
DENIED_SUFFIX = " — denied by the gate"


def announce_text(
    call: ToolCall, *, denied: bool = False, by: str | None = None
) -> str:
    """Build the one-line "running this now" notice for a non-card tool call.

    Args:
        call: The tool call being announced.
        denied: Whether the call is being refused.
        by: The package whose pre_tool hook refused it; its refusal gets its own
            suffix, so a channel that keeps only the gate's refusals (iMessage)
            stays quiet about it.

    Returns:
        The notice, with the arguments truncated to ``ANNOUNCE_ARG_LIMIT``.
    """
    arguments = json.dumps(call.arguments, default=str)
    if len(arguments) > ANNOUNCE_ARG_LIMIT:
        arguments = arguments[:ANNOUNCE_ARG_LIMIT] + "…"
    suffix = (f" — denied by {by}" if by else DENIED_SUFFIX) if denied else ""
    return f"⚙ {call.name} {arguments}{suffix}"


def card_denied(tool_name: str) -> str:
    """Build the denial for a tool whose approval card did not come back a yes.

    Args:
        tool_name: The tool that was refused.

    Returns:
        The error text for the model.
    """
    # ``Approval.DENY`` also covers the timeout, an unparseable answer, and a
    # card refused because one was already pending, so this must not claim the
    # owner typed "no", only that no approval arrived.
    return (
        f"error: the owner did not approve tool {tool_name!r} — they declined, "
        "or the card went unanswered. Treat this as a no. Do not retry it on "
        "your own and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop and tell the owner what you were "
        "about to do and why; if they then tell you to go ahead, you may."
    )


def never_denied(tool_name: str) -> str:
    """Build the denial for a tool on the gate's never list.

    Args:
        tool_name: The tool that was refused.

    Returns:
        The error text for the model.
    """
    return (
        f"error: tool {tool_name!r} is on the gate's never list. No approval "
        "card can lift that — only the owner can, by changing `gate.never` in "
        "config.yaml. Do not retry it, do not edit that config yourself to "
        "lift it, and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop this line of work and tell the "
        "owner what you needed it for."
    )


def hook_denied(tool_name: str, package: str) -> str:
    """Build the denial for a call a package's pre_tool hook refused.

    Args:
        tool_name: The tool that was refused.
        package: The package that refused it.

    Returns:
        The error text for the model.
    """
    # The same shape as a card decline: the owner can overrule it by saying so,
    # so the model is told to stop and ask, not to route around it.
    return (
        f"error: the {package} package refused tool {tool_name!r} on the owner's "
        "behalf. Treat this as a no. Do not retry it on your own and do not reach "
        "the same effect another way (a shell equivalent, a different tool). Stop "
        "and tell the owner what you were about to do and why; if they then tell "
        "you to go ahead, you may try again."
    )
