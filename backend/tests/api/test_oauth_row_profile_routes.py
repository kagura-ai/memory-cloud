"""A code or a token of another host profile at the routes of the default one (#3407).

Each route answers it as it answers a value that no row carries: the literals
are those of ``tests/api/test_oauth_unknown_row_pins.py``.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from config.host_profiles import HostProfile
from models.auth import OAuth2DeviceCode, OAuth2Token
from tests.api.test_oauth_unknown_row_pins import (  # noqa: F401 - fixtures
    REQUESTS,
    STATES,
    UNKNOWN_ANSWERS,
    UNKNOWN_EVENTS,
    api,
    rows,
)
from tests.auth._host_profiles import use_profiles
from tests.auth._oauth_server_layer import USER_ID, OAuthRows, Seeded, client_id_of

#: The path, the row it reads and which value of the row is presented.
PATHS = [
    ("code", "code", "value"),
    ("refresh", "token", "value"),
    ("device_code", "approved_device", "value"),
    ("verify", "device", "other"),
    ("confirm_approve", "device", "other"),
    ("confirm_deny", "device", "other"),
    ("introspect", "secret_token", "other"),
    ("revoke_access", "token", "other"),
    ("revoke_refresh", "token", "value"),
]


def _seed(oauth: OAuthRows, kind: str, profile: str | None) -> Seeded:
    grant_id = uuid.uuid4()
    if kind == "code":
        return oauth.code(profile=profile, grant_id=grant_id)
    if kind == "device":
        return oauth.device(profile=profile)
    if kind == "approved_device":
        return oauth.device(profile=profile, approved=True, grant_id=grant_id)
    client = client_id_of("secret" if kind == "secret_token" else "web")
    return oauth.token(client=client, profile=profile, grant_id=grant_id)


@pytest.mark.parametrize("profiles", STATES)
@pytest.mark.parametrize(("path", "kind", "presented"), PATHS)
def test_a_row_of_another_profile_is_answered_as_unknown(
    api: TestClient,  # noqa: F811
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    kind: str,
    presented: str,
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(monkeypatch, *profiles)
    seeded = _seed(rows, kind, "second")
    before, counts = rows.columns(seeded), rows.counts()
    rows.log.clear()

    answer = REQUESTS[path](api, getattr(seeded, presented))

    assert (answer.status_code, answer.json()) == UNKNOWN_ANSWERS[path]
    assert rows.log.events() == UNKNOWN_EVENTS[path]
    if path == "introspect":
        assert rows.log.named("oauth_introspect")[0]["reason"] == "not_found"
    assert rows.columns(seeded) == before
    assert rows.counts() == counts


@pytest.mark.parametrize("path", ["revoke_access", "revoke_refresh"])
def test_a_revocation_of_a_token_of_another_profile_changes_nothing(
    api: TestClient,  # noqa: F811
    rows: OAuthRows,  # noqa: F811
    path: str,
) -> None:
    seeded = _seed(rows, "token", "second")

    REQUESTS[path](api, seeded.other if path == "revoke_access" else seeded.value)

    (token,) = rows.all(OAuth2Token)
    assert token.revoked is False
    assert token.access_token_revoked_at is None
    assert token.refresh_token_revoked_at is None
    assert token.is_refresh_token_active() is True
    assert token.is_revoked() is False


@pytest.mark.parametrize("profiles", STATES)
@pytest.mark.parametrize(("path", "kind", "presented"), PATHS)
def test_the_rows_of_the_default_profile_work_as_before(
    api: TestClient,  # noqa: F811
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    path: str,
    kind: str,
    presented: str,
    profiles: tuple[HostProfile, ...],
) -> None:
    use_profiles(monkeypatch, *profiles)
    seeded = _seed(rows, kind, None)

    answer = REQUESTS[path](api, getattr(seeded, presented))

    assert answer.status_code == 200, answer.text
    body: dict[str, Any] = answer.json()
    after = rows.columns(seeded)
    if path in ("code", "refresh", "device_code"):
        assert body["access_token"]
    elif path == "verify":
        assert body["user_code"] == seeded.other
    elif path.startswith("confirm"):
        assert after is not None
        decided = "authorized_at" if path == "confirm_approve" else "denied_at"
        assert after[decided] is not None
    elif path == "introspect":
        assert body["active"] is True
    else:
        assert after is not None
        assert after["access_token_revoked_at"] is not None


def test_the_token_of_an_approval_through_the_route_carries_its_grant_id(
    api: TestClient,  # noqa: F811
    rows: OAuthRows,  # noqa: F811
) -> None:
    seeded = rows.device()
    assert REQUESTS["confirm_approve"](api, seeded.other).status_code == 200
    (device,) = rows.all(OAuth2DeviceCode)
    assert isinstance(device.grant_id, uuid.UUID)

    assert REQUESTS["device_code"](api, seeded.value).status_code == 200
    (token,) = rows.all(OAuth2Token)
    assert (token.user_id, token.host_profile, token.grant_id) == (USER_ID, None, device.grant_id)
