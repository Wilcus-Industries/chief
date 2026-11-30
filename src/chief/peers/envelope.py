"""The peer message envelope and how a receiver sees it.

A plain envelope, not an A2A Task (PRD #308): ``{id, from, to, reply_to?,
text}``, text only. It would sit inside a Task unchanged if a network
transport ever arrives. The receiver reads the header to learn who sent it and
which id to answer with ``reply_to``. Keep the header shape stable: core skills
(e.g. relaying a forwarded note back to its sender) key on it.
"""

import secrets
from dataclasses import dataclass

from chief.policy import frame_untrusted


@dataclass(frozen=True)
class PeerMessage:
    """One message between two sessions (or a subagent and its parent)."""

    id: str
    sender: str
    to: str
    text: str
    reply_to: str | None = None


def new_id() -> str:
    """Mint a fresh message id of the form ``m-<8 hex>``."""
    return f"m-{secrets.token_hex(4)}"


def session_label(thread_key: str) -> str:
    """Name a session sender for the message header.

    Args:
        thread_key: The sending session's thread_key.

    Returns:
        The header label.
    """
    return f"session {thread_key}"


def subagent_label(run_id: str, agent_name: str) -> str:
    """Name a subagent sender for the message header.

    Args:
        run_id: The subagent's run id.
        agent_name: The subagent's agent name.

    Returns:
        The header label.
    """
    return f"subagent {run_id} ({agent_name})"


def render(
    message: PeerMessage,
    label: str,
    warning: str | None = None,
    untrusted: bool = False,
) -> str:
    """Render the text a receiver gets as its turn input or injected message.

    Args:
        message: The message to render.
        label: The sender's header label.
        warning: Loop warning to append after the frame, if any.
        untrusted: Whether the sender's thread reaches a non-owner, so the body
            may carry injected text; wraps it in the nonce frame a monitor
            wake gets.

    Returns:
        ``[message m-… from <label> re m-…]``, the body, ``[end message m-…]``,
        then any warning (code's, so outside the frame).
    """
    regarding = f" re {message.reply_to}" if message.reply_to else ""
    # The close marker carries the id, minted after the sender wrote its text,
    # so a body can't fake its end and forge a second header.
    body = frame_untrusted(message.text) if untrusted else message.text
    text = (
        f"[message {message.id} from {label}{regarding}]\n{body}\n"
        f"[end message {message.id}]"
    )
    return f"{text}\n{warning}" if warning else text
