"""Native tool interface: in-process tools the agent can call.

Tool handlers are async callables taking keyword arguments from the model's
tool call and returning a string result. Dispatch never raises on bad calls —
errors come back as model-visible result strings so the loop can self-correct.
"""

import fnmatch
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Protocol

from chief.provider.base import ToolCall, ToolSpec

logger = logging.getLogger(__name__)

ToolHandler = Callable[..., Awaitable[str]]


@dataclass(frozen=True)
class ToolContext:
    """Where a tool call came from; injected into tools that want it.

    ``subagent`` is the run id when a subagent made the call: ``thread_key`` and
    ``channel`` are then its parent's, so cards and wakes land on the parent.
    """

    thread_key: str
    channel: str
    subagent: str | None = None


@dataclass(frozen=True)
class Tool:
    """A registered native tool: its spec plus the coroutine that runs it.

    ``wants_context`` handlers receive a ``context`` keyword with the calling
    session's ToolContext (e.g. so a monitor can wake its own thread).
    """

    spec: ToolSpec
    handler: ToolHandler
    wants_context: bool = False


class ToolDispatcher(Protocol):
    """What the tool loop needs: specs for the model, dispatch for its calls."""

    def specs(self) -> list[ToolSpec]:
        """Return the tool specs to show the model."""
        ...

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run one tool call and return its result string."""
        ...


def matches(tool: str, patterns: tuple[str, ...]) -> bool:
    """Whether a tool name matches any fnmatch glob (case-sensitive).

    Args:
        tool: The tool's name.
        patterns: The globs.

    Returns:
        True when any glob matches.
    """
    return any(fnmatch.fnmatchcase(tool, pattern) for pattern in patterns)


class FilteredDispatcher:
    """A ToolDispatcher that shows and runs only the tools ``allowed`` admits.

    Subclasses define ``allowed`` and the ``refusal`` returned (``{name}`` is
    the tool) when the model calls a tool it was not shown.
    """

    refusal = "error: tool '{name}' is not available here"

    def __init__(self, inner: ToolDispatcher) -> None:
        """Wrap a dispatcher.

        Args:
            inner: The dispatcher being filtered.
        """
        self._inner = inner

    def allowed(self, name: str) -> bool:
        """Whether a tool is shown and runnable; every tool by default.

        Args:
            name: The tool's name.

        Returns:
            True to admit it.
        """
        return True

    def specs(self) -> list[ToolSpec]:
        """List the specs of the admitted tools.

        Returns:
            The inner dispatcher's specs, minus the filtered ones.
        """
        return [s for s in self._inner.specs() if self.allowed(s.name)]

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run an admitted tool call, refusing any other.

        Args:
            call: The tool call the model made.
            context: Passed through to the inner dispatcher.

        Returns:
            The tool's result, or the refusal for a filtered tool.
        """
        if not self.allowed(call.name):
            return self.refusal.format(name=call.name)
        return await self._inner.dispatch(call, context)


class ToolRegistry:
    """Holds the tools exposed to the model and dispatches its calls."""

    def __init__(self) -> None:
        """Start with no tools registered."""
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool, *, replace: bool = False) -> None:
        """Add a tool to the registry.

        Args:
            tool: The tool to add.
            replace: Allow overwriting a tool of the same name (MCP reconnects
                re-register their tools).

        Raises:
            ValueError: If the name is already registered and ``replace`` is
                false.
        """
        if not replace and tool.spec.name in self._tools:
            raise ValueError(f"duplicate tool name: {tool.spec.name}")
        self._tools[tool.spec.name] = tool

    def specs(self) -> list[ToolSpec]:
        """Return every registered tool spec, for the provider call."""
        return [tool.spec for tool in self._tools.values()]

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Run one tool call; any failure comes back as an error string.

        Args:
            call: The model's tool call.
            context: Where the call came from; passed only to tools that want it.

        Returns:
            The tool's result, or an ``error: …`` string for an unknown tool,
            bad arguments, or a failed handler.
        """
        tool = self._tools.get(call.name)
        if tool is None:
            names = ", ".join(sorted(self._tools)) or "(none)"
            return (
                f"error: unknown tool '{call.name}'. Your native tools are: "
                f"{names}. If '{call.name}' is a skill or a CLI, use "
                "load_skill or run it with the shell tool."
            )
        kwargs = dict(call.arguments)
        if tool.wants_context:
            kwargs["context"] = context
        try:
            return await tool.handler(**kwargs)
        except TypeError as exc:
            return f"error: bad arguments for '{call.name}': {exc}"
        except Exception as exc:
            logger.exception("tool %s failed with args %s", call.name, call.arguments)
            return f"error: tool '{call.name}' failed: {exc}"
