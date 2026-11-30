"""The observer hub: fan-out of activity frames to dashboard SSE clients.

A core seam decoupled from origin channels and from the monitor EventBus.
Each connected client subscribes to at most one thread (its focused buffer).
Coarse ``tick`` frames broadcast to every client (the sidebar); rich frames
(``inbound``/``delta``/``tool``/``final``) target only the clients watching
that exact thread. Web clients subscribe via ``listen(thread)`` and read
frames off the returned queue.
"""

import asyncio
from typing import Any

Frame = dict[str, Any]


class ObserverHub:
    """In-process broadcast of activity frames to connected observers."""

    def __init__(self) -> None:
        """Create a hub with no observers."""
        self._watchers: dict[asyncio.Queue[Frame], str | None] = {}

    def listen(self, thread: str | None = None) -> asyncio.Queue[Frame]:
        """Register a new observer; pair with ``drop`` on disconnect.

        Args:
            thread: Thread the observer watches; None receives coarse frames only.

        Returns:
            The queue frames arrive on.
        """
        queue: asyncio.Queue[Frame] = asyncio.Queue()
        self._watchers[queue] = thread
        return queue

    def drop(self, queue: asyncio.Queue[Frame]) -> None:
        """Unregister an observer; unknown queues are ignored.

        Args:
            queue: The queue ``listen`` returned.
        """
        self._watchers.pop(queue, None)

    def broadcast(self, frame: Frame) -> None:
        """Deliver a frame to every connected observer (coarse reach).

        Args:
            frame: The frame to deliver.
        """
        for queue in self._watchers:
            queue.put_nowait(frame)

    def is_watched(self, thread: str) -> bool:
        """Tell whether any connected client has a thread as its focused buffer.

        Args:
            thread: Thread key to look for.

        Returns:
            True if some observer is watching that thread.
        """
        # ponytail: O(n) scan over connected clients; fine at LAN single-owner scale
        return thread in self._watchers.values()

    def to_watchers(self, thread: str, frame: Frame) -> None:
        """Deliver a rich frame only to the clients watching a thread.

        Args:
            thread: Thread key the frame belongs to.
            frame: The frame to deliver.
        """
        for queue, watched in self._watchers.items():
            if watched == thread:
                queue.put_nowait(frame)

    def tick(self, thread_key: str, channel: str, preview: str) -> None:
        """Broadcast one coarse activity tick for a completed turn.

        Args:
            thread_key: Thread the turn ran on.
            channel: Channel the turn ran on.
            preview: Short text shown in the sidebar.
        """
        self.broadcast(
            {
                "type": "tick",
                "thread": thread_key,
                "channel": channel,
                "preview": preview,
            }
        )

    def close(self) -> None:
        """Signal every observer to end its stream (daemon shutdown)."""
        for queue in self._watchers:
            queue.put_nowait({"type": "closed"})
