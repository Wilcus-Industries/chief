"""What the OAuth pieces pass around.

Surfaces, per-server state, the open login's records, and the exceptions that
carry a login's fate.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from chief.mcpclient.config import ServerConfig

#: (channel, thread_key): the conversation a login was asked for in.
Surface = tuple[str, str]
Send = Callable[[Surface, str], Awaitable[None]]
AuthState = Literal["connecting", "connected", "needs_auth", "disabled"]

#: The loopback host in the registered redirect URI. One constant so switching
#: to ``localhost`` (should a provider insist) is a one-line change; a stored
#: registration made under the old host is ignored, see ``FileTokenStorage``.
REDIRECT_HOST = "127.0.0.1"
CALLBACK_PATH = "/oauth/callback"
FLOW_TTL_SECONDS = 600.0


class NeedsAuth(Exception):
    """A server wants a login nobody has asked for.

    Raised from the redirect step of an attempt that is not a ``/login``: the
    SDK reaches that step only after a real auth failure (no token, a refresh
    the token endpoint refused, a token the server no longer accepts), never for
    a network error, a 5xx or a 429 — ``oauth_flow`` keeps a token endpoint that
    merely could not answer from reading as a refusal — so catching it is the
    whole "needs login" test.
    """

    def __init__(self, server: str) -> None:
        """Name the server that wants a login.

        Args:
            server: Name of the server.
        """
        super().__init__(f"mcp server {server} needs login")
        self.server = server


class LoginError(Exception):
    """A login attempt that cannot finish; the message is for the owner."""


@dataclass(frozen=True)
class LoginResult:
    """How a login ended: whether it worked, and the text for the owner."""

    ok: bool
    message: str


@dataclass
class PendingFlow:
    """An authorization link the owner has been sent and not yet answered.

    ``future`` is what the SDK's callback step awaits: resolved with
    ``(code, state)`` when the owner's address arrives, or failed with the
    reason the link is dead.
    """

    server: str
    state: str
    created_at: float
    future: asyncio.Future[tuple[str, str | None]]


@dataclass
class LoginAttempt:
    """One ``/login``: where to answer, whether the link went out, how it ended.

    ``link`` resolves when the link went out; ``done`` when the login ended.
    """

    server: str
    surface: Surface
    link: asyncio.Future[None]
    done: asyncio.Future[LoginResult]
    connected: bool = False

    def finish(self, result: LoginResult) -> None:
        """End the login with ``result``; a later call changes nothing.

        Args:
            result: The outcome to report.
        """
        if not self.done.done():
            self.done.set_result(result)


@dataclass
class ServerAuth:
    """What the broker knows about one ``auth: oauth`` server."""

    config: ServerConfig
    state: AuthState = "connecting"
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # a login was asked for
    dropped: asyncio.Event = field(default_factory=asyncio.Event)  # logout
    attempt: LoginAttempt | None = None
    flow: PendingFlow | None = None
    #: Bumped by logout. A session built before it may no longer write tokens.
    generation: int = 0

    def reject_flow(self, reason: str) -> None:
        """End the open link: whoever waits on its answer gets ``reason``."""
        flow, self.flow = self.flow, None
        if flow is not None and not flow.future.done():
            flow.future.set_exception(LoginError(reason))


def leaf(exc: BaseException) -> BaseException:
    """Return the first real error inside (possibly nested) exception groups.

    Args:
        exc: An exception, or a group of them.

    Returns:
        The first non-group exception found.
    """
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def find_needs_auth(exc: BaseException) -> bool:
    """Return whether ``NeedsAuth`` is ``exc`` or anywhere inside its groups.

    The SDK's task groups wrap what a request raised.

    Args:
        exc: An exception, or a group of them.

    Returns:
        True when a ``NeedsAuth`` is found.
    """
    if isinstance(exc, BaseExceptionGroup):
        return any(find_needs_auth(inner) for inner in exc.exceptions)
    return isinstance(exc, NeedsAuth)
