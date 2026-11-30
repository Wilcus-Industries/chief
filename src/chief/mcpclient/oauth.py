"""OAuth logins for MCP servers: who needs one, how it is asked for, how it ends.

The SDK's ``OAuthClientProvider`` does the protocol — discovery, registration,
PKCE, refresh. This broker is what chief adds around it. A server connects
*passively* on every boot and reconnect: a good token connects, a refreshable
one refreshes, and only a real auth failure — a refresh the token endpoint
refused, a token the server no longer accepts — reaches the redirect step, where
it becomes ``NeedsAuth``. That parks the server (one notice to the owner), after
one retry on a forced refresh when a refresh token is stored. A network error, a
5xx or a 429 is not one: that connection fails the ordinary way and is retried
with the stored login kept. A ``/login`` arms one *interactive* attempt that
sends the owner a link instead and waits, bounded, for the address the browser
ends up on.
"""

import logging
import time
from collections.abc import Callable
from pathlib import Path

from mcp.client.auth import OAuthClientProvider

from chief.audit import AuditLog
from chief.mcpclient import oauth_attempt as attempts
from chief.mcpclient import oauth_login as login
from chief.mcpclient.config import ServerConfig
from chief.mcpclient.oauth_flow import LoginFlow, new_provider
from chief.mcpclient.oauth_notice import Notices
from chief.mcpclient.oauth_types import (
    FLOW_TTL_SECONDS,
    AuthState,
    LoginAttempt,
    LoginResult,
    Send,
    ServerAuth,
    Surface,
)
from chief.mcpclient.token_store import FileTokenStorage

logger = logging.getLogger(__name__)


class OAuthBroker:
    """Tracks each ``auth: oauth`` server's login state and runs its logins."""

    def __init__(
        self,
        *,
        send: Send,
        audit: AuditLog,
        notice_to: Surface,
        redirect_uri: str,
        token_dir: Path,
        notified_path: Path,
        clock: Callable[[], float] = time.monotonic,
        flow_ttl: float = FLOW_TTL_SECONDS,
    ) -> None:
        """Create a broker with no servers registered.

        Args:
            send: Delivers a login link or notice to a surface.
            audit: Log that records each login step.
            notice_to: Surface that gets the "needs a login" notices.
            redirect_uri: Address the browser ends up on after approving.
            token_dir: Directory holding each server's token file.
            notified_path: File remembering which servers' notices were sent.
            clock: Monotonic time source (injectable for tests).
            flow_ttl: Seconds a login link stays valid.
        """
        self._send = send
        self._audit = audit
        self._redirect_uri = redirect_uri
        self._token_dir = token_dir
        self._clock = clock
        self._ttl = flow_ttl
        self._notices = Notices(send, notice_to, notified_path)
        self._servers: dict[str, ServerAuth] = {}

    # -- what the supervisor drives -----------------------------------------

    def register(self, config: ServerConfig) -> None:
        """Start tracking an ``auth: oauth`` server.

        Args:
            config: The server's config.
        """
        self._servers[config.name] = ServerAuth(config)

    def provider_for(
        self, config: ServerConfig, attempt: LoginAttempt | None
    ) -> OAuthClientProvider:
        """Build a fresh SDK provider for one connection attempt.

        Args:
            config: The server being connected.
            attempt: The ``/login`` driving it, or None for a passive boot or
                reconnect.

        Returns:
            A provider bound to the server's token store and login flow.
        """
        record = self._servers[config.name]
        flow = LoginFlow(record, attempt, self._send, self._clock, self._ttl)
        storage = self._storage(record)
        return new_provider(config, storage, flow, self._redirect_uri, self._ttl)

    def needs_login(self, server: str) -> bool:
        """Park ``server`` on a login.

        Args:
            server: Name of the server that hit a login wall.

        Returns:
            True when the owner has not yet been told.
        """
        record = self._servers[server]
        if record.state != "needs_auth":  # a failed login is already parked
            self._audit_best_effort("mcp_auth_needed", server, "no_login")
        record.state = "needs_auth"
        return self._notices.due(server)

    async def send_notice(self, server: str) -> None:
        """Tell the owner ``server`` needs a login, once per wall, best effort.

        Args:
            server: Name of the parked server.
        """
        await self._notices.send(server)

    async def next_login(self, server: str) -> LoginAttempt:
        """Wait until the owner asks to log in to ``server``.

        Args:
            server: Name of the parked server.

        Returns:
            The ``/login`` attempt that woke it.
        """
        return await attempts.next_attempt(self._servers[server])

    def connected(self, server: str, count: int, attempt: LoginAttempt | None) -> None:
        """Mark ``server`` up, clear its notice and end the logins that got it here.

        Args:
            server: Name of the connected server.
            count: Number of tools it registered.
            attempt: The ``/login`` the connection was made for, if any.
        """
        record = self._servers[server]
        record.state = "connected"
        record.dropped.clear()
        self._notices.clear(server)
        if attempts.connected(record, count, attempt):
            self._audit_best_effort("mcp_auth_complete", server, "connected")

    def disconnected(self, server: str) -> None:
        """Note that a connected ``server`` dropped, not for a login wall.

        Args:
            server: Name of the dropped server.
        """
        if self._servers[server].state == "connected":
            self._servers[server].state = "connecting"

    def force_refresh(self, server: str) -> bool:
        """Make ``server``'s next connection refresh its stored access token.

        Args:
            server: Name of the server.

        Returns:
            False when no refresh token is stored.
        """
        return self._storage(self._servers[server]).force_refresh()

    def disabled(self, server: str) -> None:
        """Mark ``server`` as failed to start and no longer retried.

        Args:
            server: Name of the server.
        """
        self._servers[server].state = "disabled"

    def login_failed(self, attempt: LoginAttempt, exc: BaseException) -> None:
        """End ``attempt`` with the reason; the server stays parked.

        Args:
            attempt: The ``/login`` that failed.
            exc: Why it failed.
        """
        record = self._servers[attempt.server]
        reason = attempts.failed(record, attempt, exc)
        self._audit_best_effort("mcp_auth_fail", attempt.server, reason)

    async def logged_out(self, server: str) -> None:
        """Wait for ``logout`` to ask the live connection to end.

        Args:
            server: Name of the connected server.
        """
        record = self._servers[server]
        await record.dropped.wait()
        record.dropped.clear()

    # -- what the owner drives ----------------------------------------------

    def state(self, server: str) -> AuthState:
        """Return ``server``'s login state.

        Args:
            server: Name of the server.

        Returns:
            Its state, or ``disabled`` for one this broker does not run.
        """
        record = self._servers.get(server)
        return record.state if record else "disabled"

    def needs_auth(self) -> list[str]:
        """Return the names of servers waiting on a login, sorted."""
        return sorted(n for n, r in self._servers.items() if r.state == "needs_auth")

    async def start_login(self, server: str, surface: Surface) -> str:
        """Send ``surface`` a login link for ``server``, replacing any open one.

        Args:
            server: Name of the server to log in to.
            surface: Where the link is sent.

        Returns:
            Text for the asker: what was sent, or an error.
        """
        record = self._servers.get(server)
        if record is None:
            return _unknown(server)
        if record.state == "needs_auth":
            self._audit.record("mcp_auth_start", server=server, reason="requested")
        return await login.start(record, surface)

    async def complete_login(
        self, callback_url: str, server: str | None = None
    ) -> LoginResult:
        """Finish a login from the address the owner's browser ended up on.

        Args:
            callback_url: The address the browser ended up on.
            server: Server the owner named, or None to match by the address.

        Returns:
            Whether the login succeeded, and a message for the owner.
        """
        records = self._servers.values()
        clock, ttl = self._clock, self._ttl
        return await login.complete(records, callback_url, server, clock, ttl)

    async def logout(self, server: str) -> str:
        """Forget ``server``'s login without telling the owner it needs one again.

        Args:
            server: Name of the server to log out of.

        Returns:
            Text for the asker: the outcome, or an error.
        """
        record = self._servers.get(server)
        if record is None:
            return _unknown(server)
        result = await login.logout(record, self._storage(record))
        if result.ok:
            self._notices.mark(server)
            self._audit.record("mcp_auth_logout", server=server, reason="requested")
        return result.message

    def _audit_best_effort(self, kind: str, server: str, reason: str) -> None:
        """Write an audit record, logging instead of raising on OSError."""
        # The supervisor audits mid-failure and mid-connect, where a log that
        # cannot be written must cost the line, not the supervisor.
        try:
            self._audit.record(kind, server=server, reason=reason)
        except OSError:
            logger.warning("could not audit %s for %s", kind, server, exc_info=True)

    def _storage(self, record: ServerAuth) -> FileTokenStorage:
        """Build a token store that stops writing after a logout."""
        config, generation = record.config, record.generation
        assert config.url is not None
        return FileTokenStorage(
            self._token_dir,
            config.name,
            config.url,
            self._redirect_uri,
            writable=lambda: record.generation == generation,
        )


def _unknown(server: str) -> str:
    return f"error: '{server}' is not an OAuth MCP server"
