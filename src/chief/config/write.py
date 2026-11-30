"""The config writer: deterministic deep-merge into config.yaml.

Writes go through here (via ``chief.config_apply`` and package install
scripts) so standard keys are set byte-exactly instead of retyped by the
model — and never appended, which the strict loader would reject as a
duplicate key on the next boot.

:func:`set_dedicated_mode` is the surgical counterpart, for the one write the
installer makes into a file that is still all comments.
"""

import re
from pathlib import Path
from typing import Any

import yaml

from chief.config.load import load_raw


def merge_config(updates: dict[str, Any], path: Path = Path("config.yaml")) -> None:
    """Deep-merge updates into config.yaml, creating it if absent.

    Nested mappings merge key-by-key; every other value is replaced.

    Args:
        updates: The keys to set.
        path: The config file.
    """
    raw = load_raw(path)
    path.write_text(yaml.safe_dump(_deep_merge(raw, updates), sort_keys=False))


def set_dedicated_mode(config_path: Path = Path("config.yaml")) -> bool:
    """Flip ``imessage.mode`` to ``dedicated`` in place.

    Args:
        config_path: The config file.

    Returns:
        True if the mode line was rewritten; False when the file, the
        ``imessage:`` block, or its ``mode:`` line is absent.
    """
    # A surgical edit, not a re-dump: at install time config.yaml is still the
    # seeded template and a yaml round-trip would strip every comment in it.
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


def _deep_merge(base: dict[str, Any], updates: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in updates.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = _deep_merge(current, value)
        else:
            merged[key] = value
    return merged
