"""Boot phase for messaging: the router and the subagent pool.

Wired into the manager (orphan cleanup) and the restart controller (restart
notices) — kept out of ``chief.boot.app`` so that file stays a short table of
contents.
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial

from chief.agent.subagent_drive import RunDeps
from chief.agent.subagent_notices import write_notices
from chief.agent.subagent_pool import SubagentPool
from chief.audit import AuditLog
from chief.boot.wiring import Core
from chief.config import Config
from chief.peers.loopguard import PairCounter
from chief.peers.router import PeerRouter
from chief.persistence.store import MessageStore
from chief.policy import owner_audience
from chief.provider.base import Provider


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


def build_peers(
    core: Core,
    config: Config,
    store: MessageStore,
    audit: AuditLog,
    provider: Provider,
) -> Peers:
    """Build the router and subagent pool and wire them into the core.

    The router wakes idle receivers through the real dispatcher; the pool gates
    each run through the parent's tools factory.

    Args:
        core: The core services to wire into; needs a ``tools_factory``.
        config: Daemon config.
        store: Resolves thread channels.
        audit: Records peer messages.
        provider: Model provider subagents run on.

    Returns:
        The messaging services.

    Raises:
        ValueError: If ``core`` has no ``tools_factory``.
    """
    if core.tools_factory is None:
        raise ValueError("build_peers needs the core's tools_factory")
    counter = PairCounter(config.peers_loop_warn_count, config.peers_loop_window_s)
    audience = partial(owner_audience, owner_handles=config.imessage_owner_handles)
    router = PeerRouter(
        core.manager, store, audit, core.dispatcher.handle, counter, audience
    )
    deps = RunDeps(
        provider=provider,
        default_model=config.default_model,
        slots=asyncio.Semaphore(config.subagents_max_concurrent),
        budget=core.budget,
        post_tool=core.post_tool,
        downgrade_model=config.models.get("downgrade"),
    )
    pool = SubagentPool(
        deps,
        core.tools_factory,
        router.deliver,
        audit,
        float(config.subagents_idle_timeout_s),
    )
    router.pool = pool
    core.manager.set_on_wipe(pool.cancel_children)
    data_dir = config.db_path.parent

    def pre_restart() -> None:
        write_notices(data_dir, pool.snapshot_for_restart())

    core.restart.add_pre_restart(pre_restart)
    return Peers(router, pool, pre_restart)
