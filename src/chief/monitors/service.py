"""Monitor service: persists monitors, watches the bus, wakes the agent.

Predicates come in two kinds: ``code`` (a cheap regex over one event payload
field) and ``classifier`` (a named categorical-label classifier, which must be
scoped — see predicate.py). The tool's three forms are ``pattern`` (code),
``instruction`` (sugar for the wake-judge classifier), and ``classifier``.
Routing an event to its wakes lives in router.py, matching and the injection
screen in gate.py, and what a judge reads and a wake carries (the thread's
chat log) in wake.py.
"""

import logging
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select

from chief.bus import EventBus
from chief.classifiers import Classifier, ClassifierDef
from chief.contacts import Roster
from chief.monitors.gate import MonitorGate
from chief.monitors.history import HistorySource, SeenCursors
from chief.monitors.predicate import is_unscoped_classifier
from chief.monitors.router import MonitorRouter, WakeAgent
from chief.monitors.transcript import Namer
from chief.monitors.wake import WakeLog
from chief.persistence.db import SessionFactory
from chief.persistence.models import MonitorRow
from chief.persistence.store import MessageStore
from chief.screen import Screen

logger = logging.getLogger(__name__)

__all__ = ["MonitorService", "WakeAgent"]


class MonitorService:
    """Loads monitors, subscribes to the bus, and fires wakes."""

    def __init__(
        self,
        factory: SessionFactory,
        bus: EventBus,
        wake: WakeAgent,
        classifier: Classifier,
        screen: Screen | None = None,
        owner_handles: tuple[str, ...] = (),
        roster: Roster | None = None,
        histories: Mapping[str, HistorySource] | None = None,
        cursors: SeenCursors | None = None,
    ) -> None:
        """Wire the service and subscribe its router to the bus.

        Args:
            factory: Database session factory.
            bus: Event bus the router subscribes to.
            wake: Runs the woken session's turn.
            classifier: Runs classifier monitors' judges.
            screen: The injection screen, or None for none.
            owner_handles: The owner's handles, for labelling speakers.
            roster: Names speakers by handle.
            histories: Each channel's thread record, by channel name.
            cursors: Per-monitor wake cursors; in-memory ones when omitted.
        """
        self._factory = factory
        self.store = MessageStore(factory)  # the tool resolves wake targets here
        self._classifier = classifier
        self._cursors = cursors or SeenCursors()
        log = WakeLog(histories or {}, Namer(roster, owner_handles), self._cursors)
        router = MonitorRouter(
            self.list_monitors, MonitorGate(classifier, screen), log, wake
        )
        bus.subscribe(router.on_event)

    async def create(
        self,
        *,
        description: str,
        watch_channel: str,
        wake_channel: str,
        wake_thread: str,
        predicate: dict[str, Any],
    ) -> int:
        """Persist a new monitor.

        Args:
            description: What the monitor is for.
            watch_channel: Channel whose events it matches.
            wake_channel: Channel of the session it wakes.
            wake_thread: Thread of the session it wakes.
            predicate: The match predicate.

        Returns:
            The new monitor's id.
        """
        async with self._factory() as db:
            row = MonitorRow(
                description=description,
                watch_channel=watch_channel,
                wake_channel=wake_channel,
                wake_thread=wake_thread,
                predicate=predicate,
            )
            db.add(row)
            await db.commit()
            return row.id

    async def list_monitors(self, include_disabled: bool = False) -> list[MonitorRow]:
        """List monitors in id order.

        Args:
            include_disabled: Also return monitors the boot sweep disabled.

        Returns:
            The monitor rows.
        """
        query = select(MonitorRow).order_by(MonitorRow.id)
        if not include_disabled:
            query = query.where(MonitorRow.enabled)
        async with self._factory() as db:
            return list(await db.scalars(query))

    async def disable_unscoped(self) -> list[tuple[int, str]]:
        """Disable unscoped classifier monitors, logging a warning for each.

        Returns:
            The id and description of every monitor disabled.
        """
        # Fail closed: these fed every stranger's message to a model. The
        # warning names them so the owner rescopes deliberately, not by
        # noticing silence.
        disabled = []
        async with self._factory() as db:
            for row in await db.scalars(select(MonitorRow).where(MonitorRow.enabled)):
                if not is_unscoped_classifier(row.predicate):
                    continue
                row.enabled = False
                disabled.append((row.id, row.description))
                logger.warning(
                    "monitor %s DISABLED, unscoped classifier (#285): %s — "
                    "recreate it with scope_sender or scope_thread",
                    row.id,
                    row.description,
                )
            await db.commit()
        return disabled

    async def retarget(
        self,
        monitor_id: int,
        target: str | None,
        default_channel: str,
        default_thread: str,
    ) -> tuple[str, str]:
        """Re-point which session a monitor wakes.

        The target is resolved only after the row is found, so a rejected
        retarget writes nothing.

        Args:
            monitor_id: The monitor to re-point.
            target: Thread key of the session to wake; None for the default.
            default_channel: Channel used when ``target`` is None.
            default_thread: Thread used when ``target`` is None.

        Returns:
            The status, ``"ok"``, ``"missing"`` or ``"unknown-target"``, and
            the new wake thread (empty unless ``"ok"``).
        """
        async with self._factory() as db:
            row = await db.get(MonitorRow, monitor_id)
            if row is None:
                return "missing", ""
            resolved = await self.store.resolve_wake_target(
                target, default_channel, default_thread
            )
            if resolved is None:
                return "unknown-target", ""
            row.wake_channel, row.wake_thread = resolved
            await db.commit()
        self._cursors.forget_monitor(monitor_id)  # the new session has no context
        return "ok", resolved[1]

    async def delete(self, monitor_id: int) -> bool:
        """Delete a monitor and forget its cursors.

        Args:
            monitor_id: The monitor to delete.

        Returns:
            True if it existed.
        """
        async with self._factory() as db:
            row = await db.get(MonitorRow, monitor_id)
            if row is None:
                return False
            await db.delete(row)
            await db.commit()
        self._cursors.forget_monitor(monitor_id)  # sqlite may reuse the id
        return True

    def forget_wake(self, wake_thread: str) -> None:
        """Forget the cursors of monitors that wake a wiped session.

        Their next wakes bring context again.

        Args:
            wake_thread: The wiped session.
        """
        self._cursors.forget_wake(wake_thread)

    def classifier_def(self, name: str) -> ClassifierDef | None:
        """Look up a classifier definition.

        Args:
            name: The classifier's name.

        Returns:
            Its definition, or None if there is none.
        """
        return self._classifier.definition(name)
