#!/usr/bin/env python3
# ruff: noqa
# mypy: ignore-errors
# Vendored from NousResearch/hermes-agent (MIT); adapted for chief.
"""Watch any JSON endpoint that returns a list of objects; dedup by ID field.

Run from chief's repo root via the shell tool (usually from a `schedule`
prompt):

    uv run python skills/watchers/scripts/watch_http_json.py --name <name> ...

First run records a baseline (emits nothing); later runs emit only new
items. Empty stdout means nothing new.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _watermark import Watermark, format_items_as_markdown  # type: ignore


def _dig(obj, path: str):
    """Dotted-path lookup: _dig({'a':{'b':[1,2]}}, 'a.b') → [1,2]."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    return cur


def _parse_header(s: str):
    if ":" not in s:
        raise argparse.ArgumentTypeError(f"--header expects 'KEY: VALUE' (got {s!r})")
    k, v = s.split(":", 1)
    return (k.strip(), v.strip())


def main() -> int:
    """Poll a JSON endpoint and print the new items as Markdown.

    Returns:
        The process exit code: 0 on success, 2 on a failed or malformed fetch.
    """
    p = argparse.ArgumentParser(description="Poll a JSON endpoint.")
    p.add_argument("--name", required=True, help="Watcher name (used for state file)")
    p.add_argument("--url", required=True, help="JSON endpoint URL")
    p.add_argument(
        "--id-field", default="id", help="Field used to dedup items (default: 'id')"
    )
    p.add_argument(
        "--items-path",
        default="",
        help="Dotted path to the list inside the JSON response (e.g. 'data.events')",
    )
    p.add_argument(
        "--title-field",
        default="title",
        help="Field used as the item title in the rendered output (default: 'title')",
    )
    p.add_argument(
        "--url-field",
        default="url",
        help="Field used as the item URL in the rendered output (default: 'url')",
    )
    p.add_argument(
        "--body-field",
        default="",
        help="Optional body field to include as a snippet under each item",
    )
    p.add_argument(
        "--max",
        type=int,
        default=20,
        help="Max new items to emit per tick (default: 20)",
    )
    p.add_argument(
        "--header",
        action="append",
        type=_parse_header,
        default=[],
        metavar="KEY: VALUE",
        help="HTTP header (repeatable)",
    )
    p.add_argument(
        "--timeout",
        type=float,
        default=20.0,
        help="HTTP timeout in seconds (default: 20)",
    )
    args = p.parse_args()

    req = urllib.request.Request(args.url, headers={"User-Agent": "chief-watcher/1.0"})
    for k, v in args.header:
        req.add_header(k, v)

    try:
        with urllib.request.urlopen(req, timeout=args.timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as e:
        print(f"watch_http_json: HTTP {e.code} from {args.url}", file=sys.stderr)
        return 2
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        print(f"watch_http_json: network error: {e}", file=sys.stderr)
        return 2

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        print(f"watch_http_json: response is not valid JSON: {e}", file=sys.stderr)
        return 2

    items = _dig(data, args.items_path) if args.items_path else data
    if not isinstance(items, list):
        print(
            f"watch_http_json: items_path={args.items_path!r} did not resolve to a list "
            f"(got {type(items).__name__})",
            file=sys.stderr,
        )
        return 2

    # Keep only dicts — skip any bare strings / numbers so filter_new doesn't crash.
    items = [i for i in items if isinstance(i, dict)]

    wm = Watermark.load(args.name)
    new_items = wm.filter_new(items, id_key=args.id_field)
    wm.save()

    if args.max > 0:
        new_items = new_items[: args.max]

    body_key = args.body_field or None
    output = format_items_as_markdown(
        new_items,
        title_key=args.title_field,
        url_key=args.url_field,
        body_key=body_key,
    )
    if output:
        sys.stdout.write(output)
    return 0


if __name__ == "__main__":
    sys.exit(main())
