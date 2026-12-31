"""The host profile on a session record, at the store (#3374).

A record of the default profile is the record it always was; another profile
is one more key on the envelope. A read, a renewal and an account write that
name a profile are refused on a record of another one, before anything is
renewed or written.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

import pytest

from auth.session import SessionManager, is_container
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    OTHER,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _is_renewed,
    _renewing_read,
)
from tests.auth._host_profiles import LISTED, recording_store, use_profiles

NOW = datetime(2026, 1, 2, 3, 4, 5)
STAMP = "2026-01-02T03:04:05"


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


def _container(recorder: RecordingRedis, sid: str) -> dict[str, Any]:
    return json.loads(_stored(recorder, sid))


def _open(store, profile: str | None = None, *, accounts: int = 1) -> str:
    """An aged session of ``GATED`` (and ``OTHER``, not active) under ``profile``."""
    manager, recorder = store
    extra = {} if profile is None else {"host_profile": profile}
    if accounts == 1:
        sid = manager.create_session(GATED, amr="pwd", **extra)
    else:
        sid = manager.create_session(OTHER, amr="oauth", **extra)
        assert manager.add_account(sid, GATED, amr="pwd")
    _age(recorder, sid)
    return sid


def _write(recorder: RecordingRedis, sid: str, record: dict[str, Any]) -> str:
    recorder.fake.setex(f"session:{sid}", AGED_TTL, json.dumps(record))
    recorder.commands.clear()
    return sid


def _by_hand(recorder: RecordingRedis, **extra: Any) -> str:
    record = {"v": 2, "accounts": {"u-gated": dict(GATED)}, "active": "u-gated", **extra}
    return _write(recorder, "by-hand", record)


# --- the record -------------------------------------------------------------------


def _todays_record() -> dict[str, Any]:
    return {
        "v": 2,
        "accounts": {
            "u-gated": {
                "sub": "u-gated",
                "user_id": "u-gated",
                "email": "gated@example.test",
                "name": "Gated",
                "role": "user",
                "amr": "pwd",
            }
        },
        "active": "u-gated",
        "created_at": STAMP,
        "last_accessed": STAMP,
        "signed_in_at": {"u-gated": STAMP},
        "proven_at": {},
    }


@pytest.mark.parametrize("extra", [{}, {"host_profile": None}, {"host_profile": "default"}])
def test_the_default_profile_stores_todays_record(store, frozen, extra):
    manager, recorder = store
    sid = manager.create_session(GATED, amr="pwd", **extra)
    assert _stored(recorder, sid) == json.dumps(_todays_record())


def test_another_profile_is_the_last_envelope_key(store, frozen):
    manager, recorder = store
    sid = manager.create_session(GATED, amr="pwd", host_profile="second")
    assert _stored(recorder, sid) == json.dumps({**_todays_record(), "host_profile": "second"})
    assert "host_profile" not in _container(recorder, sid)["accounts"]["u-gated"]
    flat = manager.get_session(sid)
    assert flat is not None and flat["user_id"] == "u-gated"
    assert "host_profile" not in flat


@pytest.mark.parametrize("profile", ["", 7])
def test_an_invalid_profile_is_refused_before_any_write(store, profile):
    manager, recorder = store
    with pytest.raises(ValueError, match="Invalid host profile id"):
        manager.create_session(GATED, amr="pwd", host_profile=profile)
    assert recorder.commands == []


# --- reads ------------------------------------------------------------------------


@pytest.mark.parametrize("update_access", [True, False])
@pytest.mark.parametrize("expected", [None, "default", "second", "third"])
@pytest.mark.parametrize("profile", [None, "second"])
def test_read_matrix(store, profile, expected, update_access):
    manager, _recorder = store
    sid = _open(store, profile)
    session = manager.get_session(sid, update_access=update_access, expected_profile=expected)
    if expected is None or expected == (profile or "default"):
        assert session is not None and session["user_id"] == "u-gated"
    else:
        assert session is None


@pytest.mark.parametrize("update_access", [True, False])
def test_a_mismatch_reads_once_and_changes_nothing(store, update_access):
    manager, recorder = store
    sid = _open(store, "second")
    before = _stored(recorder, sid)
    assert manager.get_session(sid, update_access, expected_profile="default") is None
    assert recorder.commands == [("get", f"session:{sid}")]
    assert _stored(recorder, sid) == before
    assert not _is_renewed(recorder, sid)


def test_renewal_compares_again(store):
    manager, recorder = store
    sid = _open(store, "second")
    assert manager.renew_session(sid, expected_profile="default") is False
    assert recorder.commands == [("get", f"session:{sid}")]
    assert not _is_renewed(recorder, sid)

    recorder.commands.clear()
    assert manager.renew_session(sid, expected_profile="second") is True
    assert recorder.commands == _renewing_read(sid)
    assert _is_renewed(recorder, sid)


def test_a_container_without_the_field_is_the_default_profile(store):
    manager, recorder = store
    sid = _by_hand(recorder)
    before = _stored(recorder, sid)
    assert manager.get_session(sid, expected_profile="second") is None
    assert recorder.fake.ttl(f"session:{sid}") <= AGED_TTL
    assert manager.get_session(sid, expected_profile="default") is not None
    assert recorder.fake.ttl(f"session:{sid}") > AGED_TTL
    assert _stored(recorder, sid) == before


def test_a_flat_record_is_the_default_profile(store):
    manager, recorder = store
    sid = _write(recorder, "flat-1", dict(GATED))
    flat = _stored(recorder, sid)
    assert manager.get_session(sid, expected_profile="second") is None
    assert _stored(recorder, sid) == flat
    assert recorder.fake.ttl(f"session:{sid}") <= AGED_TTL

    assert manager.get_session(sid, expected_profile="default") is not None
    container = _container(recorder, sid)
    assert is_container(container) and "host_profile" not in container


@pytest.mark.parametrize("value", ["", 7, ["second"]])
def test_an_unreadable_stored_value_matches_no_profile(store, value):
    manager, recorder = store
    sid = _by_hand(recorder, host_profile=value)
    assert manager.get_session(sid, expected_profile="default") is None
    assert manager.get_session(sid, expected_profile="second") is None
    assert manager.get_session(sid) is not None


def test_a_stored_null_is_the_default_profile(store):
    manager, recorder = store
    sid = _by_hand(recorder, host_profile=None)
    assert manager.get_session(sid, expected_profile="second") is None
    assert manager.get_session(sid, expected_profile="default") is not None


# --- account writes ---------------------------------------------------------------


def test_add_account_is_refused_from_another_profile(store):
    manager, recorder = store
    sid = _open(store, "second")
    before = _stored(recorder, sid)
    assert manager.add_account(sid, OTHER, amr="oauth", expected_profile="default") is False
    assert _stored(recorder, sid) == before
    assert not _is_renewed(recorder, sid)

    assert manager.add_account(sid, OTHER, amr="oauth", expected_profile="second") is True
    container = _container(recorder, sid)
    assert set(container["accounts"]) == {"u-gated", "u-other"}
    assert container["host_profile"] == "second"


def test_switch_account_is_refused_from_another_profile(store):
    manager, recorder = store
    sid = _open(store, "second", accounts=2)
    before = _stored(recorder, sid)
    assert manager.switch_account(sid, "u-other", expected_profile="default") is False
    assert _stored(recorder, sid) == before
    assert _container(recorder, sid)["active"] == "u-gated"
    assert not _is_renewed(recorder, sid)

    assert manager.switch_account(sid, "u-other", expected_profile="second") is True
    assert _container(recorder, sid)["active"] == "u-other"


def test_account_writes_add_no_key_to_a_default_record(store):
    manager, recorder = store
    sid = _open(store)
    assert manager.add_account(sid, OTHER, amr="oauth", expected_profile="default")
    assert manager.switch_account(sid, "u-gated", expected_profile="default")
    assert "host_profile" not in _container(recorder, sid)


def test_update_session_cannot_write_the_profile(store):
    manager, recorder = store
    sid = _open(store, "second")
    assert manager.update_session(sid, {"host_profile": "default", "name": "x"}) is True
    container = _container(recorder, sid)
    assert container["host_profile"] == "second"
    assert container["accounts"]["u-gated"]["name"] == "x"

    sid = _open(store)
    assert manager.update_session(sid, {"host_profile": "second"}) is True
    container = _container(recorder, sid)
    assert "host_profile" not in container
    assert "host_profile" not in container["accounts"]["u-gated"]


def test_other_container_writes_keep_the_profile(store):
    manager, recorder = store
    sid = _open(store, "second", accounts=2)
    assert manager.mark_second_factor(sid, "u-gated")
    assert _container(recorder, sid)["host_profile"] == "second"
    assert manager.remove_account(sid, "u-other")
    container = _container(recorder, sid)
    assert container["host_profile"] == "second"
    assert set(container["accounts"]) == {"u-gated"}


# --- sign-out (#3402) ------------------------------------------------------------


def _delete_commands(sid: str) -> list[tuple[str, str]]:
    key = f"session:{sid}"
    return [("get", key), ("delete", key), ("srem", "user_sessions:u-gated")]


def test_delete_without_a_profile_ends_a_session_of_any_profile(store):
    manager, recorder = store
    sid = _open(store, "second")
    assert manager.delete_session(sid)
    assert recorder.commands == _delete_commands(sid)
    assert recorder.fake.get(f"session:{sid}") is None


@pytest.mark.parametrize(
    ("record", "expected"), [("second", "second"), ("none", "default"), ("flat", "default")]
)
def test_delete_ends_a_session_of_the_expected_profile(store, record, expected):
    manager, recorder = store
    if record == "flat":
        sid = _write(recorder, "flat-1", dict(GATED))
    else:
        sid = _open(store, None if record == "none" else record)
    assert manager.delete_session(sid, expected_profile=expected)
    assert recorder.commands == _delete_commands(sid)
    assert recorder.fake.get(f"session:{sid}") is None


@pytest.mark.parametrize(
    ("record", "expected"), [("second", "default"), (None, "second"), ("second", "third")]
)
def test_delete_keeps_a_session_of_another_profile(store, caplog, record, expected):
    manager, recorder = store
    sid = _open(store, record, accounts=2)
    before = _stored(recorder, sid)
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="auth.session"):
        assert manager.delete_session(sid, expected_profile=expected) is False

    assert recorder.commands == [("get", f"session:{sid}")]
    assert _stored(recorder, sid) == before
    assert not _is_renewed(recorder, sid)
    for account in ("u-gated", "u-other"):
        assert recorder.fake.sismember(f"user_sessions:{account}", sid)
    (line,) = [r for r in caplog.records if r.name == "auth.session"]
    assert line.levelname == "WARNING"
    assert sid[:10] in line.getMessage() and sid[:11] not in line.getMessage()


def test_delete_fails_closed_on_a_profile_that_is_not_a_string(store):
    manager, recorder = store
    sid = _by_hand(recorder, host_profile=5)
    assert manager.delete_session(sid, expected_profile="default") is False
    assert recorder.commands == [("get", f"session:{sid}")]
    assert _container(recorder, sid)["host_profile"] == 5


@pytest.mark.parametrize("value", ["not json", "[1]", "7"])
def test_delete_with_a_profile_still_removes_what_is_not_a_record(store, value):
    manager, recorder = store
    commands = []
    for named in ({}, {"expected_profile": "default"}, {"expected_profile": "second"}):
        recorder.fake.setex("session:broken-1", AGED_TTL, value)
        recorder.commands.clear()
        assert manager.delete_session("broken-1", **named)
        assert recorder.fake.get("session:broken-1") is None
        commands.append(list(recorder.commands))
    assert commands == [[("get", "session:broken-1"), ("delete", "session:broken-1")]] * 3


def test_delete_with_a_profile_of_a_missing_record_issues_todays_commands(store):
    manager, recorder = store
    assert manager.delete_session("nope", expected_profile="second") is False
    assert recorder.commands == [("get", "session:nope"), ("delete", "session:nope")]


def test_a_listed_entry_changes_nothing_for_delete(monkeypatch, store):
    manager, recorder = store
    use_profiles(monkeypatch, LISTED)
    compared, plain = _open(store), _open(store)
    recorder.commands.clear()
    assert manager.delete_session(compared, expected_profile="default")
    assert recorder.commands == _delete_commands(compared)
    recorder.commands.clear()
    assert manager.delete_session(plain)
    assert recorder.commands == _delete_commands(plain)
