"""The grant a web session is written under (#3379).

``auth.session_grant.decide_session_grant`` issues it, always, and reads
nothing. ``SessionManager.create_session`` and ``add_account`` compare it with
what they are about to write: a grant for another account or another host
profile is an error before any Redis command, and a grant that matches changes
neither the stored record nor the commands. Which code passes a grant is pinned
by ``test_session_store_ratchet.py``.
"""

from __future__ import annotations

import ast
import dataclasses
import json
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from auth import session_grant as grant_module
from auth.session import SessionManager
from auth.session_grant import SessionGrant, decide_session_grant
from tests.api.test_session_mfa_gate import (
    GATED,
    OTHER,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _is_renewed,
)
from tests.auth._host_profiles import SECOND, recording_store, use_profiles

NOW = datetime(2026, 1, 2, 3, 4, 5)

GRANTED = decide_session_grant("u-gated", host_profile="default")
FOR_OTHER = decide_session_grant("u-other", host_profile="default")
FOR_SECOND = decide_session_grant("u-gated", host_profile="second")


@pytest.fixture
def store(monkeypatch) -> tuple[SessionManager, RecordingRedis]:
    return recording_store(monkeypatch, RENEWAL_TTL)


@pytest.fixture
def frozen(monkeypatch) -> None:
    monkeypatch.setattr("auth.session.utcnow", lambda: NOW)


def _stored(recorder: RecordingRedis, sid: str) -> str:
    value = recorder.fake.get(f"session:{sid}")
    assert isinstance(value, str)
    return value


def _commands(recorder: RecordingRedis, sid: str) -> list[tuple[str, str]]:
    return [(name, key.replace(sid, "<sid>")) for name, key in recorder.commands]


def _open(store, identity: dict[str, Any], profile: str | None = None) -> str:
    """An aged session of ``identity`` under ``profile``."""
    manager, recorder = store
    sid = manager.create_session(identity, amr="oauth", host_profile=profile)
    _age(recorder, sid)
    return sid


# --- the decision -----------------------------------------------------------------


def test_the_grant_names_the_account_and_the_profile():
    grant = decide_session_grant("u-1", host_profile="default")
    assert grant == SessionGrant("u-1", "default")
    assert (grant.user_id, grant.host_profile) == ("u-1", "default")
    with pytest.raises(dataclasses.FrozenInstanceError):
        grant.user_id = "u-2"  # type: ignore[misc]


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("profile", ["default", "second"])
def test_every_session_is_granted(monkeypatch, profile, enabled):
    if enabled:
        use_profiles(monkeypatch, SECOND)
    assert decide_session_grant("u-1", host_profile=profile) == SessionGrant("u-1", profile)


def test_the_decision_reads_nothing(monkeypatch):
    monkeypatch.setenv("HOST_PROFILES", "not json")
    assert decide_session_grant("u-1", host_profile="default") == SessionGrant("u-1", "default")

    tree = ast.parse(Path(grant_module.__file__).read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add(node.module or "")
    assert imported == {"__future__", "dataclasses"}


# --- create_session ---------------------------------------------------------------


@pytest.mark.parametrize("profile", [None, "default", "second"])
def test_a_grant_does_not_change_the_record(store, frozen, profile):
    manager, recorder = store
    plain = manager.create_session(GATED, amr="pwd", host_profile=profile)
    plain_commands = _commands(recorder, plain)
    recorder.commands.clear()

    granted = manager.create_session(
        GATED,
        amr="pwd",
        host_profile=profile,
        grant=decide_session_grant("u-gated", host_profile=profile or "default"),
    )

    assert plain_commands != []
    assert _commands(recorder, granted) == plain_commands
    stored = _stored(recorder, granted)
    assert stored == _stored(recorder, plain)
    record = json.loads(stored)
    assert not any("grant" in key for key in [*record, *record["accounts"]["u-gated"]])


def test_a_grant_for_another_account_is_refused_before_any_write(store):
    manager, recorder = store
    with pytest.raises(ValueError, match="does not match"):
        manager.create_session(GATED, amr="pwd", host_profile="default", grant=FOR_OTHER)
    assert recorder.commands == []


@pytest.mark.parametrize(
    ("granted", "profile"),
    [("second", None), ("second", "default"), ("default", "second"), ("third", "second")],
)
def test_a_grant_for_another_profile_is_refused_before_any_write(store, granted, profile):
    manager, recorder = store
    grant = decide_session_grant("u-gated", host_profile=granted)
    with pytest.raises(ValueError, match="does not match"):
        manager.create_session(GATED, amr="pwd", host_profile=profile, grant=grant)
    assert recorder.commands == []


def test_the_default_profile_named_or_not_matches(store):
    manager, recorder = store
    sid = manager.create_session(GATED, amr="pwd", host_profile=None, grant=GRANTED)
    assert json.loads(_stored(recorder, sid))["active"] == "u-gated"


@pytest.mark.parametrize("grant", [FOR_OTHER, FOR_SECOND], ids=["account", "profile"])
def test_the_refusal_names_nothing(store, grant):
    manager, _recorder = store
    messages = []
    with pytest.raises(ValueError) as created:
        manager.create_session(GATED, amr="pwd", host_profile="default", grant=grant)
    messages.append(str(created.value))
    with pytest.raises(ValueError) as added:
        manager.add_account("sid", GATED, amr="pwd", expected_profile="default", grant=grant)
    messages.append(str(added.value))
    for message in messages:
        for name in ("u-gated", "u-other", "second", "default"):
            assert name not in message


# --- add_account ------------------------------------------------------------------


def test_add_account_with_a_grant_writes_what_it_wrote_before(store, frozen):
    manager, recorder = store
    stored = []
    for extra in ({}, {"grant": GRANTED}):
        sid = _open(store, OTHER)
        assert manager.add_account(sid, GATED, amr="pwd", expected_profile="default", **extra)
        stored.append((_stored(recorder, sid), sorted(_commands(recorder, sid))))
    assert stored[0] == stored[1]
    assert "grant" not in stored[0][0]


@pytest.mark.parametrize(
    "grant", [FOR_OTHER, FOR_SECOND], ids=["another_account", "another_profile"]
)
def test_add_account_refuses_a_grant_for_something_else(store, grant):
    """Nothing is read, written or renewed."""
    manager, recorder = store
    sid = _open(store, GATED)
    before = _stored(recorder, sid)
    with pytest.raises(ValueError, match="does not match"):
        manager.add_account(sid, GATED, amr="pwd", expected_profile="default", grant=grant)
    assert recorder.commands == []
    assert _stored(recorder, sid) == before
    assert not _is_renewed(recorder, sid)


def test_add_account_without_an_expected_profile_compares_no_profile(store):
    manager, _recorder = store
    sid = _open(store, OTHER)
    assert manager.add_account(sid, GATED, amr="pwd", grant=FOR_SECOND) is True
    with pytest.raises(ValueError, match="does not match"):
        manager.add_account(sid, GATED, amr="pwd", grant=FOR_OTHER)


def test_an_identity_without_an_id_is_still_false(store):
    manager, recorder = store
    sid = _open(store, OTHER)
    assert manager.add_account(sid, {"email": "x@example.test"}, grant=GRANTED) is False
    assert recorder.commands == []


def test_a_record_of_another_profile_is_still_refused_with_a_matching_grant(store):
    manager, recorder = store
    sid = _open(store, OTHER, "second")
    before = _stored(recorder, sid)
    extra: dict[str, Any]
    for extra in ({}, {"grant": GRANTED}):
        added = manager.add_account(sid, GATED, amr="pwd", expected_profile="default", **extra)
        assert added is False
    assert _stored(recorder, sid) == before
