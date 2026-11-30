"""Web auth: restart-stable session token, rotation, persisted secret (#188)."""

from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.routing import Route

from chief.audit import AuditLog
from chief.mcpclient.oauth import OAuthBroker
from chief.mcpclient.oauth_types import CALLBACK_PATH, Surface
from chief.web.auth import COOKIE_NAME, Auth, load_or_create_secret
from tests.web.test_web import build_app


def request_with_cookie(value: str) -> Request:
    headers = Headers({"cookie": f"{COOKIE_NAME}={value}"})
    return Request({"type": "http", "headers": headers.raw})


def test_token_is_stable_across_instances_with_same_secret() -> None:
    # Two Auth instances = two daemon boots; same secret + password → same
    # token, so an already-logged-in browser stays authed after a restart.
    first = Auth("hunter2", "server-secret")
    second = Auth("hunter2", "server-secret")
    assert first.cookie_value() == second.cookie_value()
    assert second.is_authed(request_with_cookie(first.cookie_value()))


def test_token_changes_when_password_changes() -> None:
    old = Auth("hunter2", "server-secret")
    new = Auth("hunter3", "server-secret")
    assert old.cookie_value() != new.cookie_value()
    assert not new.is_authed(request_with_cookie(old.cookie_value()))


def test_rotating_secret_logs_everyone_out() -> None:
    old = Auth("hunter2", "secret-a")
    rotated = Auth("hunter2", "secret-b")
    assert not rotated.is_authed(request_with_cookie(old.cookie_value()))


def test_no_password_never_authes() -> None:
    auth = Auth("", "server-secret")
    assert not auth.enabled
    assert auth.cookie_value() == ""
    assert not auth.is_authed(request_with_cookie(""))


def test_load_or_create_secret_persists_and_reuses(tmp_path: Path) -> None:
    path = tmp_path / "secrets" / "web_session_secret"
    created = load_or_create_secret(path)
    assert path.read_text() == created
    assert load_or_create_secret(path) == created
    assert path.stat().st_mode & 0o777 == 0o600


# The only routes a browser without a session may reach. Everything else the
# app registers must answer the plain 401 — a new route is guarded by default.
OPEN_ROUTES = {
    ("/", "GET"),
    ("/login", "POST"),
    ("/app.css", "GET"),
    ("/app.js", "GET"),
    (CALLBACK_PATH, "GET"),
}


async def test_every_route_but_the_open_ones_refuses_without_a_session(
    engine: AsyncEngine, tmp_path: Path
) -> None:
    async def send(surface: Surface, text: str) -> None:
        raise AssertionError("unexpected send")

    broker = OAuthBroker(
        send=send,
        audit=AuditLog(tmp_path / "audit.jsonl"),
        notice_to=("web", "web:main"),
        redirect_uri="http://127.0.0.1:8130" + CALLBACK_PATH,
        token_dir=tmp_path / "tokens",
        notified_path=tmp_path / "notified.json",
    )
    app, (client, *_) = build_app(engine, broker)
    # Only plain routes, so the walk below cannot skip a mounted sub-app.
    assert all(isinstance(route, Route) for route in app.routes)
    registered = {
        (route.path, method)
        for route in app.routes
        if isinstance(route, Route)
        for method in route.methods or ()
        if method != "HEAD"
    }
    assert OPEN_ROUTES <= registered
    for path, method in sorted(registered - OPEN_ROUTES):
        response = await client.request(method, path)
        assert (response.status_code, response.text) == (401, "unauthorized"), path
        assert response.headers["content-type"] == "text/plain; charset=utf-8"
