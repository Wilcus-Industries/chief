"""The config writer: deterministic deep-merge into config.yaml.

Writes go through here (via ``chief.config_apply``, package install scripts and
the sampling policy's :func:`turn_off`) so standard keys are set byte-exactly
instead of retyped by the model — and never appended, which the strict loader
would reject as a duplicate key on the next boot. Each write is a ruamel
round-trip, so the owner's comments and layout survive it, and it lands by an
atomic rename only once the new file loads through the strict loader.

:func:`set_dedicated_mode` is the surgical counterpart, for the one write the
installer makes into a file that is still all comments.
"""

import io
import logging
import re
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.error import YAMLError as RoundTripError
from ruamel.yaml.scalarstring import SingleQuotedScalarString

from chief.config.load import load_config, load_raw
from chief.config.schema import OFF, ConfigError
from chief.config_history import write_private

logger = logging.getLogger(__name__)

# How the strict loader (PyYAML, YAML 1.1) reads a plain scalar back.
_LOADER = yaml.resolver.Resolver()
_STR_TAG = "tag:yaml.org,2002:str"


def merge_config(updates: dict[str, Any], path: Path = Path("config.yaml")) -> None:
    """Deep-merge updates into config.yaml, creating it if absent.

    Nested mappings merge key-by-key; every other value is replaced. Comments
    and layout are kept.

    Args:
        updates: The keys to set.
        path: The config file.

    Raises:
        ConfigError: On a duplicate key, or when the merged config would not
            load; the file is left as it was.
    """
    _edit(path, lambda document: _merge(document, updates, last=True))


def turn_off(
    path: Path, model_key: str, setting: str, backend: str, model: str, today: date
) -> bool:
    """Set ``<setting>: off`` on one model's alias and say why on its line.

    Args:
        path: The config file.
        model_key: The alias, i.e. the model name a thread uses.
        setting: ``effort`` or ``temperature``.
        backend: Backend for the alias, when it has to be created.
        model: Real model id for the alias, when it has to be created.
        today: The date the comment carries.

    Returns:
        Whether config.yaml now says so. On False the file is untouched and the
        reason is logged.
    """
    note = f"auto: provider rejected {setting} ({today.isoformat()})"

    def change(document: CommentedMap) -> None:
        _note(_set_off(document, model_key, setting, backend, model), note)

    try:
        _edit(path, change)
    except (ConfigError, yaml.YAMLError, RoundTripError, OSError) as exc:
        logger.error(
            "could not turn %s off for %s in %s: %s", setting, model_key, path, exc
        )
        return False
    return True


def _edit(path: Path, change: Callable[[CommentedMap], None]) -> None:
    """Round-trip config.yaml through ``change``; replace it once the result loads."""
    path = path.resolve()  # a linked config.yaml stays a link; its target changes
    load_raw(path)  # the strict loader names a duplicated key; ruamel would not
    text = path.read_text() if path.exists() else ""
    loaded = _round_trip().load(text)
    if loaded is not None and not isinstance(loaded, CommentedMap):
        raise ConfigError(f"{path} must hold a mapping")
    document = CommentedMap() if loaded is None else loaded
    # A file of nothing but comments gives them no node to ride on, so they
    # are kept as text above the new keys.
    kept = "" if loaded is not None or not text else text.rstrip("\n") + "\n"
    change(document)
    out = io.StringIO()
    _round_trip().dump(document, out)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    write_private(path, (kept + out.getvalue()).encode(), mode, check=load_config)


def _round_trip() -> YAML:
    loader = YAML()
    loader.preserve_quotes = True
    loader.width = 4096  # never fold a long value the owner wrote on one line
    return loader


def _merge(node: CommentedMap, updates: dict[str, Any], *, last: bool) -> None:
    for key, value in updates.items():
        current = node.get(key)
        if isinstance(current, CommentedMap) and isinstance(value, dict):
            _merge(current, value, last=False)
        else:
            _add(node, key, _pinned(value), last=last)


def _add(node: CommentedMap, key: str, value: Any, *, last: bool = False) -> None:
    """Set ``key`` in place, or add it without moving any comment."""
    # Comments above a nested block's next sibling ride on its last key, so a
    # key appended there would land below them; first is safe. At the top
    # level, or in a flow mapping, nothing follows: it goes last.
    if key in node or last or node.fa.flow_style():
        node[key] = value
    else:
        node.insert(0, key, value)


def _pinned(value: Any) -> Any:
    """Quote any string the strict loader would read back as another type."""
    # ruamel writes YAML 1.2, where a bare off or 9:30 is still a string; the
    # strict loader reads YAML 1.1, where they are a bool and an int.
    if isinstance(value, dict):
        return {key: _pinned(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_pinned(item) for item in value]
    if (
        isinstance(value, str)
        and _LOADER.resolve(yaml.ScalarNode, value, (True, False)) != _STR_TAG
    ):
        return SingleQuotedScalarString(value)
    return value


def _set_off(
    document: CommentedMap, model_key: str, setting: str, backend: str, model: str
) -> list[tuple[CommentedMap, str]]:
    """Set the alias's ``setting`` off; return the (mapping, key) path down to it."""
    aliases = document.get("provider_aliases")
    if not isinstance(aliases, CommentedMap):
        aliases = CommentedMap()
        _add(document, "provider_aliases", aliases, last=True)
    alias = aliases.get(model_key)
    if not isinstance(alias, CommentedMap):
        alias = CommentedMap(backend=_pinned(backend), model=_pinned(model))
        alias.fa.set_flow_style()
        _add(aliases, model_key, alias)
    # A plain off, which the strict loader reads as False: the schema takes
    # that as off, and it reads the way the owner would write it.
    _add(alias, setting, OFF)
    return [(document, "provider_aliases"), (aliases, model_key), (alias, setting)]


def _note(path: list[tuple[CommentedMap, str]], text: str) -> None:
    """End the line of the deepest block-style key on ``path`` with ``# text``."""
    # A comment inside a flow mapping would comment out the rest of its line.
    node, key = next((n, k) for n, k in reversed(path) if not n.fa.flow_style())
    item = node.ca.items.get(key)
    token = item[2] if item else None
    if token is None:
        node.yaml_add_eol_comment(text, key)
        return
    # The token holds this line's comment and the comment lines below it.
    line, newline, below = token.value.partition("\n")
    head = f"{line}; {text}" if line.strip() else f"# {text}"
    token.value = head + newline + below


def set_dedicated_mode(config_path: Path = Path("config.yaml")) -> bool:
    """Flip ``imessage.mode`` to ``dedicated`` in place.

    Args:
        config_path: The config file.

    Returns:
        True if the mode line was rewritten; False when the file, the
        ``imessage:`` block, or its ``mode:`` line is absent.
    """
    # A surgical edit of the one line: at install time config.yaml is still
    # the seeded template, and nothing else in it may change.
    if not config_path.exists():
        return False
    text = config_path.read_text()
    match = find_block_key(text, "imessage", "mode")
    if match is None or not match.group(2):
        return False
    config_path.write_text(
        text[: match.start()] + f"{match.group(1)}mode: dedicated" + text[match.end() :]
    )
    return True


def find_block_key(text: str, block: str, key: str) -> re.Match[str] | None:
    """Find the ``key:`` line nested under the top-level ``block:`` mapping.

    Args:
        text: The config.yaml text.
        block: The top-level key whose mapping is searched.
        key: The nested key to find.

    Returns:
        The match, with offsets into ``text``: group 1 is the indent, group 2
        the value with surrounding blanks stripped. ``None`` when the block or
        the key inside it is absent.
    """
    # Anchored on the block and bounded by the next top-level key, since
    # config.yaml is user-ordered and package-extended, so the first `key:` in
    # the file may belong to another block.
    head = re.search(rf"^{re.escape(block)}:[ \t]*$", text, re.M)
    if head is None:
        return None
    tail = re.compile(r"^[^\s#]", re.M).search(text, head.end())
    end = tail.start() if tail else len(text)
    line = re.compile(rf"^([ \t]+){re.escape(key)}:[ \t]*(.*?)[ \t]*$", re.M)
    return line.search(text, head.end(), end)
