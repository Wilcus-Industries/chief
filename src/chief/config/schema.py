"""The config schema: every key the daemon knows, as one typed dataclass.

Models ship with exactly one role — ``default``. The agent invents further
roles via self-config; core never hardcodes any (``downgrade`` and
``default_classifier`` are honored when present, never required).

A default is written here and nowhere else: :func:`chief.config.load.load_config`
validates only the keys config.yaml actually sets (pydantic, against these
annotations) and leaves the rest to the dataclass (see docs/CONFIG.md).
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field

from chief.policy import DEFAULT_CHANNEL_DEFAULTS, StreamPolicy

# Load-time constraints; a ``Config(...)`` built in code is not checked.
# Foot-guns, so rejected at boot: for compaction.ratio, 0 fires compaction
# every turn and >1 silently disables it; for typesafe.screen_threshold, 0
# flags everything and >1 nothing.
Ratio = Annotated[float, Field(gt=0, le=1)]
# 0 would mean "no subagent may run" or "warn on every message" — never what a
# typo meant — and a bool, float or string is refused rather than truncated.
PositiveInt = Annotated[int, Field(strict=True, gt=0)]


class ConfigError(ValueError):
    """A config.yaml value is the wrong shape and can't be coerced.

    Raised instead of letting a bad value crash deep in the boot path with an
    opaque ``TypeError``.
    """


@dataclass(frozen=True)
class BackendSpec:
    """A named provider backend: an endpoint, its wire ``kind``, and its key.

    ``kind`` is ``openai`` (any OpenAI-compatible endpoint: OpenRouter, a local
    proxy) or ``anthropic`` (the native Messages API; ``base_url`` defaults to
    Anthropic's). ``api_key`` is resolved AT LOAD from ``api_key_env`` (an env
    var name) then ``api_key_secret`` (a filename under ``secrets/``) — mirroring
    how ``openrouter_api_key`` resolves. No inline keys ever live in the yaml.
    """

    base_url: str
    api_key: str
    kind: str = "openai"


#: An alias's ``effort`` / ``temperature`` value meaning "never send it".
OFF = "off"


@dataclass(frozen=True)
class AliasSpec:
    """A typed model name mapped onto ``(backend, real model id)`` for routing.

    ``effort`` is the model's default reasoning effort, passed to the provider
    unvalidated, or :data:`OFF` to never send one; None leaves it to the
    shipped default. ``temperature`` False never sends ``models.temperature``.
    """

    backend: str
    model: str
    effort: str | None = None
    temperature: bool = True


@dataclass(frozen=True)
class Config:
    """Runtime configuration for the daemon."""

    models: dict[str, str] = field(
        default_factory=lambda: {"default": "qwen/qwen3-coder"}
    )
    temperature: float = 0.0
    db_path: Path = Path("data/chief.db")
    socket_path: Path = Path("data/chief.sock")
    max_concurrent_sessions: int = 10
    openrouter_api_key: str = ""
    # TypeSafe (System One): classifier backend + the core injection screen.
    # No key = the screen runs on models.screen_fallback (docs/SECURITY.md).
    typesafe_api_key: str = ""
    typesafe_base_url: str = "https://api.typesafe.ai/v1"
    typesafe_model: str = "jev-latest"
    typesafe_screen_threshold: Ratio = 0.5
    typesafe_usd_per_mtok: float = 0.042
    typesafe_timeout_s: float = 10.0
    # Tool-name globs the core tool screen covers (chief.screen.SCREENED_TOOLS).
    typesafe_screen_tools: tuple[str, ...] = ("shell", "spawn_agent", "mcp_*")
    # The OpenAI-compatible endpoint the provider streams from. Defaults to
    # OpenRouter; override to a local proxy (e.g. claude-code-openai-server,
    # which serves a Claude subscription in bare mode) to drive Anthropic via
    # OAuth instead of paying per token. Caveat: such a proxy reports no dollar
    # cost, so budget_cap_usd is inert against it. Set openrouter_api_key to the
    # proxy's bearer (e.g. CCI_API_KEY) — it is sent verbatim as Authorization.
    provider_base_url: str = "https://openrouter.ai/api/v1"
    # Named extra backends and typed-name -> (backend, real model) aliases for
    # per-model routing (see RouterProvider). Empty = the single legacy default
    # backend above.
    provider_backends: dict[str, "BackendSpec"] = field(default_factory=dict)
    provider_aliases: dict[str, "AliasSpec"] = field(default_factory=dict)
    gate_never: tuple[str, ...] = ()
    gate_approved: tuple[str, ...] = ()
    # Announce every non-card tool call on the session's own surface, so an
    # approved / "always allow"ed tool stays visible instead of silent.
    gate_announce: bool = True
    budget_cap_usd: float = 0.0
    budget_warn_ratio: float = 0.8
    quiet_hours: str = ""
    web_host: str = "127.0.0.1"
    web_port: int = 8130
    web_password: str = ""
    skills_dir: Path = Path("skills")
    agents_dir: Path = Path("agents")
    classifiers_dir: Path = Path("classifiers")
    mcp_servers: dict[str, dict[str, Any]] = field(default_factory=dict)
    packages_dir: Path = Path("packages")
    packages_repo: str = "https://github.com/Wilcus-Industries/chief-packages"
    shell_timeout_seconds: float = 20.0
    shell_output_limit: int = 30_000
    hooks_timeout_seconds: float = 10.0
    hooks_disabled: tuple[str, ...] = ()
    imessage_enabled: bool = False
    imessage_owner_handles: tuple[str, ...] = ()
    imessage_db_path: Path = field(
        default_factory=lambda: Path.home() / "Library/Messages/chat.db"
    )
    imessage_poll_seconds: float = 2.0
    # Dedicated mode only: the OWNER's chat.db, polled read-only alongside
    # chief's own so monitors on the owner's conversations keep working. A
    # plain statement of reach — the account boundary does not cover this one
    # dataset (docs/SECURITY.md).
    imessage_owner_db_path: Path | None = None
    # Chief's own handles. Its replies land in the owner's store as ordinary
    # is_from_me = 0 rows, so polling both stores without dropping these
    # re-creates the echo loop by another route.
    imessage_self_handles: tuple[str, ...] = ()
    # Which Apple ID chief speaks as. "self" (default, today's install): the
    # owner's own, so chief compensates for the shared self-chat — bot prefix,
    # twin dedup, self-chat query scope, out-of-band send guard. "dedicated":
    # chief's own Apple ID in its own user session; all four switch off.
    imessage_mode: str = "self"
    # Context compaction: fold old history into a summary note when a thread's
    # transcript nears the model's context window. Threshold = ratio * window;
    # the window is the thread's *current* model's, resolved per turn (config
    # override -> OpenRouter metadata -> default_window fallback).
    compaction_ratio: Ratio = 0.95
    compaction_keep_recent: int = 20
    compaction_default_window: int = 60_000
    compaction_windows: dict[str, int] = field(default_factory=dict)
    # Threads reaching more than the owner (groups, friends' 1:1s) also compact
    # once their messages alone pass this many tokens; 0 turns it off.
    compaction_message_budget: int = 90_000
    # Per-channel default stream policy (rich for the imessage/web observer
    # surfaces, coarse elsewhere). A session row's own override beats this; see
    # chief.policy.resolve.
    stream_channel_defaults: dict[str, StreamPolicy] = field(
        default_factory=lambda: dict(DEFAULT_CHANNEL_DEFAULTS)
    )
    # What a *scheduled* self-update may do with nobody present: off = manual
    # only, clean-only = apply clean updates and ask on a collision, full =
    # resolve collisions unattended and report afterwards. The owner asking
    # chief directly is always allowed, whatever this says.
    update_autonomy: str = "clean-only"
    # Cron spec for chief's own update schedule ("" = none). Config is the
    # source of truth — chief creates the schedule from this and re-creates it
    # when it is missing — so switching scheduled updates off means clearing
    # this key, not only deleting the schedule.
    update_schedule: str = ""
    # Async subagents (PRD #308): their own turn cap, apart from
    # max_concurrent_sessions so a fan-out can't starve the owner's threads; a
    # slot is held only while a subagent turn runs, never while it sits idle.
    subagents_max_concurrent: PositiveInt = 6
    subagents_idle_timeout_s: PositiveInt = 1800
    # Peer messaging loop guard: past this many messages between one pair of
    # sessions inside the rolling window, both sides get a warning (never refused).
    peers_loop_warn_count: PositiveInt = 8
    peers_loop_window_s: PositiveInt = 600

    @property
    def default_model(self) -> str:
        """The model of the ``default`` role."""
        return self.models["default"]

    @property
    def imessage_dedicated(self) -> bool:
        """Whether chief speaks as its own Apple ID."""
        return self.imessage_mode == "dedicated"

    @property
    def echo_guarded_handles(self) -> tuple[str, ...]:
        """The handles the out-of-band send guard covers; none in dedicated mode."""
        # Dedicated: texting the owner is an ordinary send that never polls back.
        return () if self.imessage_dedicated else self.imessage_owner_handles
