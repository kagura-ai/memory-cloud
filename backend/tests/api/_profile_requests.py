"""Requests and seams for tests of the sign-in routes and the host profile (#3389).

With a profile configured the resolver reads the ``Host`` header of a real
ASGI scope, so a fake request without one does not work; ``profile_request``
builds a real Starlette request. The access decision itself is replaced with
the helpers of ``tests/auth/_host_profiles.py``, never here.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException
from starlette.requests import Request

from services.sign_in_records import ANONYMOUS_ACTOR
from tests.auth._host_profiles import SECOND_GOOGLE, http_scope, use_google_clients
from utils.exceptions import MemoryCloudException

DEFAULT_HOST = b"app.example.com"
SECOND_HOST = b"second.example.org"


def profile_request(
    host: bytes = SECOND_HOST,
    *,
    cookies: dict[str, str] | None = None,
    method: str = "POST",
    path: str = "/",
) -> Request:
    """A request that came in on ``host``, with the given cookies."""
    extra = [(b"user-agent", b"pytest")]
    if cookies:
        header = "; ".join(f"{name}={value}" for name, value in cookies.items())
        extra.append((b"cookie", header.encode()))
    return Request(
        {
            **http_scope(host, extra=extra),
            "method": method,
            "path": path,
            "query_string": b"",
            "scheme": "https",
            "server": (host.decode(), 443),
            "client": ("203.0.113.7", 50000),
        }
    )


async def call_route(fn: Callable[..., Any], **kwargs: Any) -> Any:
    """Await a route function with the keywords its signature has; drop the others."""
    known = inspect.signature(fn).parameters
    return await fn(**{name: value for name, value in kwargs.items() if name in known})


def open_provider_surface(monkeypatch) -> None:
    """Offer every provider start on every host profile, as a later release may.

    Google on the additional profile ``second`` by a client of its own.
    """
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    monkeypatch.setattr("auth.profile_surfaces.provider_sign_in_offered", lambda _profile: True)


def in_index_order(commands: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """``commands`` with each run of session index writes sorted by its key.

    The store writes the index entries of a container's accounts from a set,
    so their order differs from one process to the next.
    """
    ordered: list[tuple[str, str]] = []
    run: list[tuple[str, str]] = []
    for command in commands:
        if command[1].startswith("user_sessions:") and command[0] in ("sadd", "expire"):
            run.append(command)
            continue
        ordered += sorted(run, key=lambda item: item[1])
        run = []
        ordered.append(command)
    return ordered + sorted(run, key=lambda item: item[1])


def raised(exc: HTTPException | MemoryCloudException) -> tuple[Any, ...]:
    """What a refused route call answers: the type, status, code and message."""
    if isinstance(exc, HTTPException):
        return ("HTTPException", exc.status_code, exc.detail)
    return (type(exc).__name__, exc.status_code, exc.error_code, exc.message)


def record_rows(rows: list[Any]) -> list[tuple[str, str, str | None, bool]]:
    """Sign-in rows as ``(action, method, reason, names an account)``."""
    return [
        (
            row.action,
            row.user_metadata["method"],
            row.user_metadata.get("reason"),
            row.user_id != ANONYMOUS_ACTOR,
        )
        for row in rows
    ]
