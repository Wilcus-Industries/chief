"""auto-tool-approval: a classifier answers tool calls instead of the owner.

While auto mode is on for a thread, the ``pre_tool`` hook sends each gray-zone
call (and each "always"-approved one) to the ``tool-approval`` classifier with
the recent conversation, and returns ALLOW or DENY. A classifier failure asks
the owner (a card), as does every call while the mode is off — the hook then
abstains and the gate behaves exactly as without this package.

Mode is a global default plus per-thread pins, persisted in the package's data
dir and set only by owner slash commands (commands never reach strangers). A
subagent's calls follow its parent thread's mode, judged on its own transcript
with its parent's brief always pinned on top (the brief stands in for the
owner's ask: handing it over was itself a judged ``spawn_agent`` call).

The classifier sees user and assistant messages, never tool results: those are
the text an attacker writes. A call too long to show whole gets a card. Every
block's ``from`` label comes from the message's stored sender (``SENDER_KEY``),
and every body is HTML-escaped, so no text can forge an owner block.
"""

import html
import json
from pathlib import Path
from typing import Any

from chief.classifiers import ClassifierError
from chief.hooks import HookContext, PackageHookRegistrar, Verdict
from chief.hooks.pretool import Turn
from chief.provider.base import SENDER_KEY, ToolCall
from chief.tools import ToolContext

CLASSIFIER = "tool-approval"
# Messages before the current turn the judge also reads, for owner intent.
CONTEXT_MESSAGES = 10
# Per-message cap (head and tail kept), so a pasted file cannot flood the judge.
MESSAGE_CHARS = 1_000
# A call longer than this is never judged: the owner gets a card. Clipping it
# would let the judge ALLOW arguments it never saw (the model picks key order).
CALL_CHARS = 4_000
KNOWN_SENDERS = ("owner", "system", "agent")


class Modes:
    """The global auto-mode default and per-thread pins, persisted as JSON."""

    def __init__(self, path: Path) -> None:
        """Load the modes file, or start with auto mode off everywhere.

        Args:
            path: The JSON file the modes persist to.
        """
        self._path = path
        data = json.loads(path.read_text()) if path.exists() else {}
        self.global_on: bool = bool(data.get("global", False))
        self.sessions: dict[str, bool] = {
            str(k): bool(v) for k, v in data.get("sessions", {}).items()
        }

    def on(self, thread_key: str) -> bool:
        """Report whether auto mode applies to a thread (its pin beats global)."""
        return self.sessions.get(thread_key, self.global_on)

    def save(self) -> None:
        """Write the modes back to disk."""
        self._path.parent.mkdir(parents=True, exist_ok=True)
        data = {"global": self.global_on, "sessions": self.sessions}
        self._path.write_text(json.dumps(data, indent=2, sort_keys=True))


def _label(on: bool) -> str:
    return "auto" if on else "manual"


def _clip(text: str) -> str:
    # Head and tail: a long owner message usually ends with the actual ask.
    if len(text) <= MESSAGE_CHARS:
        return text
    half = MESSAGE_CHARS // 2
    return f"{text[:half]}\n[… {len(text) - MESSAGE_CHARS} chars cut …]\n{text[-half:]}"


def _block(sender: str, text: str) -> str:
    body = html.escape(_clip(text))
    return f'<message from="{sender}">\n{body}\n</message>'


def _render_call(call: ToolCall) -> str:
    arguments = json.dumps(call.arguments, default=str)
    return f"{call.name}({arguments})"


def _render(message: dict[str, Any]) -> str | None:
    """Render one transcript message as a judge block; None to leave it out."""
    if message.get("role") == "user":
        sender = message.get(SENDER_KEY)
        label = sender if sender in KNOWN_SENDERS else "unknown"
        return _block(label, str(message.get("content") or ""))
    if message.get("role") == "assistant":
        calls = [
            f"[called {c['function']['name']}({c['function']['arguments']})]"
            for c in message.get("tool_calls") or []
        ]
        text = "\n".join([str(message.get("content") or ""), *calls]).strip()
        return _block("assistant", text) if text else None
    return None  # system prompt and tool results: never shown to the judge


def _is_brief(message: dict[str, Any]) -> bool:
    return message.get("role") == "user" and message.get(SENDER_KEY) == "agent"


def judge_input(call: ToolCall, session: str, turn: Turn) -> str:
    """Build the classifier input: the session, the recent conversation, the call.

    The window is the whole current turn (from ``turn.start``, so a message
    injected mid-turn never cuts it short) plus up to ``CONTEXT_MESSAGES``
    user/assistant messages before it. A subagent's brief (its first
    ``agent`` message) leads in a ``<brief>`` block, whatever the window.

    Args:
        call: The call to judge; at most ``CALL_CHARS`` rendered (the caller
            checks, see :func:`judgeable`).
        session: The thread key, so the prompt can carry per-session rules.
        turn: The turn so far.

    Returns:
        The escaped, sender-labelled text the classifier reads.
    """
    brief = next((m for m in turn.messages if _is_brief(m)), None)
    head = [f"<brief>\n{_render(brief)}\n</brief>"] if brief else []
    rest = [(i, m) for i, m in enumerate(turn.messages) if m is not brief]
    earlier = [b for i, m in rest if i < turn.start and (b := _render(m))]
    current = [b for i, m in rest if i >= turn.start and (b := _render(m))]
    blocks = [
        f"<session>{html.escape(session)}</session>",
        *head,
        *earlier[-CONTEXT_MESSAGES:],
        "<current-turn>",
        *current,
        "</current-turn>",
    ]
    rendered = html.escape(_render_call(call))
    return "\n\n".join([*blocks, f"<call>\n{rendered}\n</call>"])


def judgeable(call: ToolCall) -> bool:
    """Report whether a call is short enough for the judge to see whole."""
    return len(_render_call(call)) <= CALL_CHARS


def register(context: HookContext, hooks: PackageHookRegistrar) -> None:
    """Wire the pre_tool judge and the two mode commands.

    Args:
        context: The package's hook context.
        hooks: Registrar the hook and commands are registered on.
    """
    modes = Modes(context.data_dir / "modes.json")
    model = context.models.get("approval")

    @hooks.pre_tool
    async def judge(
        call: ToolCall, tool_context: ToolContext, turn: Turn
    ) -> Verdict | None:
        if not modes.on(tool_context.thread_key):
            return None
        if not judgeable(call):
            return Verdict.ASK
        try:
            label = await context.classifier.classify(
                CLASSIFIER,
                judge_input(call, tool_context.thread_key, turn),
                model=model,
            )
        except ClassifierError:
            context.logger.warning("tool-approval judge failed; asking the owner")
            return Verdict.ASK
        return Verdict.ALLOW if label == "ALLOW" else Verdict.DENY

    @hooks.command("auto-mode")
    async def auto_mode(args: str, message: Any) -> str:
        return global_command(modes, args)

    @hooks.command("auto-mode-this-session")
    async def auto_mode_session(args: str, message: Any) -> str:
        return session_command(modes, message.thread_key, args)


def _pins(modes: Modes, on: bool) -> list[str]:
    return sorted(k for k, v in modes.sessions.items() if v is on)


def global_command(modes: Modes, args: str) -> str:
    """Handle ``/auto-mode [on|off] [override]``.

    Args:
        modes: The live modes.
        args: The argument text.

    Returns:
        The reply for the owner.
    """
    words = args.lower().split()
    if not words:
        lines = [f"auto mode is {_label(modes.global_on)} globally"]
    elif words[0] in ("on", "off") and words[1:] in ([], ["override"]):
        modes.global_on = words[0] == "on"
        lines = [f"auto mode is now {_label(modes.global_on)} globally"]
        if words[1:]:
            wiped = sorted(modes.sessions)
            modes.sessions.clear()
            modes.save()
            if wiped:
                lines.append("cleared session overrides: " + ", ".join(wiped))
            return "\n".join(lines)
        modes.save()
    else:
        return "usage: /auto-mode [on|off] [override]"
    for on in (False, True):
        if pinned := _pins(modes, on):
            lines.append(f"still on {_label(on)}: " + ", ".join(pinned))
    return "\n".join(lines)


def session_command(modes: Modes, thread_key: str, args: str) -> str:
    """Handle ``/auto-mode-this-session [on|off|clear]``.

    Args:
        modes: The live modes.
        thread_key: The thread the command was sent in.
        args: The argument text.

    Returns:
        The reply for the owner.
    """
    word = args.strip().lower()
    if word in ("on", "off"):
        modes.sessions[thread_key] = word == "on"
        modes.save()
    elif word == "clear":
        modes.sessions.pop(thread_key, None)
        modes.save()
    elif word:
        return "usage: /auto-mode-this-session [on|off|clear]"
    pinned = thread_key in modes.sessions
    source = "pinned for this session" if pinned else "following global"
    return f"auto mode is {_label(modes.on(thread_key))} here ({source})"
