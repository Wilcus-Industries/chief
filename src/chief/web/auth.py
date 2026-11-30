"""Owner-password auth for the web UI.

One password, one bearer cookie. The cookie is an HMAC of the password under a
server secret that is persisted across restarts, so a normal daemon restart
does NOT log the owner out (issue #188). The token rotates automatically when
the password changes, and rotating the persisted secret ("log out everywhere")
invalidates every session. Fail closed: no password, nobody logs in.
"""

import functools
import hashlib
import hmac
import secrets
from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

COOKIE_NAME = "chief_session"
SECRET_PATH = Path("secrets/web_session_secret")

Handler = Callable[[Request], Awaitable[Response]]


def load_or_create_secret(path: Path = SECRET_PATH) -> str:
    """Read the persisted session secret, minting and storing one if absent.

    Args:
        path: File holding the secret.

    Returns:
        The session secret.
    """
    if path.exists():
        return path.read_text().strip()
    secret = secrets.token_urlsafe(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(secret)
    path.chmod(0o600)
    return secret


class Auth:
    """Checks the owner password and a restart-stable session cookie."""

    def __init__(self, password: str, secret: str | None = None) -> None:
        """Derive the session token from the password and secret.

        Args:
            password: The owner password; empty disables login entirely.
            secret: Persisted server secret; a per-boot one is minted if None.
        """
        self._password = password
        # No persisted secret (e.g. in tests) → an ephemeral per-boot one.
        self._secret = secret if secret is not None else secrets.token_urlsafe(32)
        self._token = self._derive() if password else ""

    def _derive(self) -> str:
        return hmac.new(
            self._secret.encode(), self._password.encode(), hashlib.sha256
        ).hexdigest()

    @property
    def enabled(self) -> bool:
        """Report whether a password is configured; without one nobody logs in."""
        return bool(self._password)

    def check_password(self, attempt: str) -> bool:
        """Compare a login attempt to the owner password in constant time.

        Args:
            attempt: The password the caller submitted.

        Returns:
            True when login is enabled and the attempt matches.
        """
        return self.enabled and hmac.compare_digest(attempt, self._password)

    def cookie_value(self) -> str:
        """Return the session cookie value to set after a successful login."""
        return self._token

    def is_authed(self, request: Request) -> bool:
        """Check a request's session cookie against the current token.

        Args:
            request: The incoming request.

        Returns:
            True when login is enabled and the cookie matches.
        """
        cookie = request.cookies.get(COOKIE_NAME, "")
        return (
            self.enabled and bool(cookie) and hmac.compare_digest(cookie, self._token)
        )

    def guard(self, routes: list[Route]) -> list[Route]:
        """Rebuild routes so each answers a plain 401 without a valid session.

        Args:
            routes: The routes to put behind the owner login.

        Returns:
            The same routes, in order, with guarded endpoints.
        """
        return [
            Route(
                route.path,
                self._guarded(route.endpoint),
                methods=route.methods,
                name=route.name,
            )
            for route in routes
        ]

    def _guarded(self, handler: Handler) -> Handler:
        @functools.wraps(handler)
        async def guarded(request: Request) -> Response:
            if not self.is_authed(request):
                return PlainTextResponse("unauthorized", status_code=401)
            return await handler(request)

        return guarded
