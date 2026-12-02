"""MCP client: a real stdio server registers and dispatches end-to-end.

Servers are pure config now (no add_mcp_server tool) — the manager connects
whatever ``config.mcp_servers`` declares at boot.
"""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from chief.mcpclient.manager import (
    McpManager,
    OptInTools,
    ServerConfig,
    server_config_from_entry,
)
from chief.provider.base import ToolCall
from chief.subagents import SubagentScope
from chief.tools import ToolContext, ToolRegistry

SERVER_SCRIPT = """
import os

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("testsrv")


@mcp.tool()
def add(a: int, b: int) -> int:
    \"\"\"Add two numbers.\"\"\"
    return a + b


@mcp.tool()
def env_var(name: str) -> str:
    \"\"\"Return the named environment variable as seen by this process.\"\"\"
    return os.environ.get(name, "")


@mcp.tool()
def cwd() -> str:
    \"\"\"Return this process's current working directory.\"\"\"
    return os.getcwd()


mcp.run()
"""


def write_server(tmp_path: Path) -> tuple[str, ...]:
    script = tmp_path / "server.py"
    script.write_text(SERVER_SCRIPT)
    return (sys.executable, str(script))


# Sleeps before it even builds its MCP app, so the client's handshake blocks
# for the full delay — a real slow first launch, not a patched clock.
SLOW_SERVER_SCRIPT = """
import time

from mcp.server.fastmcp import FastMCP

time.sleep(1.0)

mcp = FastMCP("slowsrv")


@mcp.tool()
def ping() -> str:
    return "pong"


mcp.run()
"""


def write_slow_server(tmp_path: Path) -> tuple[str, ...]:
    script = tmp_path / "slow_server.py"
    script.write_text(SLOW_SERVER_SCRIPT)
    return (sys.executable, str(script))


async def test_stdio_server_tools_register_and_dispatch(tmp_path: Path) -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        count = await manager.connect(
            ServerConfig(name="testsrv", command=write_server(tmp_path))
        )
        assert count == 3
        assert any(s.name == "mcp_testsrv_add" for s in registry.specs())
        result = await registry.dispatch(
            ToolCall(id="1", name="mcp_testsrv_add", arguments={"a": 1, "b": 2})
        )
        assert result == "3"
    finally:
        await manager.stop()


async def test_declared_env_var_is_visible_in_child_process(tmp_path: Path) -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        await manager.connect(
            ServerConfig(
                name="testsrv",
                command=write_server(tmp_path),
                env={"MCP_TEST_SECRET": "s3cr3t"},
            )
        )
        result = await registry.dispatch(
            ToolCall(
                id="1",
                name="mcp_testsrv_env_var",
                arguments={"name": "MCP_TEST_SECRET"},
            )
        )
        assert result == "s3cr3t"
    finally:
        await manager.stop()


async def test_unrelated_daemon_env_is_not_inherited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MCP_TEST_UNRELATED", "should-not-leak")
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        await manager.connect(
            ServerConfig(
                name="testsrv",
                command=write_server(tmp_path),
                env={"MCP_TEST_SECRET": "s3cr3t"},
            )
        )
        result = await registry.dispatch(
            ToolCall(
                id="1",
                name="mcp_testsrv_env_var",
                arguments={"name": "MCP_TEST_UNRELATED"},
            )
        )
        assert result == ""
    finally:
        await manager.stop()


async def test_declared_cwd_is_honoured(tmp_path: Path) -> None:
    workdir = tmp_path / "work"
    workdir.mkdir()
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        await manager.connect(
            ServerConfig(
                name="testsrv",
                command=write_server(tmp_path),
                cwd=str(workdir),
            )
        )
        result = await registry.dispatch(
            ToolCall(id="1", name="mcp_testsrv_cwd", arguments={})
        )
        assert result == str(workdir)
    finally:
        await manager.stop()


async def test_no_env_or_cwd_behaves_as_before(tmp_path: Path) -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        count = await manager.connect(
            ServerConfig(name="testsrv", command=write_server(tmp_path))
        )
        assert count == 3
    finally:
        await manager.stop()


def test_server_declaring_no_timeout_gets_30_seconds() -> None:
    assert ServerConfig(name="testsrv", command=("noop",)).timeout == 30.0


async def test_slow_real_server_exceeding_timeout_fails_loudly_and_cancels_task(
    tmp_path: Path,
) -> None:
    """A real, genuinely slow subprocess (not a patched clock) blows a short
    configured timeout: the connect fails loudly naming the server, its
    supervising task is gone (asserted against the live event loop, not
    inferred from the manager's own bookkeeping), and the manager still
    works for other servers afterward."""
    registry = ToolRegistry()
    manager = McpManager(registry)
    other_tasks_before = {
        t for t in asyncio.all_tasks() if t is not asyncio.current_task()
    }
    try:
        with pytest.raises(TimeoutError, match="slowsrv"):
            await manager.connect(
                ServerConfig(
                    name="slowsrv",
                    command=write_slow_server(tmp_path),
                    timeout=0.3,
                )
            )
        leaked = {
            t for t in asyncio.all_tasks() if t is not asyncio.current_task()
        } - other_tasks_before
        assert leaked == set()

        # The rest of the daemon boots fine: a second, healthy server still
        # connects and registers its tools on the very same manager.
        count = await manager.connect(
            ServerConfig(name="testsrv", command=write_server(tmp_path))
        )
        assert count == 3
        assert any(s.name == "mcp_testsrv_add" for s in registry.specs())
    finally:
        await manager.stop()


async def test_timeout_longer_than_default_connects_once_ready(
    tmp_path: Path,
) -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        count = await manager.connect(
            ServerConfig(
                name="slowsrv",
                command=write_slow_server(tmp_path),
                timeout=35.0,
            )
        )
        assert count == 1
        assert any(s.name == "mcp_slowsrv_ping" for s in registry.specs())
    finally:
        await manager.stop()


# Echoes back the request's ``_meta`` so a test can see exactly what a server
# is told about the calling chief session.
META_SERVER_SCRIPT = """
import json

from mcp.server.fastmcp import Context, FastMCP

mcp = FastMCP("metasrv")


@mcp.tool()
def whoami(ctx: Context) -> str:
    \"\"\"Return the chief keys of this call's _meta.\"\"\"
    meta = ctx.request_context.meta
    extra = (meta.model_extra if meta is not None else None) or {}
    return json.dumps({k: v for k, v in extra.items() if k.startswith("chief/")})


@mcp.tool()
def takes_context(context: str) -> str:
    \"\"\"A tool whose argument collides with chief's injected context.\"\"\"
    return context


mcp.run()
"""


def write_meta_server(tmp_path: Path) -> tuple[str, ...]:
    script = tmp_path / "meta_server.py"
    script.write_text(META_SERVER_SCRIPT)
    return (sys.executable, str(script))


async def _whoami(tmp_path: Path, session_context: bool) -> dict[str, str]:
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        await manager.connect(
            ServerConfig(
                name="metasrv",
                command=write_meta_server(tmp_path),
                session_context=session_context,
            )
        )
        result = await registry.dispatch(
            ToolCall(id="1", name="mcp_metasrv_whoami", arguments={}),
            ToolContext(thread_key="+15551234567", channel="imessage"),
        )
        return dict(json.loads(result))
    finally:
        await manager.stop()


async def test_opted_in_server_learns_the_calling_session(tmp_path: Path) -> None:
    # A server that keeps per-session state (e.g. one browser tab per chief
    # session) needs to know which session is calling.
    assert await _whoami(tmp_path, session_context=True) == {
        "chief/thread": "+15551234567",
        "chief/channel": "imessage",
    }


async def test_a_subagents_call_reaches_an_opted_in_server_as_its_parent_session(
    tmp_path: Path,
) -> None:
    # A detached subagent's gate context is its parent's thread plus its own run
    # id; an opted-in server must see the parent, through the real call path.
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        await manager.connect(
            ServerConfig(
                name="metasrv",
                command=write_meta_server(tmp_path),
                session_context=True,
            )
        )
        result = await SubagentScope(registry).dispatch(
            ToolCall(id="1", name="mcp_metasrv_whoami", arguments={}),
            ToolContext(thread_key="+15551234567", channel="imessage", subagent="sa-1"),
        )
    finally:
        await manager.stop()
    assert json.loads(result) == {
        "chief/thread": "+15551234567",
        "chief/channel": "imessage",
    }


async def test_opted_in_tool_with_a_context_argument_is_flagged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # chief's injected context replaces a model-supplied argument named
    # ``context`` for an opted-in server, so registration must say so loudly.
    registry = ToolRegistry()
    manager = McpManager(registry)
    try:
        with caplog.at_level("WARNING"):
            await manager.connect(
                ServerConfig(
                    name="metasrv",
                    command=write_meta_server(tmp_path),
                    session_context=True,
                )
            )
    finally:
        await manager.stop()
    assert any(
        "takes_context" in r.getMessage() and "context" in r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING"
    )


async def test_server_not_opted_in_is_told_nothing(tmp_path: Path) -> None:
    # Thread keys are often phone numbers: never sent to a server that did not
    # ask for them in config.yaml.
    assert await _whoami(tmp_path, session_context=False) == {}


def test_session_context_is_parsed_from_config_and_off_by_default() -> None:
    on = server_config_from_entry("a", {"command": ["x"], "session_context": True})
    off = server_config_from_entry("b", {"command": ["x"]})
    junk = server_config_from_entry("c", {"command": ["x"], "session_context": "yes"})
    assert on is not None and on.session_context is True
    assert off is not None and off.session_context is False
    # Only a real boolean opts in; anything else stays off (fail closed).
    assert junk is not None and junk.session_context is False


def _listing(*names: str) -> SimpleNamespace:
    return SimpleNamespace(
        tools=[
            SimpleNamespace(
                name=name, description=f"{name} tool", inputSchema={"type": "object"}
            )
            for name in names
        ]
    )


def test_filtered_tools_are_never_registered() -> None:
    # A filtered tool's spec must not reach the model at all: the point is the
    # per-call prompt size, not only refusing the call.
    registry = ToolRegistry()
    manager = McpManager(registry)
    config = ServerConfig(
        name="rh",
        url="https://x/mcp",
        include_tools=("get_*",),
        exclude_tools=("get_bank*",),
    )
    count = manager._register_tools(
        config, _listing("get_portfolio", "get_bank_accounts", "place_equity_order")
    )
    assert count == 1
    assert [spec.name for spec in registry.specs()] == ["mcp_rh_get_portfolio"]


def test_a_filter_glob_matching_no_tool_warns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A typo'd name would otherwise silently drop a tool the owner meant to keep.
    manager = McpManager(ToolRegistry())
    config = ServerConfig(
        name="rh",
        url="https://x/mcp",
        include_tools=("get_portfolio", "get_portfolo"),
        exclude_tools=("plce_*",),
    )
    with caplog.at_level("WARNING"):
        manager._register_tools(config, _listing("get_portfolio", "place_equity_order"))
    warned = " ".join(
        r.getMessage() for r in caplog.records if r.levelname == "WARNING"
    )
    assert "get_portfolo, plce_*" in warned
    # A glob that matched must not be reported, or a correct config warns
    # on every boot.
    assert config.unmatched_globs(["get_portfolio", "place_equity_order"]) == [
        "get_portfolo",
        "plce_*",
    ]


def test_an_unfiltered_server_registers_every_tool() -> None:
    registry = ToolRegistry()
    manager = McpManager(registry)
    count = manager._register_tools(
        ServerConfig(name="s", command=("x",)), _listing("a", "b")
    )
    assert count == 2
    assert len(registry.specs()) == 2


def test_an_opt_in_servers_tools_are_recorded_as_opt_in() -> None:
    opt_in: set[str] = set()
    manager = McpManager(ToolRegistry(), opt_in_tools=opt_in)
    manager._register_tools(
        ServerConfig(name="big", command=("x",), opt_in=True), _listing("a")
    )
    manager._register_tools(ServerConfig(name="small", command=("x",)), _listing("b"))
    assert opt_in == {"mcp_big_a"}


async def test_opt_in_tools_hide_and_refuse_unlisted_opt_in_tools() -> None:
    registry = ToolRegistry()
    opt_in: set[str] = set()
    manager = McpManager(registry, opt_in_tools=opt_in)
    manager._register_tools(
        ServerConfig(name="big", command=("x",), opt_in=True), _listing("a", "b")
    )
    manager._register_tools(ServerConfig(name="small", command=("x",)), _listing("c"))
    globs: tuple[str, ...] = ("mcp_big_a",)
    tools = OptInTools(registry, opt_in, lambda: globs)
    assert sorted(s.name for s in tools.specs()) == ["mcp_big_a", "mcp_small_c"]
    refused = await tools.dispatch(ToolCall(id="1", name="mcp_big_b", arguments={}))
    assert "not enabled for this session" in refused
    globs = ()  # read live: clearing takes effect at once
    assert [s.name for s in tools.specs()] == ["mcp_small_c"]
