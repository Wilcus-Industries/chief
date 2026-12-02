"""The gate: list decisions, read-only auto-allow, cards, always-allow, audit."""

import asyncio
import json
from pathlib import Path

from chief.adapters.base import Adapter
from chief.agent.manager import SessionManager
from chief.approvals import Approval, ApprovalBroker
from chief.audit import AuditLog
from chief.dispatch import Dispatcher
from chief.gate import (
    CORE_APPROVED,
    Decision,
    GatedTools,
    GatePolicy,
    load_approved,
    save_approved,
)
from chief.gate_surface import approval_asker, channel_announcer
from chief.gate_text import announce_text
from chief.hooks.pretool import PreTool, Turn, Verdict, run_pre_tool
from chief.hub import ObserverHub
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall, ToolSpec
from chief.tools import Tool, ToolContext, ToolRegistry
from tests.fakes import FakeProvider

CONTEXT = ToolContext(thread_key="cli:t", channel="cli")
NO_TURN = Turn([], 0)


def make_policy() -> GatePolicy:
    return GatePolicy(never=frozenset({"rm_rf"}), approved={"echo"})


def test_policy_decides_never_approved_ask() -> None:
    policy = make_policy()
    assert policy.decide("rm_rf") is Decision.NEVER
    assert policy.decide("echo") is Decision.APPROVED
    assert policy.decide("anything_else") is Decision.ASK


def test_allow_always_promotes_to_approved() -> None:
    policy = make_policy()
    assert policy.decide("gray") is Decision.ASK
    policy.allow_always("gray")
    assert policy.decide("gray") is Decision.APPROVED


def test_star_wildcard_approves_every_tool() -> None:
    policy = GatePolicy(never=frozenset({"rm_rf"}), approved={"*"})
    assert policy.decide("anything") is Decision.APPROVED
    assert policy.decide("write_file") is Decision.APPROVED
    # never still wins over the wildcard.
    assert policy.decide("rm_rf") is Decision.NEVER


def test_core_approved_tools_need_no_list_entry() -> None:
    # The two login tools only ever hand the owner a link or take back what the
    # owner pasted; they are approved by core, not by config.
    assert CORE_APPROVED == {"server_login", "server_login_complete"}
    policy = GatePolicy()
    for name in CORE_APPROVED:
        assert policy.decide(name) is Decision.APPROVED


def test_never_still_beats_core_approved() -> None:
    policy = GatePolicy(never=frozenset({"server_login"}))
    assert policy.decide("server_login") is Decision.NEVER
    assert policy.decide("server_login_complete") is Decision.APPROVED


def make_gated(
    tmp_path: Path,
    answer: Approval,
    *,
    on_always: object = None,
    announced: list[str] | None = None,
    pre_tool: PreTool | None = None,
) -> tuple[GatedTools, list[str]]:
    registry = ToolRegistry()

    async def echo(text: str = "") -> str:
        return f"ran:{text}"

    specs = [
        ToolSpec(name="echo", description=".", parameters={}),
        ToolSpec(name="rm_rf", description=".", parameters={}),
        ToolSpec(name="gray", description=".", parameters={}),
        ToolSpec(name="peek", description=".", parameters={}, read_only=True),
        ToolSpec(name="server_login", description=".", parameters={}),
    ]
    for spec in specs:
        registry.register(Tool(spec=spec, handler=echo))
    questions: list[str] = []

    async def ask(context: ToolContext, question: str) -> Approval:
        questions.append(question)
        return answer

    async def announce(context: ToolContext, text: str) -> None:
        assert announced is not None
        announced.append(text)

    gated = GatedTools(
        registry=registry,
        policy=make_policy(),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=CONTEXT,
        ask=ask,
        on_always=on_always,  # type: ignore[arg-type]
        announce=announce if announced is not None else None,
        pre_tool=pre_tool,
    )
    return gated, questions


async def test_never_tool_is_denied_without_asking(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.ONCE)
    result = await gated.dispatch(ToolCall(id="1", name="rm_rf", arguments={}))
    assert result == (
        "error: tool 'rm_rf' is on the gate's never list. No approval card can "
        "lift that — only the owner can, by changing `gate.never` in "
        "config.yaml. Do not retry it, do not edit that config yourself to "
        "lift it, and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop this line of work and tell the "
        "owner what you needed it for."
    )
    assert questions == []


async def test_approved_tool_runs_without_asking(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(
        ToolCall(id="1", name="echo", arguments={"text": "x"})
    )
    assert result == "ran:x"
    assert questions == []


async def test_core_approved_tool_runs_without_a_card(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(
        ToolCall(id="1", name="server_login", arguments={"text": "rh"})
    )
    assert result == "ran:rh"
    assert questions == []


async def test_read_only_tool_auto_approves(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(ToolCall(id="1", name="peek", arguments={}))
    assert result == "ran:"
    assert questions == []


async def test_gray_tool_asks_and_runs_on_yes(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.ONCE)
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == "ran:"
    assert len(questions) == 1
    assert "gray" in questions[0]
    assert "always" in questions[0]


async def test_gray_tool_denied_on_no(tmp_path: Path) -> None:
    gated, _ = make_gated(tmp_path, Approval.DENY)
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == (
        "error: the owner did not approve tool 'gray' — they declined, or the "
        "card went unanswered. Treat this as a no. Do not retry it on your "
        "own and do not reach the same effect another way (a shell "
        "equivalent, a different tool). Stop and tell the owner what you were "
        "about to do and why; if they then tell you to go ahead, you may."
    )


async def test_a_card_decline_stays_revisitable_but_a_never_list_hit_does_not(
    tmp_path: Path,
) -> None:
    """The two denials must leave different doors open. A declined card is a
    decision the owner can reverse, so an absolute "never retry" would strand
    the model after the owner says go ahead. A never-list entry can only be
    changed by editing config — which `self-edit/SKILL.md` teaches as routine
    — so that route has to be named and forbidden, or the denial is advisory.
    """
    gated, _ = make_gated(tmp_path, Approval.DENY)
    carded = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    listed = await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))

    assert "if they then tell you to go ahead" in carded
    assert "config" not in carded  # nothing for the model to go edit
    assert "do not edit that config yourself" in listed
    assert "go ahead" not in listed


async def test_card_denial_names_the_owner_not_the_never_list(
    tmp_path: Path,
) -> None:
    """The two denials must read differently: a card decline is a decision the
    owner can revisit, a never-list hit is not, and an agent told the wrong one
    either nags about a permanent denial or gives up on a retryable ask."""
    gated, _ = make_gated(tmp_path, Approval.DENY)
    carded = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    listed = await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    assert "owner" in carded and "never list" not in carded
    assert "never list" in listed and "owner did not approve" not in listed
    # Both must carry the stop instruction; that is the whole point.
    for message in (carded, listed):
        assert "Do not retry" in message or "do not retry" in message


async def test_always_answer_runs_and_persists_tool(tmp_path: Path) -> None:
    promoted: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.ALWAYS, on_always=promoted.append)
    result = await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert result == "ran:"
    assert promoted == ["gray"]


async def test_unknown_tool_errors_without_card(tmp_path: Path) -> None:
    """A phantom tool name never raises a card and never persists (audit C2)."""
    promoted: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.ALWAYS, on_always=promoted.append)
    result = await gated.dispatch(
        ToolCall(id="1", name="phantom", arguments={"query": "x"})
    )
    assert result.startswith("error: unknown tool 'phantom'")
    # Self-correcting: names the real tools and the recovery path.
    assert "echo" in result
    assert "load_skill" in result
    assert questions == []
    assert promoted == []
    entries = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    assert entries[-1]["tool"] == "phantom"
    assert entries[-1]["outcome"] == "unknown_tool"


async def test_audit_records_each_outcome(tmp_path: Path) -> None:
    gated, _ = make_gated(tmp_path, Approval.ONCE)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    await gated.dispatch(ToolCall(id="3", name="gray", arguments={}))
    await gated.dispatch(ToolCall(id="4", name="peek", arguments={}))
    entries = [
        json.loads(line) for line in (tmp_path / "audit.jsonl").read_text().splitlines()
    ]
    outcomes = {e["tool"]: e["outcome"] for e in entries}
    assert outcomes == {
        "echo": "list:approved",
        "rm_rf": "list:never",
        "gray": "card:once",
        "peek": "read_only",
    }


async def test_approved_call_is_announced(tmp_path: Path) -> None:
    """An always/approved tool is no longer silent — it announces itself."""
    announced: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x"}))
    assert questions == []
    assert announced == ['⚙ echo {"text": "x"}']


async def test_read_only_and_denied_calls_are_announced(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="peek", arguments={}))
    await gated.dispatch(ToolCall(id="2", name="rm_rf", arguments={}))
    assert announced == ["⚙ peek {}", "⚙ rm_rf {} — denied by the gate"]


async def test_card_call_is_not_double_announced(tmp_path: Path) -> None:
    """The card already shows the call; a notice would duplicate it."""
    announced: list[str] = []
    gated, questions = make_gated(tmp_path, Approval.ONCE, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="gray", arguments={}))
    assert len(questions) == 1
    assert announced == []


async def test_unknown_tool_is_not_announced(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.ONCE, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="phantom", arguments={}))
    assert announced == []


async def test_long_arguments_are_truncated(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, _ = make_gated(tmp_path, Approval.DENY, announced=announced)
    await gated.dispatch(ToolCall(id="1", name="echo", arguments={"text": "x" * 500}))
    assert len(announced[0]) < 200
    assert announced[0].endswith("…")


async def test_announce_failure_does_not_break_the_call(tmp_path: Path) -> None:
    """A dead channel must not turn a working tool call into an error."""
    registry = ToolRegistry()

    async def echo(text: str = "") -> str:
        return f"ran:{text}"

    registry.register(
        Tool(spec=ToolSpec(name="echo", description=".", parameters={}), handler=echo)
    )

    async def ask(context: ToolContext, question: str) -> Approval:
        return Approval.DENY

    async def announce(context: ToolContext, text: str) -> None:
        raise RuntimeError("channel is gone")

    gated = GatedTools(
        registry=registry,
        policy=make_policy(),
        audit=AuditLog(tmp_path / "audit.jsonl"),
        context=CONTEXT,
        ask=ask,
        announce=announce,
    )
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"


class _RecordingAdapter(Adapter):
    name = "cli"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def start(self) -> None:
        pass

    async def stop(self) -> None:
        pass

    async def send(self, thread_key: str, text: str) -> None:
        self.sent.append((thread_key, text))


def _dispatcher(
    hub: ObserverHub, approvals: ApprovalBroker, store: MessageStore
) -> Dispatcher:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=4,
    )
    return Dispatcher(manager, hub=hub, approvals=approvals)


async def test_approval_asker_cards_a_tapped_thread(store: MessageStore) -> None:
    """The card mirrors to the dashboard: a client tapped into the calling
    thread gets an ``approval`` frame carrying the question — the real hub,
    the real broker, the same path a gray-zone tool call takes (#267)."""
    hub = ObserverHub()
    approvals = ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    dispatcher.register(_RecordingAdapter())
    queue = hub.listen("cli:t")
    ask = approval_asker(dispatcher, approvals)

    task = asyncio.ensure_future(ask(CONTEXT, "approve tool call gray({})? yes"))
    await asyncio.sleep(0.01)
    assert queue.get_nowait() == {
        "type": "approval",
        "thread": "cli:t",
        "question": "approve tool call gray({})? yes",
    }
    assert approvals.resolve("cli:t", "yes") is True
    assert await task is Approval.ONCE
    assert queue.get_nowait() == {
        "type": "approval_resolved",
        "thread": "cli:t",
        "verdict": "once",
    }


async def test_approval_asker_answer_from_the_broker_unblocks_the_card(
    store: MessageStore,
) -> None:
    """Answering via ``ApprovalBroker.resolve`` — the same call the dashboard's
    ``/approve`` route makes — resolves the pending ``ask`` exactly as an
    origin-channel typed reply would."""
    hub = ObserverHub()
    approvals = ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    dispatcher.register(_RecordingAdapter())
    ask = approval_asker(dispatcher, approvals)

    task = asyncio.ensure_future(ask(CONTEXT, "approve tool call gray({})? yes"))
    await asyncio.sleep(0.01)
    assert approvals.resolve("cli:t", "always") is True
    assert await task is Approval.ALWAYS
    # A second answer to the same, now-resolved card is a no-op — never a
    # second resolution (#267 AC3).
    assert approvals.resolve("cli:t", "yes") is False


async def test_approval_asker_cli_thread_also_sends_plain_text(
    store: MessageStore,
) -> None:
    """A non-web origin has no card UI of its own — the question must still
    reach the owner as a plain message on that channel."""
    hub = ObserverHub()
    approvals = ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    adapter = _RecordingAdapter()
    dispatcher.register(adapter)
    ask = approval_asker(dispatcher, approvals)

    task = asyncio.ensure_future(ask(CONTEXT, "approve tool call gray({})? yes"))
    await asyncio.sleep(0.01)
    assert adapter.sent == [("cli:t", "approve tool call gray({})? yes")]
    assert approvals.resolve("cli:t", "yes") is True
    assert await task is Approval.ONCE


async def test_approval_asker_web_thread_skips_the_duplicate_final(
    store: MessageStore,
) -> None:
    """A web-origin card already renders via the tapped ``approval`` frame;
    also sending the question through ``WebAdapter.send`` would emit a
    redundant SSE ``final`` frame that makes the dashboard's ``reloadHistory``
    wipe the just-rendered card out from under the owner (#267)."""
    hub = ObserverHub()
    approvals = ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    web_adapter = _RecordingAdapter()
    web_adapter.name = "web"
    dispatcher.register(web_adapter)
    web_context = ToolContext(thread_key="web:t", channel="web")
    queue = hub.listen("web:t")
    ask = approval_asker(dispatcher, approvals)

    task = asyncio.ensure_future(ask(web_context, "approve tool call gray({})? yes"))
    await asyncio.sleep(0.01)
    assert queue.get_nowait() == {
        "type": "approval",
        "thread": "web:t",
        "question": "approve tool call gray({})? yes",
    }
    assert web_adapter.sent == []
    assert approvals.resolve("web:t", "yes") is True
    assert await task is Approval.ONCE


async def test_approval_asker_untapped_thread_gets_no_frames(
    store: MessageStore,
) -> None:
    hub = ObserverHub()
    approvals = ApprovalBroker()
    dispatcher = _dispatcher(hub, approvals, store)
    dispatcher.register(_RecordingAdapter())
    queue = hub.listen()  # watches no thread
    ask = approval_asker(dispatcher, approvals)

    task = asyncio.ensure_future(ask(CONTEXT, "ok?"))
    await asyncio.sleep(0.01)
    assert approvals.resolve("cli:t", "yes") is True
    assert await task is Approval.ONCE
    assert queue.empty()


def test_approved_store_round_trips(tmp_path: Path) -> None:
    path = tmp_path / "data" / "gate_approved.json"
    assert load_approved(path) == set()
    save_approved({"send", "self_edit"}, path)
    assert load_approved(path) == {"send", "self_edit"}
    # Stable, sorted on disk.
    assert json.loads(path.read_text()) == ["self_edit", "send"]


async def test_only_refusals_are_announced_on_an_imessage_thread() -> None:
    """A "⚙ tool args" text per call is noise on a phone; other owner surfaces
    still get it."""
    sent: list[tuple[str, str]] = []

    class _Adapter:
        async def send(self, thread_key: str, text: str) -> None:
            sent.append((thread_key, text))

    class _Dispatcher:
        def adapter(self, channel: str) -> _Adapter:
            return _Adapter()

    announce = channel_announcer(_Dispatcher(), lambda channel, thread: True)  # type: ignore[arg-type]
    await announce(ToolContext(thread_key="+15550001111", channel="imessage"), "⚙ x")
    await announce(ToolContext(thread_key="web:main", channel="web"), "⚙ y")
    # A refusal is the exception: the owner wants to know chief tried.
    denied = announce_text(ToolCall(id="1", name="rm_rf", arguments={}), denied=True)
    await announce(ToolContext(thread_key="+15550001111", channel="imessage"), denied)
    assert sent == [("web:main", "⚙ y"), ("+15550001111", denied)]
    # Never to a non-owner thread, refusal or not.
    stranger = channel_announcer(_Dispatcher(), lambda channel, thread: False)  # type: ignore[arg-type]
    await stranger(ToolContext(thread_key="+15559990000", channel="imessage"), denied)
    assert len(sent) == 2


def fixed_decider(verdict: Verdict | None, seen: list[str] | None = None) -> PreTool:
    async def decide(
        call: ToolCall, context: ToolContext
    ) -> tuple[str, Verdict] | None:
        if seen is not None:
            seen.append(call.name)
        return None if verdict is None else ("auto", verdict)

    return decide


async def test_pre_tool_allow_runs_a_gray_call_without_a_card(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.DENY,
        announced=announced,
        pre_tool=fixed_decider(Verdict.ALLOW),
    )
    result = await gated.dispatch(
        ToolCall(id="1", name="gray", arguments={"text": "x"})
    )
    assert result == "ran:x"
    assert questions == []
    assert announced == ['⚙ gray {"text": "x"}']
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:allow"


async def test_pre_tool_deny_refuses_without_a_card(tmp_path: Path) -> None:
    announced: list[str] = []
    gated, questions = make_gated(
        tmp_path,
        Approval.ONCE,
        announced=announced,
        pre_tool=fixed_decider(Verdict.DENY),
    )
    result = await gated.dispatch(ToolCall(id="1", name="echo", arguments={}))
    assert result.startswith("error: the auto package refused tool 'echo'")
    assert questions == []
    # Not the gate's refusal suffix, so iMessage (which keeps only those) stays quiet.
    assert announced == ["⚙ echo {} — denied by auto"]
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:deny"


async def test_pre_tool_ask_cards_even_an_always_approved_tool(tmp_path: Path) -> None:
    gated, questions = make_gated(
        tmp_path, Approval.ONCE, pre_tool=fixed_decider(Verdict.ASK)
    )
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"
    assert len(questions) == 1
    line = json.loads((tmp_path / "audit.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "hook:auto:ask+card:once"


async def test_pre_tool_abstaining_leaves_the_lists_in_charge(tmp_path: Path) -> None:
    gated, questions = make_gated(tmp_path, Approval.ONCE, pre_tool=fixed_decider(None))
    assert await gated.dispatch(ToolCall(id="1", name="echo", arguments={})) == "ran:"
    assert questions == []
    await gated.dispatch(ToolCall(id="2", name="gray", arguments={}))
    assert len(questions) == 1


async def test_pre_tool_is_never_asked_about_settled_calls(tmp_path: Path) -> None:
    seen: list[str] = []
    gated, _ = make_gated(
        tmp_path, Approval.ONCE, pre_tool=fixed_decider(Verdict.ALLOW, seen)
    )
    for name in ("rm_rf", "peek", "server_login", "nope"):
        await gated.dispatch(ToolCall(id="1", name=name, arguments={}))
    # never, read_only, CORE_APPROVED and unknown names are decided by core alone.
    assert seen == []


async def test_run_pre_tool_takes_the_strictest_and_a_crash_asks() -> None:
    import logging

    async def allow(*_: object) -> Verdict:
        return Verdict.ALLOW

    async def deny(*_: object) -> Verdict:
        return Verdict.DENY

    async def boom(*_: object) -> Verdict:
        raise RuntimeError("bug")

    async def junk(*_: object) -> object:
        return "allow"

    call = ToolCall(id="1", name="x", arguments={})
    log = logging.getLogger("test")
    run = run_pre_tool
    assert await run([("a", allow)], call, CONTEXT, NO_TURN, 1, log) == (
        "a",
        Verdict.ALLOW,
    )
    assert await run([("a", allow), ("b", boom)], call, CONTEXT, NO_TURN, 1, log) == (
        "b",
        Verdict.ASK,
    )
    assert await run(
        [("a", allow), ("b", deny), ("c", boom)], call, CONTEXT, NO_TURN, 1, log
    ) == ("b", Verdict.DENY)
    # Junk is not "no opinion": it fails toward the card.
    junk_entry = [("a", junk)]
    assert await run(junk_entry, call, CONTEXT, NO_TURN, 1, log) == (  # type: ignore[arg-type]
        "a",
        Verdict.ASK,
    )
