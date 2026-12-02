"""Owner slash commands: a deterministic escape hatch on every adapter.

Parsed before agent dispatch, so they work even when a session is wedged or
burning money. No model call is ever involved.
"""

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace

from chief.adapters.base import Message
from chief.agent.manager import SessionManager
from chief.config import OFF, AliasSpec
from chief.cron.service import CronService
from chief.monitors.service import MonitorService
from chief.persistence.store import MessageStore
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT, MEDIUM
from chief.skills import SkillLibrary
from chief.subagents.pool import SubagentPool

logger = logging.getLogger(__name__)

CommandHandler = Callable[[str, Message], Awaitable[str]]


class CommandSet:
    """The built-in owner commands; packages/self-edit can register more."""

    def __init__(
        self,
        manager: SessionManager,
        monitors: MonitorService,
        cron: CronService,
        store: MessageStore,
        skills: SkillLibrary | None = None,
        model_aliases: frozenset[str] = frozenset(),
        pool: SubagentPool | None = None,
        alias_settings: Mapping[str, AliasSpec] | None = None,
    ) -> None:
        """Create the command set with its built-ins registered.

        Args:
            manager: Session manager the thread commands act on.
            monitors: Source for ``/monitors``.
            cron: Source for ``/schedules``.
            store: Message store, used to find buffers to prune.
            skills: Library whose skills double as commands.
            model_aliases: Aliases ``/model`` accepts besides full model names.
            pool: Subagent pool; ``/tasks`` and ``/cancel`` exist only with it.
            alias_settings: Each model's live alias settings, which ``/effort``
                reports (the sampling policy keeps them current).
        """
        self._manager = manager
        self._monitors = monitors
        self._cron = cron
        self._store = store
        self._skills = skills
        self._model_aliases = model_aliases
        self._pool = pool
        self._alias_settings = {} if alias_settings is None else alias_settings
        self._commands: dict[str, CommandHandler] = {
            "help": self._help,
            "monitors": self._list_monitors,
            "schedules": self._list_schedules,
            "model": self._model,
            "effort": self._effort,
            "clear": self._clear,
            "prune": self._prune,
            "compact": self._compact,
            "context": self._context,
        }
        if pool is not None:
            self._commands["tasks"] = self._tasks
            self._commands["cancel"] = self._cancel

    def register(self, name: str, handler: CommandHandler) -> None:
        """Add a command, replacing any of the same name.

        Args:
            name: Command name, without the leading slash.
            handler: Async callable taking the argument text and the message.
        """
        self._commands[name] = handler

    def register_package(
        self, package: str, name: str, handler: CommandHandler
    ) -> bool:
        """Add a package's command unless the name is already taken.

        A package must never shadow a built-in (or another package's) command,
        so a clash is refused and logged rather than replacing it.

        Args:
            package: The contributing package, for the log line.
            name: Command name, without the leading slash.
            handler: Async callable taking the argument text and the message.

        Returns:
            Whether the command was added.
        """
        if name in self._commands:
            logger.error(
                "package %r: command /%s already exists; skipped", package, name
            )
            return False
        self._commands[name] = handler
        return True

    def palette(self) -> list[str]:
        """List every invocable name as ``/name``, built-ins plus loadable skills.

        Skills are live-scanned, so newly installed ones show up without a
        restart.

        Returns:
            The sorted names, for the web UI's completion menu.
        """
        names = set(self._commands)
        if self._skills is not None:
            names.update(skill.name for skill in self._skills.scan())
        return sorted(f"/{name}" for name in names)

    async def run(self, message: Message) -> str | Message | None:
        """Handle a "/command args" message.

        Args:
            message: The inbound message.

        Returns:
            A string to answer deterministically, a rewritten Message to run as
            a turn (/skill-name invocation), or None when the text isn't a
            command at all.
        """
        if not message.text.startswith("/"):
            return None
        name, _, args = message.text[1:].partition(" ")
        handler = self._commands.get(name)
        if handler is not None:
            return await handler(args.strip(), message)
        if self._skills is not None and (skill := self._skills.get(name)) is not None:
            text = (
                f"[skill invoked: /{name}]\n\n{skill.body()}\n\n"
                f"Arguments: {args.strip() or '(none)'}"
            )
            return replace(message, text=text)
        return f"unknown command /{name} — try /help"

    async def _help(self, args: str, message: Message) -> str:
        names = ", ".join(f"/{n}" for n in sorted(self._commands))
        return f"commands: {names}"

    async def _list_monitors(self, args: str, message: Message) -> str:
        rows = await self._monitors.list_monitors()
        if not rows:
            return "no monitors"
        return "\n".join(f"#{r.id} [{r.watch_channel}] {r.description}" for r in rows)

    async def _list_schedules(self, args: str, message: Message) -> str:
        rows = await self._cron.list_enabled()
        if not rows:
            return "no schedules"
        return "\n".join(f"#{r.id} [{r.spec}] {r.description}" for r in rows)

    async def _tasks(self, args: str, message: Message) -> str:
        """Describe every running subagent, across all parents."""
        return self._pool.describe() if self._pool else "no subagents"

    async def _cancel(self, args: str, message: Message) -> str:
        """Kill one subagent by id; its parent is told it was cancelled."""
        if self._pool is None or not await self._pool.cancel(args, by="owner"):
            return f"no running subagent {args}"
        return f"cancelled {args}"

    async def _clear(self, args: str, message: Message) -> str:
        """Wipe THIS thread's transcript and reset its live session."""
        await self._manager.clear(message.thread_key)
        return "cleared this thread's history"

    async def _prune(self, args: str, message: Message) -> str:
        """Delete the disposable web scratch buffers, keeping real channels."""
        targets = [
            row["thread"]
            for row in await self._store.list_sessions()
            if row["channel"] == "web" and row["thread"] != "web:main"
        ]
        pruned = sum([await self._manager.delete(t) for t in targets])
        skipped = len(targets) - pruned
        if skipped:
            return f"pruned {pruned} web buffer(s), skipped {skipped} mid-turn"
        return f"pruned {pruned} web buffer(s)"

    async def _compact(self, args: str, message: Message) -> str:
        """Force-compact a thread now, bypassing the size threshold."""
        # An argument names the target thread_key: how the nightly ``chief compact
        # <handle>`` job, arriving on a ``cli:`` socket thread, aims at the
        # owner's self-chat. No argument compacts THIS thread.
        return await self._manager.compact(args or message.thread_key)

    async def _context(self, args: str, message: Message) -> str:
        """Show how full THIS thread's context is against the compaction mark."""
        session = await self._manager.get_or_create(message.thread_key, message.channel)
        return await session.context()

    async def _model(self, args: str, message: Message) -> str:
        session = await self._manager.get_or_create(message.thread_key, message.channel)
        if not args:
            return f"model: {session.model}"
        try:
            name = validate_model_name(
                args,
                aliases=self._model_aliases,
                default_model=self._manager.default_model,
            )
        except UnknownModelError as exc:
            return f"error: {exc}"
        await self._manager.set_model(message.thread_key, message.channel, name)
        return f"model set to {name} for this thread"

    async def _effort(self, args: str, message: Message) -> str:
        """Show or set THIS thread's reasoning effort.

        ``off`` sends none for this thread; ``default`` clears its level.
        """
        tk, channel = message.thread_key, message.channel
        session = await self._manager.get_or_create(tk, channel)
        alias = self._alias_settings.get(session.model)
        configured = alias.effort if alias else None
        off = f"config has {session.model} effort off"
        if args == DEFAULT:
            await self._manager.set_effort(tk, channel, None)
        elif args:
            await self._manager.set_effort(tk, channel, args)
            reply = f"effort set to {args} for this thread"
            if configured == OFF:
                reply += f" — it applies after switching models: {off}"
            return reply
        if session.effort:
            line = f"effort: {session.effort} (this thread)"
        elif configured not in (None, OFF):
            line = f"effort: {configured} (config)"
        else:
            line = f"effort: {MEDIUM} (default)"
        return f"{line} — not sent: {off}" if configured == OFF else line
