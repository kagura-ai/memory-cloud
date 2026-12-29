"""The session sweep, by host profile (#3388).

``delete_user_sessions(..., host_profile=)`` ends the sessions of one host
profile while a profile is configured, with the commands of the sweep as it
was (``test_profile_access_pins.py``): the comparison uses the record the loop
reads anyway. With no profile configured the parameter changes nothing.
"""

from __future__ import annotations

import json
from collections import Counter

import pytest

from auth.session import SessionManager, SweepLeaseLostError
from tests.api.test_session_mfa_gate import GATED, OTHER, RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import LISTED, SECOND, THIRD, recording_store, use_profiles
from tests.auth.test_profile_access_pins import (
    INDEX,
    open_session,
    sessions_left,
    sweep_commands,
)


@pytest.fixture
def store(monkeypatch) -> tuple[SessionManager, RecordingRedis]:
    return recording_store(monkeypatch, RENEWAL_TTL)


# --- the parameter, with no profile configured -------------------------------------


@pytest.mark.parametrize("profile", ["default", "second", "gone"])
def test_no_profile_configured_the_parameter_changes_nothing(store, profile):
    manager, recorder = store
    plain, named = open_session(store), open_session(store, "second")
    assert manager.delete_user_sessions("u-gated", host_profile=profile) == 2
    assert Counter(recorder.commands) == sweep_commands(plain, named)
    assert sessions_left(recorder) == set()


# --- the parameter, with a profile configured --------------------------------------


@pytest.mark.parametrize(
    ("profile", "swept"),
    [("default", {"plain", "flat"}), ("second", {"second"}), ("third", {"third"}), ("gone", set())],
)
def test_a_profile_sweeps_its_own_sessions_only(monkeypatch, store, profile, swept):
    manager, recorder = store
    use_profiles(monkeypatch, SECOND, THIRD)
    sids = {
        "plain": open_session(store),
        "second": open_session(store, "second"),
        "third": open_session(store, "third"),
    }
    # A record written before the container shape: the default profile.
    recorder.fake.setex("session:flat-1", 100, json.dumps(dict(GATED)))
    recorder.fake.sadd(INDEX, "flat-1")
    sids["flat"] = "flat-1"

    assert manager.delete_user_sessions("u-gated", host_profile=profile) == len(swept)

    gone = tuple(sids[name] for name in swept)
    assert Counter(recorder.commands) == sweep_commands(*sids.values(), deleted=gone)
    assert sessions_left(recorder) == set(sids.values()) - set(gone)
    # The sessions that stay are still indexed: a later sweep finds them.
    assert recorder.fake.smembers(INDEX) == set(sids.values()) - set(gone)


def test_without_the_parameter_every_profile_is_swept(monkeypatch, store):
    """A password reset, a second-factor change, account deletion, the CLI."""
    manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    plain, named = open_session(store), open_session(store, "second")
    assert manager.delete_user_sessions("u-gated", strict=True) == 2
    assert Counter(recorder.commands) == sweep_commands(plain, named)
    assert sessions_left(recorder) == set()


def test_a_listed_profile_that_is_not_enabled_counts_as_configured(monkeypatch, store):
    manager, recorder = store
    use_profiles(monkeypatch, LISTED)
    plain, named = open_session(store), open_session(store, "second")
    assert manager.delete_user_sessions("u-gated", host_profile="default") == 1
    assert sessions_left(recorder) == {named}
    del plain


@pytest.mark.parametrize("stored", [7, "", ["second"]])
def test_an_unreadable_stored_profile_belongs_to_no_profile(monkeypatch, store, stored):
    """It is swept by the unscoped sweep only (fail closed for the comparison)."""
    manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    sid = open_session(store)
    record = json.loads(recorder.fake.get(f"session:{sid}"))
    record["host_profile"] = stored
    recorder.fake.set(f"session:{sid}", json.dumps(record), keepttl=True)
    for profile in ("default", "second"):
        assert manager.delete_user_sessions("u-gated", host_profile=profile) == 0
    assert manager.delete_user_sessions("u-gated") == 1


def test_the_excluded_session_and_stale_ids_are_handled_as_before(monkeypatch, store):
    manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    keep, other = open_session(store, "second"), open_session(store, "second")
    recorder.fake.sadd(INDEX, "expired-1")
    deleted = manager.delete_user_sessions(
        "u-gated", exclude_session_id=keep, host_profile="second"
    )
    assert deleted == 1
    assert sessions_left(recorder) == {keep}
    # The id of a session that is gone is pruned whatever the profile.
    assert recorder.fake.smembers(INDEX) == {keep}
    del other


def test_a_container_of_two_accounts_goes_with_the_profile_of_its_record(monkeypatch, store):
    manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    sid = open_session(store, "second")
    assert manager.add_account(sid, OTHER, amr="pwd", expected_profile="second")
    assert manager.delete_user_sessions("u-other", host_profile="default") == 0
    assert sessions_left(recorder) == {sid}
    assert manager.delete_user_sessions("u-other", host_profile="second") == 1
    assert sessions_left(recorder) == set()
    assert recorder.fake.smembers(INDEX) == set()


def test_the_fence_still_guards_a_scoped_sweep(monkeypatch, store):
    manager, recorder = store
    use_profiles(monkeypatch, SECOND)
    sid = open_session(store, "second")
    with pytest.raises(SweepLeaseLostError):
        manager.delete_user_sessions(
            "u-gated", strict=True, fence=("fence:u-gated", "mine"), host_profile="second"
        )
    assert sessions_left(recorder) == {sid}
