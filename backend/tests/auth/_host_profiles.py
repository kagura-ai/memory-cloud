"""Test helpers for the host profile of a request and of a session (#3374).

The settings parser refuses ``enabled: true``, so no deployment of this
release reaches the branches these tests exercise. The tests build the
``HostProfile`` dataclass directly and replace the resolver's reader
(``auth.host_profile._profiles``); the parser is not loosened.
"""

from __future__ import annotations

from typing import Any

from auth.session import SessionManager
from config.host_profiles import HostProfile
from tests.api.test_session_mfa_gate import RecordingRedis

SECOND = HostProfile(
    id="second",
    hosts=("second.example.org", "www.second.example.org"),
    base_url="https://second.example.org",
    enabled=True,
)
THIRD = HostProfile(
    id="third",
    hosts=("third.example.net",),
    base_url="https://third.example.net",
    enabled=True,
)
LISTED = HostProfile(
    id="listed",
    hosts=("listed.example.org",),
    base_url="https://listed.example.org",
    enabled=False,
)


def use_profiles(monkeypatch, *profiles: HostProfile) -> None:
    """Make the resolver see exactly ``profiles``."""
    monkeypatch.setattr("auth.host_profile._profiles", lambda: tuple(profiles))


def http_scope(*hosts: bytes, extra: list[tuple[bytes, bytes]] | None = None) -> dict[str, Any]:
    """A GET scope with one ``Host`` header per item of ``hosts``, then ``extra``."""
    return {
        "type": "http",
        "method": "GET",
        "path": "/",
        "headers": [*((b"host", host) for host in hosts), *(extra or [])],
    }


def recording_store(monkeypatch, ttl: int) -> tuple[SessionManager, RecordingRedis]:
    """A session store over a fakeredis client that records each command."""
    recording = RecordingRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: recording)
    )
    return SessionManager(redis_url="redis://fake:6379", session_ttl=ttl), recording


def no_access_read(monkeypatch) -> list[str]:
    """Make every read of the access rows fail, and say so.

    Returns the list the failing stand-ins append to: empty at the end of a
    test means the reader never opened a session and never ran its statement.
    (The reader answers a failed read as ``unavailable``, so the assertion on
    this list is what proves it, not the absence of an exception.)
    """
    entered: list[str] = []

    def _no_session() -> Any:
        entered.append("session")
        raise AssertionError("no database session expected")

    async def _no_rows(*_args: Any) -> dict[str, str]:
        entered.append("rows")
        raise AssertionError("no statement expected")

    monkeypatch.setattr("auth.host_profile_access._access_db", _no_session)
    monkeypatch.setattr("auth.host_profile_access._account_rows", _no_rows)
    return entered
