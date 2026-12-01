"""The config load path: validate config.yaml + env into a typed Config.

One strict yaml read (duplicate keys raise), then only the keys that are
actually set go through pydantic into :class:`chief.config.schema.Config` —
so every default lives on the schema and nowhere else.
"""

import dataclasses
import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import TypeAdapter, ValidationError

from chief.config import coerce
from chief.config.schema import Config, ConfigError


class _StrictLoader(yaml.SafeLoader):  # type: ignore[misc]  # yaml is untyped
    """SafeLoader that raises on duplicate mapping keys."""

    # PyYAML silently keeps the last duplicate, so a shell-appended second copy of
    # a config block parses fine and every check passes. Rejecting it makes the
    # second append fail loudly at the restart gate.


def _no_duplicates(loader: _StrictLoader, node: yaml.MappingNode) -> dict[Any, Any]:
    seen = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=True)
        if key in seen:
            raise ConfigError(
                f"duplicate key {key!r} in config.yaml (line "
                f"{key_node.start_mark.line + 1}) — the same block was written "
                "twice; merge the copies (use chief.config_apply, never append)"
            )
        seen.add(key)
    return dict(loader.construct_mapping(node, deep=True))


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates
)


def load_raw(path: Path = Path("config.yaml")) -> dict[str, Any]:
    """Parse config.yaml into a raw mapping.

    The single yaml read the loader and the hooks phase both go through, so a
    package's ``config_keys`` are sliced from the exact same source of truth.

    Args:
        path: The config file.

    Returns:
        The raw mapping, ``{}`` when the file is absent.

    Raises:
        ConfigError: On a duplicate top-level or nested key.
    """
    if path.exists():
        return yaml.load(path.read_text(), Loader=_StrictLoader) or {}
    return {}


# Yaml blocks: the field ``<block>_<key>`` is read from ``<block>.<key>``; every
# other field is a top-level key of its own name.
_SECTIONS = (
    "gate",
    "budget",
    "imessage",
    "shell",
    "hooks",
    "compaction",
    "update",
    "stream",
    "typesafe",
    "subagents",
    "peers",
)
# Top-level keys a ``CHIEF_<KEY>`` env var overrides.
_ENV_KEYS = (
    "db_path",
    "socket_path",
    "max_concurrent_sessions",
    "provider_base_url",
    "web_host",
    "web_port",
    "skills_dir",
    "agents_dir",
    "classifiers_dir",
    "packages_dir",
    "packages_repo",
)
# Secrets never come from the yaml: the env var, else ``secrets/<field>``.
_SECRET_ENV = {
    "openrouter_api_key": "OPENROUTER_API_KEY",
    "typesafe_api_key": "TYPESAFE_API_KEY",
    "web_password": "CHIEF_WEB_PASSWORD",
}
# Keys whose acceptable shapes are a judgement call (see coerce.py), applied
# whenever the key is written — even empty — before the type check.
_JUDGED = {
    "imessage_owner_handles": coerce.as_handles,
    "imessage_self_handles": coerce.as_handles,
    "imessage_mode": coerce.imessage_mode,
    "update_autonomy": coerce.autonomy,
    "provider_backends": coerce.backends,
    "provider_aliases": coerce.aliases,
    "stream_channel_defaults": coerce.stream_channel_defaults,
}
_MISSING = object()
_VALIDATOR = TypeAdapter(Config)


def load_config(path: Path = Path("config.yaml")) -> Config:
    """Load config.yaml (if present), then apply env overrides.

    A key that is absent, or written with an empty value, keeps the default
    on :class:`Config`.

    Args:
        path: The config file.

    Returns:
        The typed config.

    Raises:
        ConfigError: If a value is the wrong shape, or ``imessage.owner_db_path``
            is set without ``imessage.self_handles``.
    """
    raw = load_raw(path)
    values: dict[str, Any] = {
        name: os.environ.get(env, coerce.read_secret(Path("secrets") / name))
        for name, env in _SECRET_ENV.items()
    }
    for field in dataclasses.fields(Config):
        if field.name in _SECRET_ENV:
            continue
        value = _lookup(raw, _yaml_key(field.name))
        if field.name in _JUDGED and value is not _MISSING:
            values[field.name] = _JUDGED[field.name](value)
        elif value not in (None, "", _MISSING):
            values[field.name] = value
    # ``models`` holds the roles plus one non-role key, and a partial block
    # still gets the shipped ``default`` role.
    roles = dict(coerce.mapping(raw.get("models"), "models"))
    roles.pop("temperature", None)
    # A blank role is how a role gets cleared; it reads as unset.
    roles = {name: model for name, model in roles.items() if model not in (None, "")}
    values["models"] = Config().models | roles
    try:
        config = _VALIDATOR.validate_python(values)
    except ValidationError as exc:
        # ``from None``: pydantic's own text repeats the input, and the chained
        # traceback lands in the log — a block may hold credentials.
        raise ConfigError(_describe(exc)) from None
    if (
        config.imessage_dedicated
        and config.imessage_owner_db_path
        and not config.imessage_self_handles
    ):
        # Fail closed like imessage.mode itself: without self_handles, chief's
        # own replies come back out of the owner's store as ordinary inbound
        # rows — BOT_PREFIX is already off in dedicated mode — and reach the bus.
        raise ConfigError(
            "imessage.owner_db_path is set but imessage.self_handles is empty "
            "— chief would read its own replies back as input; set both or "
            "neither (docs/CONFIG.md)"
        )
    return config


def _yaml_key(field: str) -> str:
    """Return the dotted config.yaml key a Config field is read from."""
    if field == "temperature":
        return "models.temperature"
    section, _, key = field.partition("_")
    return f"{section}.{key}" if section in _SECTIONS else field


def _lookup(raw: dict[str, Any], dotted: str) -> Any:
    """Read one dotted key (env first where allowed); ``_MISSING`` if unset."""
    section, _, key = dotted.rpartition(".")
    if section:
        return coerce.mapping(raw.get(section), section).get(key, _MISSING)
    if key in _ENV_KEYS:
        # ``or``: an empty env var must not hide what the yaml says.
        return os.environ.get(f"CHIEF_{key.upper()}") or raw.get(key, _MISSING)
    return raw.get(key, _MISSING)


def _describe(exc: ValidationError) -> str:
    """Name each rejected value by its yaml key path."""
    return "; ".join(
        f"{'.'.join([_yaml_key(str(err['loc'][0])), *map(str, err['loc'][1:])])}: "
        f"{err['msg']}" + _got(err)
        for err in exc.errors()
    )


def _got(err: Any) -> str:
    """Quote the rejected value, unless its block can hold inline credentials."""
    # An mcp server spec may carry header tokens; the message lands in the log.
    return "" if err["loc"][0] == "mcp_servers" else f", got {err['input']!r}"
