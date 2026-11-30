"""Boot phase for MCP: the server configs, the OAuth broker, and the manager.

Kept out of ``chief.wiring`` so that file stays under the 200-line cap, the way
``chief.peers.wiring`` keeps messaging out of ``chief.app``.
"""

from chief.audit import AuditLog
from chief.commands import CommandSet
from chief.config import Config
from chief.mcpclient.auth_tools import build_broker, register_auth_surface
from chief.mcpclient.config import ServerConfig, server_config_from_entry
from chief.mcpclient.manager import McpManager
from chief.mcpclient.oauth import OAuthBroker
from chief.wiring import Core


def build_mcp_configs(config: Config) -> tuple[ServerConfig, ...]:
    """Parse the ``mcp_servers`` entries into server configs.

    A malformed entry, or one whose ``${secret:}`` resolves to nothing, is
    dropped and logged by ``server_config_from_entry``, not raised.

    Args:
        config: Daemon config holding ``mcp_servers``.

    Returns:
        One config per well-formed entry.
    """
    return tuple(
        sc
        for name, entry in config.mcp_servers.items()
        if (sc := server_config_from_entry(name, entry)) is not None
    )


def build_mcp(
    config: Config, core: Core, commands: CommandSet, audit: AuditLog
) -> tuple[McpManager, tuple[ServerConfig, ...], OAuthBroker]:
    """Build the MCP manager, its server configs and the OAuth broker.

    MCP servers are pure config: the agent adds one by editing the
    ``mcp_servers`` key (then ``restart``), and it connects on the next boot.
    An ``auth: oauth`` server logs in through the broker built here. Its
    ``server_login`` tools, ``/login`` ``/logout`` commands and "needs login"
    hint are registered only when some server needs them, so an install without
    one keeps its toolset as it was.

    Args:
        config: Daemon config.
        core: Core wiring whose registry, dispatcher and hooks are used.
        commands: Slash-command set that gets ``/login`` and ``/logout``.
        audit: Log that records each login step.

    Returns:
        The manager, the parsed server configs and the broker.
    """
    broker = build_broker(config, core.dispatcher, audit)
    mcp_configs = build_mcp_configs(config)
    if any(sc.auth == "oauth" for sc in mcp_configs):
        register_auth_surface(broker, core.registry, commands, core.hooks)
    return McpManager(core.registry, broker), mcp_configs, broker
