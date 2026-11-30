"""Telling the owner a server needs login: once per wall, across restarts."""

import asyncio
import logging
from pathlib import Path

# The gate's json-list-of-names persistence, reused for the same shape of data.
from chief.gate import load_approved as load_names
from chief.gate import save_approved as save_names
from chief.mcpclient.oauth_types import Send, Surface

logger = logging.getLogger(__name__)

#: How long a notice may take to send. A channel that hangs must not keep the
#: supervisor from listening for the owner's /login.
NOTICE_TIMEOUT_SECONDS = 10.0


class Notices:
    """Remember which "needs login" notices were sent, in a small json file.

    A server that stays logged out must not text the owner on every boot, so a
    notice is due once; a successful login clears it, because the *next* wall is
    news again. A logout the owner asked for is marked sent: they know.
    """

    def __init__(self, send: Send, target: Surface, path: Path) -> None:
        """Load the notified set from ``path``; treat an unreadable file as empty.

        Args:
            send: Delivers a notice to a surface.
            target: Surface that gets the notices.
            path: Json file holding the names already notified.
        """
        self._send = send
        self._target = target
        self._path = path
        try:
            self._sent = load_names(path)
        except (OSError, ValueError):
            logger.warning("%s is unreadable; treating no one as notified", path)
            self._sent = set()

    def due(self, server: str) -> bool:
        """Return whether the owner has not yet been told ``server`` needs login."""
        return server not in self._sent

    async def send(self, server: str) -> None:
        """Tell the owner ``server`` needs login; a dead channel is logged, not raised.

        A notice that did not go out stays due.

        Args:
            server: Name of the parked server.
        """
        text = (
            f"{server.capitalize()} needs login. "
            f'Say "connect {server}" or /login {server}.'
        )
        try:
            await asyncio.wait_for(
                self._send(self._target, text), NOTICE_TIMEOUT_SECONDS
            )
        except Exception:
            logger.exception("could not tell the owner %s needs login", server)
            return
        self.mark(server)

    def mark(self, server: str) -> None:
        """Record that the owner knows ``server`` needs login.

        Args:
            server: Name of the server.
        """
        self._sent.add(server)
        self._persist()

    def clear(self, server: str) -> None:
        """Forget ``server``'s notice, so its next login wall is news again.

        Args:
            server: Name of the server.
        """
        if server in self._sent:
            self._sent.discard(server)
            self._persist()

    def _persist(self) -> None:
        # Best effort: the supervisor marks and clears from inside its own failure
        # and connect handling, where a write that raised would end it. An
        # unwritable file (another owner, a full disk) is logged and the set in
        # memory stays what this run goes by; the file keeps its old contents, so
        # a restart may repeat a notice, or skip one.
        try:
            save_names(self._sent, self._path)
        except OSError:
            logger.warning(
                "could not save %s; notices are remembered for this run only",
                self._path,
                exc_info=True,
            )
