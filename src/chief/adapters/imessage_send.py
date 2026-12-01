"""iMessage outbound: the JXA send path and the out-of-band send guard.

Everything here is about *writing* into Messages — the fixed JXA script
chief's own ``send()`` runs, and the shell-tool guard that blocks any other
route to the owner's handle.
"""

import asyncio
from collections.abc import Awaitable, Callable

# Shell commands that can write into Messages behind the adapter's back. The
# adapter's own ``send()`` prefixes BOT_PREFIX so chief's replies in the shared
# self-chat are skipped on the next poll; an out-of-band sender (the ``imsg``
# CLI, raw osascript) writes an unprefixed row that polls back as an owner
# message — an infinite self-reply loop. The guard below blocks that
# mechanically; the skill-level "never imsg the owner" rule is not enough.
_OUT_OF_BAND_SENDERS = ("imsg", "osascript")


def owner_send_guard(
    owner_handles: tuple[str, ...],
) -> Callable[[str], str | None]:
    """Build a shell-tool guard refusing out-of-band sends to an owner handle.

    Args:
        owner_handles: The owner's handles; blank entries are ignored.

    Returns:
        A guard taking a shell command and returning an error message when it
        sends to an owner handle out of band, else None.
    """
    # Lowercased for matching: Apple-ID email handles are case-insensitive,
    # so `Owner@iCloud.com` must block `imsg send --to owner@icloud.com`.
    handles = tuple(h.strip().lstrip("+").lower() for h in owner_handles if h.strip())

    def guard(command: str) -> str | None:
        if not handles:
            return None
        lowered = command.lower()
        if not any(sender in lowered for sender in _OUT_OF_BAND_SENDERS):
            return None
        for handle in handles:
            if handle and handle in lowered:
                return (
                    "error: blocked — this command references an owner handle "
                    "via an out-of-band Messages sender (imsg/osascript). "
                    "Anything sent to the owner's own handle echoes back into "
                    "your inbox and starts an infinite self-reply loop. Answer "
                    "the owner in your normal reply instead; imsg is only for "
                    "OTHER recipients."
                )
        return None

    return guard


RunJxa = Callable[[str, tuple[str, ...]], Awaitable[str]]

SEND_TEXT_SCRIPT = (
    "function run(argv) {\n"
    "  const app = Application('Messages');\n"
    "  // Resolve on the iMessage account only. app.participants spans every\n"
    "  // account, and once the SMS account is connected (text forwarding) its\n"
    "  // participant matches first, so replies went out as green SMS and\n"
    "  // failed (error 4, 'Not Delivered').\n"
    "  // serviceType is an enum (whose() on a string throws -1700) and some\n"
    "  // accounts throw when read, so scan with try/catch. Participant ids are\n"
    "  // '<account id>:<handle>'.\n"
    "  const account = app.accounts().find(function (a) {\n"
    "    try { return a.serviceType() === 'iMessage'; } catch (e) { return false; }\n"
    "  });\n"
    "  const want = account.id() + ':' + argv[0];\n"
    "  let target = app.participants().find(function (p) {\n"
    "    try { return p.id() === want; } catch (e) { return false; }\n"
    "  });\n"
    "  if (target === undefined) {\n"
    "    target = account.participants.byId('iMessage;-;' + argv[0]);\n"
    "  }\n"
    "  app.send(argv[1], {to: target});\n"
    "  return 'sent';\n"
    "}"
)


async def run_jxa_subprocess(script: str, argv: tuple[str, ...]) -> str:
    """Run a JXA script via ``osascript``; script and argv are never spliced.

    Args:
        script: The JXA source.
        argv: Arguments passed to the script's ``run``.

    Returns:
        The script's stripped stdout.

    Raises:
        RuntimeError: If ``osascript`` exits non-zero.
    """
    proc = await asyncio.create_subprocess_exec(
        "osascript",
        "-l",
        "JavaScript",
        "-e",
        script,
        *argv,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"osascript failed: {stderr.decode().strip()}")
    return stdout.decode().strip()
