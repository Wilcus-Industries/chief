"""Map one polled ``chat.db`` row to the Message chief delivers, or skip it.

Split from ``imessage.py`` (the poll loop) to keep it under the length cap:
this is the pure part — who the sender is, which thread, whether it is
chief's own echo — with no I/O.
"""

from chief.adapters.base import Message
from chief.adapters.imessage_store import sent_at

BOT_PREFIX = "\U0001f916 "  # 🤖 — marks chief's replies in the shared self-chat
# Senders that mean something to the dispatcher. A raw handle spelled like one
# (an SMS alphanumeric sender ID "owner") must never be read as it.
RESERVED_SENDERS = ("owner", "system")


def map_row(
    channel: str,
    sender: str,
    text: str,
    from_me: int,
    group_chat: str | None,
    in_self: int,
    date: int,
    owner_handles: frozenset[str],
    dedicated: bool,
) -> Message | None:
    """Turn a polled row into a deliverable Message, or None to skip it.

    A group message threads on its chat, not on whoever spoke — the one
    case where ``sender`` and ``thread_key`` differ. Groups are never the
    owner's self-chat, so they take the stranger path: published for
    monitors, never answered. Which groups matter is monitor policy.

    Args:
        channel: Channel name stamped on the Message.
        sender: The row's handle.
        text: The row's text.
        from_me: Whether the row is an ``is_from_me`` send.
        group_chat: The group's chat identifier, None for a one-to-one chat.
        in_self: Whether the row is in the owner's self-chat.
        date: The row's raw ``message.date``.
        owner_handles: The owner's handles.
        dedicated: Whether chief has its own Apple ID, so replies carry no prefix.

    Returns:
        The Message, or None for an empty row, chief's own echo, or a send to
        someone else.
    """
    if not text:
        return None  # attachment-only row: attributedBody held no text
    if text.startswith(BOT_PREFIX) and not dedicated:
        return None  # chief's own reply echoing back through the store
    if from_me and not in_self:
        return None  # owner->friend sent copy: not the self-chat
    at = sent_at(date)  # when it was sent, not polled: a backlog is old news
    raw = f"handle:{sender}" if sender in RESERVED_SENDERS else sender
    if group_chat is not None:
        # Raw sender, never "owner", even for an owner handle: that would
        # take the dispatcher's owner path, replying to a group thread_key
        # the one-to-one send path cannot address — and would let anyone in
        # the group present as the owner (docs/SECURITY.md).
        return Message(
            channel=channel,
            sender=raw,
            thread_key=group_chat,
            text=text,
            at=at,
        )
    mapped = "owner" if (in_self or sender in owner_handles) else raw
    return Message(channel=channel, sender=mapped, thread_key=raw, text=text, at=at)
