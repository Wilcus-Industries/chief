"""HookRegistry: package-tagged agent-loop hook registrations.

Four kinds, each an async callable a package registers under its name:

- ``pre_turn`` ``(turn) -> str | None`` — context added to every turn
- ``session_start`` ``(turn) -> str | None`` — context on a thread's first turn
- ``post_turn`` ``(result, messages) -> None`` — observes a finished turn
- ``post_tool`` ``(call, result) -> Annotate | Veto | None`` — screens a tool
  result before the model sees it (:mod:`chief.hooks.posttool`)

Context hooks receive a :class:`TurnContext` (the inbound text, recent
transcript, sender, thread, channel) so they can judge relevance and gate on
who is speaking.

Read accessors return entries sorted by package name (stable), so a package's
placement in the assembled prompt is deterministic regardless of the order it
registered or was discovered in.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from chief.agent.loop import TurnResult
from chief.hooks.context import TurnContext
from chief.hooks.posttool import PostToolHook

PreTurnHook = Callable[[TurnContext], Awaitable[str | None]]
SessionStartHook = Callable[[TurnContext], Awaitable[str | None]]
PostTurnHook = Callable[[TurnResult, list[dict[str, Any]]], Awaitable[None]]


class HookRegistry:
    """Central store of every installed package's hook registrations."""

    def __init__(self) -> None:
        """Start with no hooks registered."""
        self._pre_turn: list[tuple[str, PreTurnHook]] = []
        self._session_start: list[tuple[str, SessionStartHook]] = []
        self._post_turn: list[tuple[str, PostTurnHook]] = []
        self._post_tool: list[tuple[str, PostToolHook]] = []

    def register_pre_turn(self, package: str, fn: PreTurnHook) -> None:
        """Register a ``pre_turn`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._pre_turn.append((package, fn))

    def register_session_start(self, package: str, fn: SessionStartHook) -> None:
        """Register a ``session_start`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._session_start.append((package, fn))

    def register_post_turn(self, package: str, fn: PostTurnHook) -> None:
        """Register a ``post_turn`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._post_turn.append((package, fn))

    def register_post_tool(self, package: str, fn: PostToolHook) -> None:
        """Register a ``post_tool`` hook.

        Args:
            package: Name of the contributing package.
            fn: The hook callable.
        """
        self._post_tool.append((package, fn))

    def pre_turn(self) -> list[tuple[str, PreTurnHook]]:
        """Return the ``pre_turn`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._pre_turn, key=lambda entry: entry[0])

    def session_start(self) -> list[tuple[str, SessionStartHook]]:
        """Return the ``session_start`` hooks as ``(package, hook)``, by package."""
        return sorted(self._session_start, key=lambda entry: entry[0])

    def post_turn(self) -> list[tuple[str, PostTurnHook]]:
        """Return the ``post_turn`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._post_turn, key=lambda entry: entry[0])

    def post_tool(self) -> list[tuple[str, PostToolHook]]:
        """Return the ``post_tool`` hooks as ``(package, hook)``, by package name."""
        return sorted(self._post_tool, key=lambda entry: entry[0])


class PackageHookRegistrar:
    """Per-package facade handed to a package's ``register(context, hooks)``.

    Its decorator-style methods tag every registration with the package name,
    so the registry can attribute and order contributions. Each returns the
    function it was given, so ``@hooks.pre_turn`` reads as a decorator.
    """

    def __init__(self, registry: HookRegistry, package: str) -> None:
        """Bind the facade to a registry and a package name.

        Args:
            registry: The central registry to register into.
            package: Name every registration is tagged with.
        """
        self._registry = registry
        self._package = package

    def pre_turn(self, fn: PreTurnHook) -> PreTurnHook:
        """Register a ``pre_turn`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_pre_turn(self._package, fn)
        return fn

    def session_start(self, fn: SessionStartHook) -> SessionStartHook:
        """Register a ``session_start`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_session_start(self._package, fn)
        return fn

    def post_turn(self, fn: PostTurnHook) -> PostTurnHook:
        """Register a ``post_turn`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_post_turn(self._package, fn)
        return fn

    def post_tool(self, fn: PostToolHook) -> PostToolHook:
        """Register a ``post_tool`` hook under this package.

        Args:
            fn: The hook callable.

        Returns:
            ``fn`` unchanged, so this works as a decorator.
        """
        self._registry.register_post_tool(self._package, fn)
        return fn
