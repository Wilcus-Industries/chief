"""Per-value coercion for the config load path.

Split out of ``load.py`` so that file stays the field table and this one holds
the "what shapes are acceptable, and what is a foot-gun worth refusing at
boot" judgements. Everything here raises :class:`ConfigError` rather than
coercing a value whose wrong reading would fail silently later.
"""

import os
from pathlib import Path
from typing import Any

from chief.config.schema import AliasSpec, BackendSpec, ConfigError
from chief.policy import DEFAULT_CHANNEL_DEFAULTS, StreamPolicy

AUTONOMY_VALUES = ("off", "clean-only", "full")
IMESSAGE_MODES = ("self", "dedicated")


def read_secret(path: Path) -> str:
    """Read a secret file.

    Args:
        path: The secret file.

    Returns:
        Its stripped contents, or ``""`` when the file is absent.
    """
    return path.read_text().strip() if path.exists() else ""


def as_handles(value: Any) -> tuple[str, ...]:
    """Coerce ``imessage.owner_handles`` into a tuple of strings.

    A single quoted string becomes a one-element tuple; a list/tuple becomes
    per-element strings; missing/empty becomes ``()``.

    Args:
        value: The raw config value.

    Returns:
        The handles as strings.

    Raises:
        ConfigError: If ``value`` is a bare numeric scalar or a mapping.
    """
    if value is None or value == "":
        return ()
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list | tuple):
        return tuple(str(v) for v in value)
    # A bare ``+15551234567`` parses as the int 15551234567, silently dropping the
    # "+"; coercing it would scope to the wrong chat and fail silently. Raising
    # also turns a ``tuple(int)`` TypeError deep in boot (a boot loop) into an
    # actionable error.
    raise ConfigError(
        "imessage.owner_handles must be a quoted handle or a list of quoted "
        f'handles (e.g. ["+15551234567"]), got {type(value).__name__} '
        f"{value!r} — quote it so YAML keeps the leading '+'."
    )


def autonomy(value: Any) -> str:
    """Coerce ``update.autonomy``; reject anything outside the three values.

    Args:
        value: The raw config value.

    Returns:
        One of ``off``, ``clean-only`` or ``full``.

    Raises:
        ConfigError: If ``value`` is not one of those levels.
    """
    # A typo must not read as permission, nor as a silent ``off``: an unknown
    # value would decide unattended conflict resolution by accident, so it fails
    # the restart gate instead.
    if isinstance(value, bool):
        # YAML reads a bare ``off`` as False, which is what the owner meant.
        # A bare ``on``/``true`` names no level and is refused, not guessed at.
        if not value:
            return "off"
        raise ConfigError(
            "update.autonomy must be off, clean-only, or full — YAML read a "
            "bare on/true, which names no level; quote the value you meant."
        )
    parsed = str(value).strip()
    if parsed not in AUTONOMY_VALUES:
        raise ConfigError(
            f"update.autonomy must be {', '.join(AUTONOMY_VALUES)} — got {parsed!r}"
        )
    return parsed


def imessage_mode(value: Any) -> str:
    """Coerce ``imessage.mode``; refuse anything outside the two postures.

    Args:
        value: The raw config value.

    Returns:
        ``self`` or ``dedicated``.

    Raises:
        ConfigError: If ``value`` is neither.
    """
    parsed = str(value).strip()
    # A typo silently reading as ``self`` would leave the echo machinery on for a
    # chief with its own Apple ID (replies stamped 🤖, a scope that can't see
    # them), so it fails the boot instead.
    if parsed not in IMESSAGE_MODES:
        raise ConfigError(
            f"imessage.mode must be {' or '.join(IMESSAGE_MODES)} — got {parsed!r}"
        )
    return parsed


# Backend wire kinds and the base_url each defaults to (None = required).
BACKEND_KINDS = {"openai": None, "anthropic": "https://api.anthropic.com/v1"}


def backends(raw: dict[str, Any]) -> dict[str, BackendSpec]:
    """Coerce ``provider_backends`` into typed backend specs.

    Args:
        raw: The raw ``provider_backends`` mapping.

    Returns:
        The specs by backend name.

    Raises:
        ConfigError: If a backend has an unknown kind or no base URL.
    """
    out: dict[str, BackendSpec] = {}
    for name, spec in raw.items():
        kind = str(spec.get("kind", "openai"))
        if kind not in BACKEND_KINDS:
            raise ConfigError(
                f"provider_backends.{name}.kind must be one of "
                f"{', '.join(BACKEND_KINDS)} — got {kind!r}"
            )
        base_url = spec.get("base_url") or BACKEND_KINDS[kind]
        if not base_url:
            raise ConfigError(f"provider_backends.{name} needs a base_url")
        out[name] = BackendSpec(
            base_url=str(base_url), api_key=_backend_key(spec), kind=kind
        )
    return out


def _backend_key(spec: dict[str, Any]) -> str:
    """Resolve a backend key: ``api_key_env`` var first, then a secret file."""
    env = spec.get("api_key_env")
    if env and os.environ.get(env):
        return os.environ[env]
    if secret := spec.get("api_key_secret"):
        return read_secret(Path("secrets") / str(secret))
    return ""


def aliases(raw: dict[str, Any]) -> dict[str, AliasSpec]:
    """Coerce ``provider_aliases`` into typed alias specs.

    Args:
        raw: The raw ``provider_aliases`` mapping.

    Returns:
        The specs by typed model name.
    """
    return {
        name: AliasSpec(backend=str(spec["backend"]), model=str(spec["model"]))
        for name, spec in raw.items()
    }


def windows(raw: dict[str, Any]) -> dict[str, int]:
    """Coerce the ``compaction.windows`` override map to ``model-name -> tokens``.

    Args:
        raw: The raw ``compaction.windows`` mapping.

    Returns:
        Token windows by model name.
    """
    return {str(name): int(tokens) for name, tokens in raw.items()}


def stream_channel_defaults(raw: Any) -> dict[str, StreamPolicy]:
    """Coerce ``stream.channel_defaults`` to ``channel -> StreamPolicy``.

    Empty/missing keeps the shipped defaults (imessage + web rich). Each spec
    fills unlisted fields from the policy defaults (off).

    Args:
        raw: The raw ``stream.channel_defaults`` mapping.

    Returns:
        The policy by channel name.

    Raises:
        ConfigError: If a channel's spec is invalid, such as a bad ``results``
            mode, which is named rather than silently killing live results.
    """
    if not raw:
        return dict(DEFAULT_CHANNEL_DEFAULTS)
    out: dict[str, StreamPolicy] = {}
    for channel, spec in raw.items():
        try:
            out[str(channel)] = StreamPolicy.from_dict(dict(spec or {}))
        except ValueError as exc:
            raise ConfigError(f"stream.channel_defaults.{channel}: {exc}") from exc
    return out


def ratio(raw: Any, key: str = "compaction.ratio") -> float:
    """Coerce a ratio key, requiring it to lie in ``(0, 1]``.

    Args:
        raw: The raw config value.
        key: The config key, named in the error.

    Returns:
        The ratio as a float.

    Raises:
        ConfigError: If the ratio is outside ``(0, 1]``.
    """
    parsed = float(raw)
    # Foot-guns, so rejected at boot: for compaction.ratio, 0 fires compaction
    # every turn and >1 silently disables it; for typesafe.screen_threshold, 0
    # flags everything and >1 nothing.
    if not 0 < parsed <= 1:
        raise ConfigError(f"{key} must be in (0, 1], got {parsed}")
    return parsed


def positive_int(raw: Any, key: str) -> int:
    """Coerce a count/seconds key that must be a positive integer.

    Args:
        raw: The raw config value.
        key: The config key, named in the error.

    Returns:
        The integer.

    Raises:
        ConfigError: If ``raw`` is not a positive int.
    """
    # 0 would mean "no subagent may run" or "warn on every message" — never what a
    # typo meant — and a float or string is refused rather than truncated.
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        raise ConfigError(f"{key} must be a positive integer, got {raw!r}")
    return raw
