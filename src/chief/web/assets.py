"""The web UI's static files: the JS, CSS and HTML under ``web/static/``.

``/app.js`` is the script files joined in ``SCRIPT_PARTS`` order into one global
scope, and ``/app.css`` is the two stylesheets joined. The ``*_pure.js`` files
and ``send_pending.js`` / ``send_keys.js`` hold DOM-free functions so the tests
can run them under node on their own.
"""

from importlib import resources

SCRIPT_PARTS = (
    "main.js",  # core helpers, status bar, readline completion, boot
    "buffers_pure.js",
    "buffers.js",  # the buffer sidebar: list, delete, new-buffer field, drawer
    "send_pending.js",
    "send_keys.js",
    "send.js",  # sending: the queued/interrupt pending list and keybinds
    "policy.js",  # the focused buffer's stream-policy panel
    "stream_pure.js",
    "stream.js",  # the SSE stream client
    "tools.js",  # activity groups and approval cards
    "markdown.js",  # the markdown renderer
)


def read(name: str) -> str:
    """Return one static file's text.

    Args:
        name: File name under ``web/static/``.

    Returns:
        The file's contents.
    """
    return (resources.files("chief.web") / "static" / name).read_text()


SCRIPT = "".join(read(name) for name in SCRIPT_PARTS)
STYLES = read("app.css") + read("chat.css")
LOGIN_PAGE = read("login.html")
CHAT_PAGE = read("chat.html")
