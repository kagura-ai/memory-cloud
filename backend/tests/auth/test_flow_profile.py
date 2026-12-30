"""The host profile a sign-in flow started on (#3388).

``auth.flow_profile`` keeps it in a sub-key beside the flow's record: only an
additional profile is written, a missing sub-key is the default profile, a
value that is no profile id matches nothing, and with no host profile
configured no Redis command is sent.
"""

from __future__ import annotations

from typing import Any

import pytest

from auth.flow_profile import (
    FLOW_PROFILE_TTL_MARGIN,
    MFA_PENDING_PROFILE_KEY,
    OAUTH_STATE_PROFILE_KEY,
    flow_profile,
    flow_profile_matches,
    forget_flow_profile,
    remember_flow_profile,
)
from tests.api.test_session_mfa_gate import RecordingRedis
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles

STATE_KEY = OAUTH_STATE_PROFILE_KEY.format(state="st-1")
PENDING_KEY = MFA_PENDING_PROFILE_KEY.format(token="tok-1")


@pytest.fixture
def redis() -> RecordingRedis:
    return RecordingRedis()


def test_the_keys_sit_beside_the_records():
    assert STATE_KEY == "oauth2_state_profile:st-1"
    assert PENDING_KEY == "mfa_pending_profile:tok-1"
    assert FLOW_PROFILE_TTL_MARGIN == 60
    # Not under the prefix of the record: a scan or a lookup of one never finds the other.
    assert not STATE_KEY.startswith("oauth2_state:")
    assert not PENDING_KEY.startswith("mfa_pending:")


# --- no profile configured ---------------------------------------------------------


def test_no_profile_configured_no_command(monkeypatch, redis):
    use_profiles(monkeypatch)
    remember_flow_profile(redis, STATE_KEY, 300, host_profile="default")
    assert flow_profile(redis, STATE_KEY) == "default"
    assert flow_profile_matches(redis, STATE_KEY, host_profile="default") is True
    forget_flow_profile(redis, STATE_KEY)
    assert redis.commands == []
    assert redis.fake.keys("*") == []


def test_no_profile_configured_a_leftover_value_is_not_read(monkeypatch, redis):
    use_profiles(monkeypatch)
    redis.fake.set(STATE_KEY, "second")
    assert flow_profile(redis, STATE_KEY) == "default"
    assert flow_profile_matches(redis, STATE_KEY, host_profile="second") is False
    assert redis.commands == []


# --- a profile configured ----------------------------------------------------------


@pytest.mark.parametrize("profile", [SECOND, LISTED], ids=["enabled", "listed"])
def test_the_default_profile_is_never_written(monkeypatch, redis, profile):
    use_profiles(monkeypatch, profile)
    remember_flow_profile(redis, STATE_KEY, 300, host_profile="default")
    assert redis.commands == []
    assert flow_profile(redis, STATE_KEY) == "default"
    assert redis.commands == [("get", STATE_KEY)]


def test_an_additional_profile_is_one_setex_that_outlives_the_record(monkeypatch, redis):
    use_profiles(monkeypatch, SECOND)
    remember_flow_profile(redis, PENDING_KEY, 300, host_profile="second")
    assert redis.commands == [("setex", PENDING_KEY)]
    assert redis.fake.get(PENDING_KEY) == "second"
    assert 300 < redis.fake.ttl(PENDING_KEY) <= 360


def test_a_flow_is_compared_with_one_get(monkeypatch, redis):
    use_profiles(monkeypatch, SECOND, THIRD)
    remember_flow_profile(redis, STATE_KEY, 300, host_profile="second")
    for key, matching in ((STATE_KEY, "second"), (PENDING_KEY, "default")):
        for profile in ("default", "second", "third"):
            redis.commands.clear()
            matches = flow_profile_matches(redis, key, host_profile=profile)
            assert matches is (profile == matching), (key, profile)
            assert redis.commands == [("get", key)]


@pytest.mark.parametrize("stored", ["", "Second", "default "])
def test_a_value_that_is_no_profile_matches_nothing(monkeypatch, redis, stored):
    use_profiles(monkeypatch, SECOND)
    redis.fake.set(STATE_KEY, stored)
    assert flow_profile_matches(redis, STATE_KEY, host_profile="default") is False
    assert flow_profile_matches(redis, STATE_KEY, host_profile="second") is False


def test_a_value_that_is_not_a_string_matches_nothing(monkeypatch):
    class _Bytes:
        def get(self, _key: str) -> bytes:
            return b"second"

    use_profiles(monkeypatch, SECOND)
    assert flow_profile(_Bytes(), STATE_KEY) == ""
    assert flow_profile_matches(_Bytes(), STATE_KEY, host_profile="default") is False
    assert flow_profile_matches(_Bytes(), STATE_KEY, host_profile="second") is False


@pytest.mark.parametrize("profile", ["", 5, ["second"]])
def test_an_invalid_profile_is_refused_before_any_command(monkeypatch, redis, profile: Any):
    use_profiles(monkeypatch, SECOND)
    with pytest.raises(ValueError):
        remember_flow_profile(redis, STATE_KEY, 300, host_profile=profile)
    assert redis.commands == []


def test_forgetting_is_one_del_while_a_profile_is_configured(monkeypatch, redis):
    use_profiles(monkeypatch, SECOND)
    redis.fake.set(STATE_KEY, "second")
    forget_flow_profile(redis, STATE_KEY)
    assert redis.commands == [("delete", STATE_KEY)]
    assert redis.fake.get(STATE_KEY) is None


def test_a_redis_error_is_the_callers(monkeypatch):
    class _Down:
        def __getattr__(self, _name: str) -> Any:
            def _fail(*_args: Any) -> Any:
                raise ConnectionError("down")

            return _fail

    use_profiles(monkeypatch, SECOND)
    with pytest.raises(ConnectionError):
        remember_flow_profile(_Down(), STATE_KEY, 300, host_profile="second")
    with pytest.raises(ConnectionError):
        flow_profile(_Down(), STATE_KEY)
    with pytest.raises(ConnectionError):
        forget_flow_profile(_Down(), STATE_KEY)
