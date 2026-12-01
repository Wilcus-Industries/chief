"""Assemble chief's default native toolset onto a ToolRegistry.

One place wires every in-process tool the agent gets at boot: the
self-management tools (``session``/``switch_model``/``end_turn_silent``/
``monitor``/``schedule``), the
file tools (``read_file``/``grep``/``write_file``/``edit_file``), the host
``shell``, the guarded ``restart``, skills, and subagent spawn. Package discovery
is the ``chief-pkg`` CLI run through ``shell`` and install is document-driven, so
neither is its own native tool. Channel- and capability-specific tools arrive later
as package-registered tools; this is only the always-on core set.
"""

from collections.abc import Sequence
from pathlib import Path

from chief.agent.manager import SessionManager
from chief.agent.model_tools import register_switch_model_tool
from chief.agent.session_tools import register_session_tools
from chief.agent.silent_tool import register_end_turn_silent_tool
from chief.cron.service import CronService
from chief.cron.tools import register_cron_tools
from chief.gate import AskApproval
from chief.monitors.service import MonitorService
from chief.monitors.tools import register_monitor_tools
from chief.peers.router import PeerRouter
from chief.peers.tools import register_send_msg_tool
from chief.selfedit.pipeline import SelfEditPipeline
from chief.selfedit.tools import register_restart_tool
from chief.skills import SkillLibrary, register_skill_tools
from chief.subagents import AgentRegistry, register_spawn_tool
from chief.subagents.pool import SubagentPool
from chief.tools import ToolRegistry
from chief.tools.files import register_file_tools
from chief.tools.shell.service import ShellGuard, ShellService, register_shell_tool


def register_native_tools(
    registry: ToolRegistry,
    *,
    manager: SessionManager,
    monitor_service: MonitorService,
    cron_service: CronService,
    selfedit_pipeline: SelfEditPipeline,
    skills: SkillLibrary,
    shell_service: ShellService,
    agents_dir: Path,
    root: Path,
    shell_guards: Sequence[ShellGuard] = (),
    model_aliases: frozenset[str] = frozenset(),
    ask: AskApproval | None = None,
    router: PeerRouter | None = None,
    pool: SubagentPool | None = None,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
) -> None:
    """Register the always-on native tool set onto a registry at boot.

    Args:
        registry: The registry to add the tools to.
        manager: Session manager the session and model tools drive.
        monitor_service: Backs the ``monitor`` tool.
        cron_service: Backs the ``schedule`` tool.
        selfedit_pipeline: Backs the guarded ``restart`` tool.
        skills: Library the skill tools load from.
        shell_service: Owns the host shells the ``shell`` tool drives.
        agents_dir: Seeds the subagent registry for ``spawn_agent``.
        root: Repo root the file tools resolve relative paths against.
        shell_guards: Guards the ``shell`` tool consults.
        model_aliases: Configured ``provider_aliases`` keys that
            ``switch_model`` and ``session`` create validate against.
        ask: Approval-card path the ``schedule`` tool raises for command
            schedules; without it, creating one is refused.
        router: Backs ``send_msg``; absent in unit wiring with no messaging.
        pool: Runs ``spawn_agent``'s subagents; absent in unit wiring with no
            messaging.
        owner_handles: Lets ``session list`` mark the owner's threads.
        primary: The thread a forward to the owner goes to, for
            ``session list``.
    """
    register_session_tools(
        registry,
        manager,
        owner_handles=owner_handles,
        primary=primary,
        model_aliases=model_aliases,
    )
    register_switch_model_tool(registry, manager, model_aliases=model_aliases)
    register_end_turn_silent_tool(registry)
    register_monitor_tools(registry, monitor_service)
    register_cron_tools(registry, cron_service, ask=ask)
    register_file_tools(registry, root)
    register_shell_tool(registry, shell_service, guards=shell_guards)
    register_restart_tool(registry, selfedit_pipeline)
    register_skill_tools(registry, skills)
    if router is not None:
        register_send_msg_tool(registry, router)
    if pool is not None:
        register_spawn_tool(registry, AgentRegistry(agents_dir), pool)
