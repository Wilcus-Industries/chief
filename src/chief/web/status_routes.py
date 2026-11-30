"""Read-only status routes for the statusbar: monitors, and the boot check.

``/posture`` is the web half of the boot check (#286) — automatic login is
documented to break silently after an OS update, so the owner must be able to
see chief's session state rather than notice its absence. Split out of
``app.py`` to keep that file under the length cap (#261 precedent).
"""

import asyncio
import getpass
import os
import sys
from collections.abc import Callable

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.routing import Route

from chief.install.posture import read_posture
from chief.monitors.service import MonitorService

Unauthorized = Callable[[], Response]


def build_status_routes(
    monitors: MonitorService,
    is_authed: Callable[[Request], bool],
    unauthorized: Unauthorized,
) -> list[Route]:
    """Build the read-only ``/monitors`` and ``/posture`` routes.

    Args:
        monitors: Source of the monitor list.
        is_authed: Whether a request carries a valid session.
        unauthorized: Builds the response for an unauthenticated request.

    Returns:
        The two status routes.
    """

    async def monitor_list(request: Request) -> Response:
        if not is_authed(request):
            return unauthorized()
        rows = await monitors.list_monitors()
        if not rows:
            return PlainTextResponse("none")
        return PlainTextResponse("; ".join(f"#{r.id} {r.description}" for r in rows))

    async def posture(request: Request) -> Response:
        if not is_authed(request):
            return unauthorized()
        platform = "darwin" if sys.platform == "darwin" else "linux"
        # getpass, not os.getlogin(): a daemon has no controlling terminal.
        # Off the loop: three subprocesses, one of them `fdesetup status`, and
        # the statusbar polls this every 10s per open tab.
        state = await asyncio.to_thread(
            read_posture, platform=platform, user=getpass.getuser(), uid=os.getuid()
        )
        return PlainTextResponse(state.summary())

    return [
        Route("/monitors", monitor_list),
        Route("/posture", posture),
    ]
