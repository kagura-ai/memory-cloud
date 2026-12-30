"""What the session sweep and the password session write do today (#3388).

Written before the session grant became a decision that can refuse and before
the sweep could be limited to one host profile, and not edited since: with no
host profile configured both send the Redis commands pinned here, write the
record pinned here, and read nothing to decide.
"""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

import pytest
import structlog

from api.routes import auth as auth_routes
from auth.session import SessionManager
from tests.api.test_session_mfa_gate import GATED, RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import no_access_read, recording_store

INDEX = "user_sessions:u-gated"
MARKER = "session_index:since"
# What every sweep sends before it reads a candidate (the index, then the
# marker and the scan of the window after the index was introduced).
SWEEP_PREFIX = [("smembers", INDEX), ("set", MARKER), ("get", MARKER), ("scan", 0)]


@pytest.fixture
def store(monkeypatch) -> tuple[SessionManager, RecordingRedis]:
    return recording_store(monkeypatch, RENEWAL_TTL)


def open_session(store, profile: str | None = None, identity: dict[str, Any] = GATED) -> str:
    """A session of ``identity`` under ``profile``; the recorded commands are cleared."""
    manager, recorder = store
    sid = manager.create_session(identity, amr="pwd", host_profile=profile)
    recorder.commands.clear()
    return sid


def sweep_commands(*sids: str, deleted: tuple[str, ...] | None = None) -> Counter:
    """The commands of one sweep of ``u-gated`` that reads ``sids`` (order of the reads free)."""
    gone = sids if deleted is None else deleted
    return Counter(
        [
            *SWEEP_PREFIX,
            *(("get", f"session:{sid}") for sid in sids),
            *(("delete", f"session:{sid}") for sid in gone),
            *(("srem", INDEX) for _ in gone),
        ]
    )


def sessions_left(recorder: RecordingRedis) -> set[str]:
    return {key.removeprefix("session:") for key in recorder.fake.keys("session:*")}


# --- the sweep ---------------------------------------------------------------------


def test_the_sweep_commands(store):
    manager, recorder = store
    first, second = open_session(store), open_session(store)
    assert manager.delete_user_sessions("u-gated") == 2
    assert Counter(recorder.commands) == sweep_commands(first, second)
    assert recorder.commands[:4] == SWEEP_PREFIX
    assert sessions_left(recorder) == set()
    assert recorder.fake.smembers(INDEX) == set()


def test_the_sweep_spares_the_excluded_session_unread(store):
    manager, recorder = store
    keep, other = open_session(store), open_session(store)
    assert manager.delete_user_sessions("u-gated", exclude_session_id=keep, strict=True) == 1
    assert Counter(recorder.commands) == sweep_commands(other)
    assert sessions_left(recorder) == {keep}


def test_the_sweep_takes_a_record_of_any_profile(store):
    """No profile is configured: a record that names one is swept like any other."""
    manager, recorder = store
    plain, named = open_session(store), open_session(store, "second")
    assert manager.delete_user_sessions("u-gated") == 2
    assert Counter(recorder.commands) == sweep_commands(plain, named)
    assert sessions_left(recorder) == set()


def test_a_sweep_with_nothing_to_delete_sends_no_transaction(store):
    manager, recorder = store
    assert manager.delete_user_sessions("u-gated") == 0
    assert recorder.commands == SWEEP_PREFIX


# --- the session write of the password family --------------------------------------


@pytest.mark.parametrize("amr", ["pwd", "pwd+mfa", "passkey"])
async def test_the_password_session_helper_writes_this_record(monkeypatch, store, amr):
    manager, recorder = store
    monkeypatch.setattr(auth_routes, "_session_manager", manager)
    entered = no_access_read(monkeypatch)

    with structlog.testing.capture_logs() as logs:
        sid = await auth_routes._create_password_session(
            "u-1", "a@example.test", "A", "user", amr=amr, host_profile="default"
        )

    assert recorder.commands == [
        ("setex", f"session:{sid}"),
        ("sadd", "user_sessions:u-1"),
        ("expire", "user_sessions:u-1"),
    ]
    record = json.loads(recorder.fake.get(f"session:{sid}"))
    assert sorted(record) == [
        "accounts",
        "active",
        "created_at",
        "last_accessed",
        "proven_at",
        "signed_in_at",
        "v",
    ]
    assert record["active"] == "u-1"
    assert record["accounts"]["u-1"] == {
        "sub": "u-1",
        "user_id": "u-1",
        "email": "a@example.test",
        "name": "A",
        "picture": None,
        "role": "user",
        "amr": amr,
    }
    assert entered == []
    assert logs == []
