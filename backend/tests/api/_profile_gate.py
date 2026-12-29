"""A probe behind ``SessionMiddleware`` for the host profile access tests (#3390)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from fastapi import FastAPI, Request

from api.middleware.session import SessionMiddleware
from auth.session import SessionManager


def probe_app(
    manager: SessionManager, routes: Iterable[tuple[str, str]] = ()
) -> tuple[FastAPI, list[dict[str, Any]]]:
    """``SessionMiddleware`` over ``manager`` and one probe, at ``GET /probe`` and at
    every ``(method, path)`` of ``routes``.

    Returns the app and the list the probe appends to, one dict per request:
    ``user`` (the account id of ``request.state.user``, or ``"unset"``),
    ``user_id`` (``request.state.user_id`` or None), ``mfa_gate`` and
    ``profile_gate`` (the value or ``"unset"``) and ``mfa_check`` (whether it is set).
    """
    seen: list[dict[str, Any]] = []
    app = FastAPI()

    async def _probe(request: Request) -> dict[str, Any]:
        user = getattr(request.state, "user", "unset")
        seen.append(
            {
                "user": user["user_id"] if isinstance(user, dict) else user,
                "user_id": getattr(request.state, "user_id", None),
                "mfa_gate": getattr(request.state, "mfa_gate", "unset"),
                "mfa_check": hasattr(request.state, "mfa_check"),
                "profile_gate": getattr(request.state, "profile_gate", "unset"),
            }
        )
        return {}

    for method, path in [("GET", "/probe"), *routes]:
        app.add_api_route(path, _probe, methods=[method])
    app.add_middleware(SessionMiddleware, session_manager=manager)
    return app, seen
