"""Boot phases for ``build_app``: the infrastructure around the agent core.

Persistence, the gate/approval layer, and the channel adapters — each a small
helper so ``chief.boot.app.build_app`` reads as a table of contents. The agent core
(the manager/dispatcher/tools_factory closure trap) and the default toolset live
next door in ``chief.boot.app`` and ``chief.boot.tools``; MCP boot is in
``chief.boot.mcp``.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.imessage import IMessageAdapter
from chief.adapters.socket import SocketAdapter
from chief.agent.compaction import Compactor
from chief.agent.manager import SessionManager
from chief.agent.windows import WindowResolver
from chief.approvals import ApprovalBroker
from chief.audit import AuditLog
from chief.budget import Budget
from chief.bus import EventBus
from chief.commands import CommandSet
from chief.config import Config
from chief.cron.service import CronService
from chief.dispatch import Dispatcher
from chief.gate import AskApproval, GatePolicy, load_approved, save_approved
from chief.hooks.posttool import PostTool
from chief.hooks.registry import HookRegistry
from chief.hub import ObserverHub
from chief.mcpclient.oauth import OAuthBroker
from chief.monitors.build import photo_stash
from chief.monitors.service import MonitorService
from chief.persistence.db import (
    SessionFactory,
    init_schema,
    make_engine,
    make_session_factory,
)
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import Provider
from chief.provider.factory import build_provider as build_provider
from chief.selfedit.inflight import InflightLog
from chief.selfedit.recovery import RestartController
from chief.tools import ToolDispatcher, ToolRegistry
from chief.web.adapter import WebAdapter
from chief.web.app import build_web_app
from chief.web.auth import Auth, load_or_create_secret
from chief.web.server import WebServer


@dataclass
class Gate:
    """The gate/approval layer: audit trail, policy, its persister, broker."""

    audit: AuditLog
    policy: GatePolicy
    allow_always: Callable[[str], None]
    approvals: ApprovalBroker


@dataclass
class Core:
    """The agent core services build_app threads into the toolset and App."""

    budget: Budget
    bus: EventBus
    hub: ObserverHub
    registry: ToolRegistry
    restart: RestartController
    manager: SessionManager
    dispatcher: Dispatcher
    monitors: MonitorService
    cron: CronService
    hooks: HookRegistry
    post_tool: PostTool | None = None
    ask: AskApproval | None = None
    # Builds a thread's gated tools; the subagent pool reuses it per run.
    tools_factory: Callable[..., ToolDispatcher] | None = None
    # Messages held unanswered, on disk; the boot resumes its leftovers.
    inflight: InflightLog | None = None


@dataclass
class Adapters:
    """The channel adapters registered on the dispatcher, plus the web server."""

    socket: SocketAdapter
    imessage: IMessageAdapter | None
    web_adapter: WebAdapter
    web_server: WebServer | None


async def build_persistence(
    config: Config,
) -> tuple[AsyncEngine, SessionFactory, MessageStore]:
    """Build the durable layer: engine, schema, session factory, store.

    Args:
        config: Supplies the database path.

    Returns:
        The engine, session factory and message store.
    """
    engine = make_engine(config.db_path)
    await init_schema(engine)
    factory = make_session_factory(engine)
    return engine, factory, MessageStore(factory)


def build_compactor(config: Config, provider: Provider) -> Compactor:
    """Build context compaction, sized to each thread's current model window.

    Args:
        config: Supplies the compaction and provider settings.
        provider: Runs the summarizing model turns.

    Returns:
        The compactor.
    """
    resolver = WindowResolver(
        windows=config.compaction_windows,
        default_window=config.compaction_default_window,
        # An alias that only carries sampling settings for a default-backend
        # model (the sampling policy learns these) still sizes like that model.
        aliases=[
            name
            for name, alias in config.provider_aliases.items()
            if (alias.backend, alias.model) != ("default", name)
        ],
        base_url=config.provider_base_url,
        api_key=config.openrouter_api_key,
    )

    def budgeted(thread: str, channel: str) -> bool:
        return not owner_audience(channel, thread, config.imessage_owner_handles)

    return Compactor(
        provider,
        config.default_model,
        resolver,
        ratio=config.compaction_ratio,
        keep_recent=config.compaction_keep_recent,
        message_budget=config.compaction_message_budget,
        budgeted=budgeted,
    )


def build_gate(config: Config) -> Gate:
    """Build the audit log, gate policy, always-allow persister, and broker.

    Args:
        config: Supplies the gate lists and the data directory.

    Returns:
        The gate layer.
    """
    audit = AuditLog(config.db_path.parent / "audit.jsonl")
    config_approved = set(config.gate_approved)
    approved_path = config.db_path.parent / "gate_approved.json"
    policy = GatePolicy(
        never=frozenset(config.gate_never),
        approved=config_approved | load_approved(approved_path),
    )

    def allow_always(tool_name: str) -> None:
        policy.allow_always(tool_name)
        save_approved(policy.approved - config_approved, approved_path)

    return Gate(audit, policy, allow_always, ApprovalBroker())


def build_adapters(
    config: Config,
    core: Core,
    store: MessageStore,
    commands: CommandSet,
    approvals: ApprovalBroker,
    broker: OAuthBroker,
) -> Adapters:
    """Register the socket, darwin-gated iMessage and web adapters, and the web server.

    Args:
        config: Supplies the channel and web settings.
        core: The agent core; its dispatcher gets every adapter.
        store: Message store the web app reads.
        commands: Command set whose palette feeds the web UI.
        approvals: Broker the web UI answers cards through.
        broker: OAuth broker for the web UI's MCP logins.

    Returns:
        The adapters; the web server exists only when a web password is set.
    """
    dispatcher = core.dispatcher
    socket_adapter = SocketAdapter(config.socket_path, dispatcher.handle)
    dispatcher.register(socket_adapter)

    imessage_adapter: IMessageAdapter | None = None
    if config.imessage_enabled and sys.platform == "darwin":
        imessage_adapter = IMessageAdapter(
            # fire_restart=False: adapter fires it after its cursor is durable.
            lambda m, t: dispatcher.handle(m, fire_restart=False, ticket=t),
            db_path=config.imessage_db_path,
            self_handles=config.imessage_self_handles,
            cursor_path=config.db_path.parent / "imessage_cursor",
            owner_db_path=config.imessage_owner_db_path,
            owner_handles=config.imessage_owner_handles,
            poll_seconds=config.imessage_poll_seconds,
            restart=core.restart,
            dedicated=config.imessage_dedicated,
            # Poll stage, ahead of the FIFO worker: card answers, mid-turn owner texts.
            resolve_approval=dispatcher.resolve_approval,
            inject=dispatcher.try_inject,
            track=dispatcher.track,  # at enqueue: the cursor is already saved
            stash=photo_stash(config),  # the owner's photos, for a model to see
        )
        dispatcher.register(imessage_adapter)

    # Web-origin turns stream to the hub; other channels reach it as ticks.
    web_adapter = WebAdapter(core.hub)
    dispatcher.register(web_adapter)
    web_server: WebServer | None = None
    if config.web_password:
        web_app = build_web_app(
            Auth(config.web_password, load_or_create_secret()),
            web_adapter,
            core.hub,
            dispatcher.handle,
            dispatcher.try_inject,
            core.monitors,
            store,
            commands.palette,
            core.manager,
            approvals,
            config.stream_channel_defaults,
            config.imessage_owner_handles,
            broker,
        )
        web_server = WebServer(web_app, config.web_host, config.web_port)
    return Adapters(socket_adapter, imessage_adapter, web_adapter, web_server)
