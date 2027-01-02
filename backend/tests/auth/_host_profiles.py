"""Test helpers for the host profile of a request and of a session (#3374).

The settings parser refuses ``enabled: true`` by default. The tests build the
``HostProfile`` dataclass directly and replace the resolver's reader
(``auth.host_profile._profiles``), so they need none of the settings an enabled
entry depends on. Only the tests of that condition go through the settings
(``tests/config/_host_profile_switch.py``, #3421).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from auth.session import SessionManager
from config.host_profile_google import ProfileGoogleClient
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


#: The Google clients of two of them; made-up values.
SECOND_GOOGLE = ProfileGoogleClient("second", "second-client-id", "second-client-secret")
THIRD_GOOGLE = ProfileGoogleClient("third", "third-client-id", "third-client-secret")


def use_google_clients(monkeypatch, *clients: ProfileGoogleClient) -> None:
    """Make the additional profiles have exactly ``clients``."""
    monkeypatch.setattr("auth.profile_google._clients", lambda: tuple(clients))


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


class AccessRecorder:
    """Stands in for the reader the grant module asks (see ``use_access``)."""

    def __init__(
        self,
        outcomes: Mapping[tuple[str | None, str], str | Sequence[str]],
        default: str,
        log: list[Any],
    ) -> None:
        self._outcomes = {
            key: [value] if isinstance(value, str) else list(value)
            for key, value in outcomes.items()
        }
        self._default = default
        #: ``(account, profile)`` of every decision, in order.
        self.calls: list[tuple[str | None, str]] = []
        #: The ``db`` each decision was given (None: a session of its own).
        self.sessions: list[Any] = []
        #: ``("access", account, profile)`` per decision; the list ``use_access``
        #: was given, so the entries interleave with what the test's fakes append.
        self.log = log

    async def __call__(self, user_id: str | None, host_profile: str, *, db: Any = None) -> str:
        self.calls.append((user_id, host_profile))
        self.sessions.append(db)
        self.log.append(("access", user_id, host_profile))
        queued = self._outcomes.get((user_id, host_profile))
        if queued is None:
            return self._default
        # One outcome per call; the last one repeats.
        return queued.pop(0) if len(queued) > 1 else queued[0]

    def count(self, user_id: str | None, host_profile: str) -> int:
        return self.calls.count((user_id, host_profile))


def use_access(
    monkeypatch,
    outcomes: Mapping[tuple[str | None, str], str | Sequence[str]] | None = None,
    default: str = "refuse",
    *,
    log: list[Any] | None = None,
) -> AccessRecorder:
    """Answer every access decision from ``outcomes``; no settings, no database.

    Replaces ``auth.session_grant.host_profile_access``, the one name every
    decision goes through. ``outcomes`` maps ``(account id, profile id)`` to an
    outcome (``allow``, ``start``, ``refuse``, ``unavailable``) or to a
    sequence of them, taken one per decision with the last one repeating (an
    early and a late decision that differ). ``None`` as the account id is a
    new account. Anything not listed is ``default``: refused, so a decision
    the test did not expect shows.

    The recorder replaces the whole reader, also the rows the settings alone
    decide: configure the profiles with ``use_profiles`` as well when the code
    under test asks ``profile_access_in_force()`` or resolves the request.
    """
    recorder = AccessRecorder(outcomes or {}, default, [] if log is None else log)
    monkeypatch.setattr("auth.session_grant.host_profile_access", recorder)
    return recorder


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
