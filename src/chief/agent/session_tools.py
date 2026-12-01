"""Native tool for the agent to manage its own sessions (threads)."""

from chief.agent.manager import SessionManager
from chief.policy import RESULT_MODES, StreamPolicy, owner_audience
from chief.provider.base import ToolSpec
from chief.provider.model_names import UnknownModelError, validate_model_name
from chief.provider.sampling import DEFAULT
from chief.tools import Tool, ToolContext, ToolRegistry

_SPEC = ToolSpec(
    name="session",
    description=(
        "Manage the threads (sessions) this daemon knows about. "
        "action=list takes nothing and reports every thread; `(owner)` marks "
        "a thread whose surface reaches only the owner, `(owner, primary)` "
        "the one to forward to the owner through. "
        "action=create needs `thread_key` (plus optional `channel`, defaulting "
        "to this thread's channel); it pre-registers the thread row so it shows "
        "up in list and the web cockpit, without starting a live session. "
        "Optional overrides seed the thread: `policy` its live stream policy "
        "(deltas/tools booleans, results one of lazy|inline|off, send_guard), "
        "`model` its model (a configured alias or backend model id), `effort` "
        "its reasoning effort (e.g. low|medium|high; off sends none, default "
        "clears it). On a thread that already exists they update its "
        "overrides (with none, create just reports the thread already exists). "
        "model/effort refuse your own thread: use switch_model there. "
        "action=delete needs `thread_key` and removes the thread entirely. "
        "action=clear needs `thread_key` and wipes its transcript, keeping the "
        "row. delete/clear refuse your own thread and any thread mid-turn."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "create", "delete", "clear"],
            },
            "thread_key": {"type": "string"},
            "channel": {
                "type": "string",
                "description": "channel for create; defaults to this thread's",
            },
            "policy": {
                "type": "object",
                "description": "create-only: seed the thread's stream policy",
                "properties": {
                    "deltas": {"type": "boolean"},
                    "tools": {"type": "boolean"},
                    "results": {"type": "string", "enum": list(RESULT_MODES)},
                    "send_guard": {"type": "boolean"},
                },
            },
            "model": {
                "type": "string",
                "description": "create-only: alias or model id the thread runs on",
            },
            "effort": {
                "type": "string",
                "description": "create-only: reasoning effort, or off / default",
            },
        },
        "required": ["action"],
    },
)


def _busy_error(thread_key: str) -> str:
    """Refusal string when a delete/clear targets a thread mid-turn."""
    return f"error: session '{thread_key}' is mid-turn; try again once idle"


def register_session_tools(
    registry: ToolRegistry,
    manager: SessionManager,
    *,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    model_aliases: frozenset[str] = frozenset(),
) -> None:
    """Register the session tool (list/create/delete/clear) backed by the manager.

    Args:
        registry: Registry to add the tool to.
        manager: Session manager the tool acts on.
        owner_handles: Handles whose threads are tagged ``(owner)`` in ``list``.
        primary: The ``(channel, thread)`` from ``owner.primary_target``, tagged
            ``(owner, primary)``: the one thread a forward to the owner goes to.
        model_aliases: Configured model aliases ``create``'s ``model`` accepts.
    """

    def _tag(channel: str, thread: str) -> str:
        if (channel, thread) == primary:
            return " (owner, primary)"
        return " (owner)" if owner_audience(channel, thread, owner_handles) else ""

    async def _list() -> str:
        rows = await manager.list_sessions()
        if not rows:
            return "no sessions"
        return "\n".join(
            f"[{r['channel']}] {r['thread']}{_tag(r['channel'], r['thread'])}"
            f" — {r['count']} msgs, last {r['last']}"
            for r in rows
        )

    async def _create(
        context: ToolContext,
        thread_key: str,
        channel: str | None,
        policy: dict[str, object] | None,
        model: str | None,
        effort: str | None,
    ) -> str:
        if (model or effort) and thread_key == context.thread_key:
            # Else an "always"-approved `session` would skip switch_model's gate.
            return "error: set your own thread's model with switch_model (or /effort)"
        stream_policy = None
        if policy is not None:
            try:
                stream_policy = StreamPolicy.from_dict(policy).to_dict()
            except ValueError as exc:
                return f"error: invalid stream policy: {exc}"
        name = None
        if model:
            try:
                name = validate_model_name(
                    model, aliases=model_aliases, default_model=manager.default_model
                )
            except UnknownModelError as exc:
                return f"error: {exc}"
        requested = channel or context.channel
        created = await manager.create(
            thread_key, requested, stream_policy=stream_policy
        )
        if name or effort:
            # The row's own channel: a session built on the caller's would gate
            # and announce on the wrong surface.
            home = await manager.channel(thread_key) or requested
            if name:
                await manager.set_model(thread_key, home, name)
            if effort:
                level = None if effort == DEFAULT else effort
                await manager.set_effort(thread_key, home, level)
        if created:
            return f"session '{thread_key}' registered"
        given = {"stream policy": stream_policy, "model": name, "effort": effort}
        if updated := ", ".join(label for label, value in given.items() if value):
            return f"session '{thread_key}' already exists — {updated} updated"
        return f"session '{thread_key}' already exists"

    async def _delete(context: ToolContext, thread_key: str) -> str:
        if thread_key == context.thread_key:
            return (
                "error: the thread you are mid-turn in can't self-delete — it "
                "races the in-flight transcript commit; the owner must remove "
                "it (or clear it with the /clear command)."
            )
        if not await manager.delete(thread_key):
            return _busy_error(thread_key)
        return f"session '{thread_key}' deleted"

    async def _clear(context: ToolContext, thread_key: str) -> str:
        if thread_key == context.thread_key:
            return (
                "error: refusing to clear the thread you are mid-turn in — it "
                "races the in-flight transcript commit. Use the /clear owner "
                "command, which runs before the turn."
            )
        if not await manager.clear(thread_key):
            return _busy_error(thread_key)
        return f"session '{thread_key}' cleared"

    async def session(
        action: str,
        context: ToolContext | None = None,
        thread_key: str | None = None,
        channel: str | None = None,
        policy: dict[str, object] | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> str:
        if context is None:
            return "error: session needs a session context"
        if action == "list":
            return await _list()
        if action not in ("create", "delete", "clear"):
            return f"error: unknown action '{action}'"
        if not thread_key:
            return f"error: {action} needs thread_key"
        if action == "create":
            return await _create(context, thread_key, channel, policy, model, effort)
        if action == "delete":
            return await _delete(context, thread_key)
        return await _clear(context, thread_key)

    registry.register(Tool(_SPEC, session, wants_context=True))
