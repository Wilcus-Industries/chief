"""System prompt loading.

Two pieces with different lifecycles:

- The **base prompt** lives in an editable file (a self-edit target for the
  agent); the built-in default only covers a box where that file doesn't exist
  yet. It is boot-static — changing it goes through the self-edit pipeline,
  which restarts the daemon. The host's own notes (how to read a stamp, the
  skill and shell lines) are appended after it at boot, so replacing the base
  never leaves them out.
- The **soul** (``data/memory/Soul.md``, seeded by the soul package) is the
  agent's character. It is edited with the ordinary file/git tools, *not* the
  self-edit pipeline, so it must be read fresh — ``read_soul`` is called by the
  session per turn and inlined at the top of the prompt, so evolving the soul
  takes effect on the next turn without a restart.
"""

from pathlib import Path

from chief.agent.timestamps import STAMP_NOTE
from chief.persistence.store import MessageStore

DEFAULT_SYSTEM_PROMPT = (
    "You are chief, a personal agent running as a daemon on your owner's "
    "always-on machine. Be direct and concise. Use your tools when a task "
    "needs them; answer plainly when it doesn't. Before explaining a failure "
    "of your own tooling or behavior, verify the mechanism — read the "
    "relevant source or your audit log with your tools; never guess at how "
    "your own system works."
)

SYSTEM_PROMPT_PATH = Path("data/system.md")

# The soul package seeds this; absent until it is installed.
SOUL_PATH = Path("data/memory/Soul.md")

# Persistent operational instructions — how to work, not who I am.
INSTRUCTIONS_PATH = Path("data/memory/Instructions.md")

# Appended on a fresh install: the first conversation *is* onboarding.
ONBOARDING_SUFFIX = (
    "\n\nThis is a fresh install and this first conversation is onboarding: "
    "introduce yourself briefly, mention the owner can create monitors and "
    "recurring schedules by asking, and offer to help set up additional "
    "channels or packages."
)


def system_prompt(path: Path = SYSTEM_PROMPT_PATH) -> str:
    """Load the boot-static base prompt.

    Args:
        path: Editable prompt file.

    Returns:
        The file's text if present and non-empty, else the default prompt.
    """
    if path.exists():
        text = path.read_text().strip()
        if text:
            return text
    return DEFAULT_SYSTEM_PROMPT


async def boot_prompt(store: MessageStore, extras: str) -> str:
    """Build the boot-time prompt: base text, stamp explanation, then extras.

    The host's notes follow whichever base a box has. The onboarding suffix is
    added while no session exists yet.

    Args:
        store: Message store, checked for existing sessions.
        extras: Skill and shell lines appended after the stamp explanation.

    Returns:
        The assembled prompt.
    """
    prompt = f"{system_prompt()}\n\n{STAMP_NOTE}{extras}"
    if not await store.has_sessions():
        prompt += ONBOARDING_SUFFIX
    return prompt


def read_soul(
    soul_path: Path = SOUL_PATH,
    instructions_path: Path = INSTRUCTIONS_PATH,
) -> str:
    """Read the owner's ``Soul.md`` and ``Instructions.md`` fresh, never raising.

    The session calls it per turn and inlines the text at the top of the
    prompt, so edits to either file take effect next turn with no restart. An
    absent, unreadable, or non-UTF-8 file is skipped, so a hand-edited file can
    never crash the daemon.

    Args:
        soul_path: Soul file to read.
        instructions_path: Instructions file, appended after the soul.

    Returns:
        The stripped texts joined by a blank line, or an empty string when
        neither can be read (including when the soul package isn't installed).
    """
    parts: list[str] = []
    for path in (soul_path, instructions_path):
        try:
            text = path.read_text().strip()
            if text:
                parts.append(text)
        except (OSError, UnicodeDecodeError):
            pass
    return "\n\n".join(parts)
