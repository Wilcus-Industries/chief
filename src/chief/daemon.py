"""The assembled daemon and its lifecycle (built by chief.boot.app.build_app)."""

import logging
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.imessage import IMessageAdapter
from chief.adapters.socket import SocketAdapter
from chief.bus import EventBus
from chief.config import Config
from chief.cron.service import CronService
from chief.dispatch import Dispatcher
from chief.hub import ObserverHub
from chief.mcpclient.manager import McpManager, ServerConfig
from chief.monitors.service import MonitorService
from chief.peers.router import PeerRouter
from chief.persistence.store import MessageStore
from chief.selfedit.inflight import InflightLog
from chief.subagents.pool import SubagentPool
from chief.tools.shell.service import ShellService
from chief.web.adapter import WebAdapter
from chief.web.server import WebServer

logger = logging.getLogger(__name__)


@dataclass
class Peers:
    """The messaging services ``build_app`` threads into tools and the App.

    ``pre_restart`` records the live subagents so each parent hears, after the
    reboot, that its subagent died (registered on the restart controller).
    """

    router: PeerRouter
    pool: SubagentPool
    pre_restart: Callable[[], None]

    async def aclose(self) -> None:
        """Silently cancel subagents, then in-flight deliveries, at shutdown."""
        await self.pool.aclose()
        await self.router.aclose()


@dataclass
class App:
    """The assembled daemon and its lifecycle."""

    config: Config
    engine: AsyncEngine
    store: MessageStore
    dispatcher: Dispatcher
    socket_adapter: SocketAdapter
    monitor_service: MonitorService
    cron_service: CronService
    bus: EventBus
    hub: ObserverHub
    web_adapter: WebAdapter
    web_server: WebServer | None
    mcp_manager: McpManager
    mcp_configs: tuple[ServerConfig, ...]
    imessage_adapter: IMessageAdapter | None
    shell_service: ShellService
    peers: Peers | None = None
    inflight: InflightLog | None = None

    async def start(self) -> None:
        """Start the adapters and services, then connect the MCP servers.

        A server that fails to connect is logged and skipped.
        """
        # Fail closed on monitors written before the scoping rule (#285).
        await self.monitor_service.disable_unscoped()
        await self.socket_adapter.start()
        await self.web_adapter.start()
        if self.imessage_adapter is not None:
            await self.imessage_adapter.start()
        self.cron_service.start()
        if self.web_server is not None:
            await self.web_server.start()
        for server in self.mcp_configs:
            try:
                await self.mcp_manager.connect(server)
            except Exception:
                # A dead sidecar must not keep the whole daemon down.
                logger.exception("mcp server %s failed to connect", server.name)

    async def stop(self) -> None:
        """Stop every service and adapter, then dispose the database engine."""
        await self.mcp_manager.stop()
        # End every web UI /events stream BEFORE stopping the web server: its
        # graceful shutdown waits for open connections, and those streams only
        # end on hub.close() — closing the hub after it deadlocked every
        # restart made while a web UI tab was open.
        self.hub.close()
        if self.web_server is not None:
            await self.web_server.stop()
        await self.cron_service.stop()
        if self.peers is not None:
            await self.peers.aclose()
        if self.imessage_adapter is not None:
            await self.imessage_adapter.stop()
        await self.web_adapter.stop()
        await self.socket_adapter.stop()
        await self.shell_service.aclose()
        await self.engine.dispose()
