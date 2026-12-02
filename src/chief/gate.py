"""The tool gate: thin, code-enforced safety.

NEVER and APPROVED lists decide most calls; read-only tools auto-approve; a
package's ``pre_tool`` hook may then decide what is left, before the approved
list (``chief.hooks.pretool``); the remaining gray zone raises an approval card
(where it lands: ``gate_surface``). From
a card the owner can approve once or "always allow" a tool, which persists it
to the approved set (#187). Every call that does *not* raise a card is instead
announced on the session's surface as it starts (on an iMessage thread only a refusal:
``gate_surface``), so an approved or "always" tool stays visible to the owner
instead of running silently. Everything
behavioral lives in prompts — this file only enforces.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path

from chief.approvals import Approval
from chief.audit import AuditLog
from chief.gate_text import announce_text, card_denied, hook_denied, never_denied
from chief.hooks.pretool import PreTool, Verdict
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import ToolContext, ToolDispatcher

logger = logging.getLogger(__name__)


class Decision(Enum):
    """What the gate does with a tool call."""

    NEVER = "never"
    APPROVED = "approved"
    ASK = "ask"


# Approved by core itself, not by config: they only ever hand the owner a login
# link or take back what the owner pasted, and a card would put a prompt in
# front of a flow the owner has already started. ``never`` still wins.
CORE_APPROVED: frozenset[str] = frozenset({"server_login", "server_login_complete"})


@dataclass
class GatePolicy:
    """The code-enforced lists; anything on neither list asks.

    ``approved`` is a live set — an "always allow" answer adds to it so the
    tool stops asking for the rest of the process (and is persisted so it
    survives a restart). A ``"*"`` entry in ``approved`` matches every tool
    name (the config-driven "all tools" switch); ``never`` still takes
    precedence over it.
    """

    never: frozenset[str] = frozenset()
    approved: set[str] = field(default_factory=set)

    def decide(self, tool_name: str) -> Decision:
        """Classify a tool by the lists; ``never`` wins over every approval.

        Args:
            tool_name: Name of the tool being called.

        Returns:
            ``NEVER``, ``APPROVED``, or ``ASK`` when on neither list.
        """
        if tool_name in self.never:
            return Decision.NEVER
        if tool_name in CORE_APPROVED:
            return Decision.APPROVED
        if "*" in self.approved or tool_name in self.approved:
            return Decision.APPROVED
        return Decision.ASK

    def allow_always(self, tool_name: str) -> None:
        """Add a tool to the approved set for the rest of the process.

        Args:
            tool_name: Tool the owner chose to stop being asked about.
        """
        self.approved.add(tool_name)


AskApproval = Callable[[ToolContext, str], Awaitable[Approval]]
AllowAlways = Callable[[str], None]
Announce = Callable[[ToolContext, str], Awaitable[None]]


def load_approved(path: Path) -> set[str]:
    """Read the persisted "always allow" tool names.

    Args:
        path: JSON file written by ``save_approved``.

    Returns:
        The tool names; empty when the file does not exist.
    """
    if not path.exists():
        return set()
    return set(json.loads(path.read_text()))


def save_approved(names: set[str], path: Path) -> None:
    """Persist the "always allow" tool names, sorted for a stable file.

    Args:
        names: Tool names to store.
        path: JSON file to write; its directory is created if missing.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sorted(names)))


class GatedTools:
    """Per-session tool dispatcher: gate + audit around the shared registry."""

    def __init__(
        self,
        *,
        registry: ToolDispatcher,
        policy: GatePolicy,
        audit: AuditLog,
        context: ToolContext,
        ask: AskApproval,
        on_always: AllowAlways | None = None,
        announce: Announce | None = None,
        pre_tool: PreTool | None = None,
    ) -> None:
        """Wrap a shared registry for one session.

        Args:
            registry: The tool dispatcher the gate guards.
            policy: The never/approved lists.
            audit: Log every call is recorded in.
            context: The session's thread, channel and subagent identity.
            ask: Raises an approval card and returns the owner's answer.
            on_always: Called with the tool name on an "always allow" answer.
            announce: Tells the owner's surface a call is starting; None is silent.
            pre_tool: Asks the packages' pre_tool hooks; None skips the seam.
        """
        self._registry = registry
        self._policy = policy
        self._audit = audit
        self._context = context
        self._ask = ask
        self._on_always = on_always or (lambda _name: None)
        self._announce = announce
        self._pre_tool = pre_tool

    def specs(self) -> list[ToolSpec]:
        """List the underlying registry's tool specs.

        Returns:
            The specs of every registered tool.
        """
        return self._registry.specs()

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        """Gate one tool call, then run it if allowed.

        Args:
            call: The tool call the model made.
            context: Ignored; the session's own context is always used.

        Returns:
            The tool's result, or an error string for an unknown or denied tool.
        """
        if call.name not in {spec.name for spec in self._registry.specs()}:
            # A hallucinated tool name must never interrupt the owner with an
            # approval card (or worse, persist an "always" for a name that
            # doesn't exist) — fail straight back to the model so it can
            # self-correct. Nothing runs, so nothing is announced either.
            self._record(call, "unknown_tool")
            return await self._registry.dispatch(call, self._context)
        decision = self._policy.decide(call.name)
        read_only = call.name in self._read_only()
        hooked = None
        if not (decision is Decision.NEVER or read_only or call.name in CORE_APPROVED):
            hooked = await self._ask_hooks(call)
        if hooked is not None and hooked[1] is not Verdict.ASK:
            package, verdict = hooked
            self._record(call, f"hook:{package}:{verdict.value}")
            denied = verdict is Verdict.DENY
            await self._announce_call(call, denied=denied, by=package)
            if denied:
                return hook_denied(call.name, package)
            return await self._registry.dispatch(call, self._context)
        carded = False  # which NEVER this is; the two denials differ (gate_text)
        if hooked is not None:  # a hook asked: card, even for an approved tool
            carded = True
            decision = await self._ask_card(call, via=hooked[0])
        elif decision is Decision.ASK and read_only:
            decision = Decision.APPROVED
            self._record(call, "read_only")
            await self._announce_call(call, denied=False)
        elif decision is Decision.ASK:
            # The card already shows the call; a second line would double it.
            carded = True
            decision = await self._ask_card(call)
        else:
            self._record(call, f"list:{decision.value}")
            await self._announce_call(call, denied=decision is Decision.NEVER)
        if decision is Decision.NEVER:
            return card_denied(call.name) if carded else never_denied(call.name)
        return await self._registry.dispatch(call, self._context)

    async def _ask_hooks(self, call: ToolCall) -> tuple[str, Verdict] | None:
        """Ask the pre_tool hooks; None when there are none or all abstain."""
        if self._pre_tool is None:
            return None
        return await self._pre_tool(call, self._context)

    async def _announce_call(
        self, call: ToolCall, *, denied: bool, by: str | None = None
    ) -> None:
        """Tell the owner's channel a call is starting (best effort)."""
        if self._announce is None:
            return
        # Sent before the tool runs: the point is visibility into work in flight.
        # A dead channel must never break the call, so failures are swallowed.
        try:
            text = announce_text(call, denied=denied, by=by)
            await self._announce(self._context, text)
        except Exception:
            logger.exception("failed to announce tool call %s", call.name)

    async def _ask_card(self, call: ToolCall, via: str | None = None) -> Decision:
        question = f"approve tool call {call.name}({call.arguments})? yes / always / no"
        answer = await self._ask(self._context, question)
        if answer is Approval.ALWAYS:
            self._on_always(call.name)
        prefix = f"hook:{via}:ask+" if via else ""
        self._record(call, f"{prefix}card:{answer.value}")
        return Decision.NEVER if answer is Approval.DENY else Decision.APPROVED

    def _read_only(self) -> set[str]:
        return {spec.name for spec in self._registry.specs() if spec.read_only}

    def _record(self, call: ToolCall, outcome: str) -> None:
        # A subagent's calls carry its parent's thread plus its own run id.
        extra = {"subagent": self._context.subagent} if self._context.subagent else {}
        self._audit.record(
            "tool_call",
            tool=call.name,
            arguments=call.arguments,
            outcome=outcome,
            thread=self._context.thread_key,
            channel=self._context.channel,
            **extra,
        )
