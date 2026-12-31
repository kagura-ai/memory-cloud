"""Gate of listed, not enabled public host names (#3355).

``HOST_PROFILES`` lists additional host names of the deployment
(``config/host_profiles.py``). An entry is enabled only outside production
(``HOST_PROFILES_ALLOW_ENABLED``, ``config/settings.py``). A request for a host
of an entry that is not enabled must never be handled as a request for the
default host: no session, no discovery document, no MCP transport, no
custom-domain lookup.

``HostProfileGate`` is a pure ASGI middleware. ``register_host_profile_gate``
adds it to the application only while the parsed setting lists a host, after
every other middleware, so that it wraps them all
(``PublicMcpDomainHostGuard`` included). With the setting empty nothing is
registered and the middleware stack is the one without this module.

Per ``http`` / ``websocket`` scope:

1. More than one ``Host`` header: 400 (a websocket is closed, 1008).
2. The ``Host`` header names a listed, not enabled host (compared in the form
   ``utils.public_hostname.host_from_header`` gives: lower case, no port, no
   trailing dot): a websocket is closed before it is accepted (1008); every
   other request, whatever its path and method, gets one constant ``404``
   with the JSON body of the custom-domain refusal and
   ``Cache-Control: no-store``. No cookie, CORS header or redirect is sent.
3. Anything else (another host, no ``Host`` header): the inner application,
   scope untouched.

Only the raw ``Host`` header is read, never a forwarded header: the reverse
proxy has to pass the client's ``Host`` through unchanged. The gate opens no
database session and no Redis connection, reads no setting per request and
writes no log line.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.types import ASGIApp, Receive, Scope, Send

from config.host_profiles import not_enabled_hosts
from mcp_server.public.transport import NOT_PUBLISHED_BODY
from mcp_server.transport import _send_json_error
from utils.public_hostname import host_from_header

if TYPE_CHECKING:
    from fastapi import FastAPI

    from config.settings import Settings

_WS_POLICY_VIOLATION = 1008


def _no_store() -> list[list[bytes]]:
    return [[b"cache-control", b"no-store"]]


class HostProfileGate:
    """Answer a request for a listed, not enabled host with a constant 404."""

    def __init__(self, app: ASGIApp, hosts: frozenset[str]) -> None:
        """Wrap ``app``.

        Args:
            app: The application.
            hosts: The listed, not enabled host names in their normal form
                (``config.host_profiles.not_enabled_hosts``). Empty: every
                scope goes to ``app`` and no header is read.
        """
        self.app = app
        self._hosts = hosts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind not in ("http", "websocket") or not self._hosts:
            await self.app(scope, receive, send)
            return

        hosts = [value for name, value in scope["headers"] if name.lower() == b"host"]
        if len(hosts) > 1:
            await self._refuse(kind, send, bad_request=True)
            return
        if not hosts or host_from_header(hosts[0]) not in self._hosts:
            await self.app(scope, receive, send)
            return
        await self._refuse(kind, send, bad_request=False)

    @staticmethod
    async def _refuse(kind: str, send: Send, *, bad_request: bool) -> None:
        if kind == "websocket":
            await send({"type": "websocket.close", "code": _WS_POLICY_VIOLATION})
            return
        if bad_request:
            await _send_json_error(send, 400, {"error": "bad_request"}, _no_store())
            return
        await _send_json_error(send, 404, NOT_PUBLISHED_BODY, _no_store())


def register_host_profile_gate(app: FastAPI, settings: Settings) -> bool:
    """Add the gate to ``app`` when ``HOST_PROFILES`` lists a not enabled host.

    Call it after every other ``add_middleware``: the middleware added last
    runs outermost. With the setting empty nothing is added.

    Args:
        app: The application.
        settings: The loaded settings.

    Returns:
        Whether the gate was added.
    """
    hosts = not_enabled_hosts(settings.host_profile_list)
    if not hosts:
        return False
    app.add_middleware(HostProfileGate, hosts=hosts)
    return True
