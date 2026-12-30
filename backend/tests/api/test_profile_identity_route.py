"""The identity route and the account list on an additional host profile (#3402).

One key set on every profile. On an additional profile the account id is an
opaque one, what names other accounts of the deployment or routes outside the
route scope is neutral, and the terms keys are about the document of the
profile. What the default profile answers is pinned in
``tests/api/test_profile_session_route_pins.py``.
"""

from __future__ import annotations

import dataclasses
import json
import re
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

import api.main as api_main
import config.settings as config_settings
from api.routes import auth as auth_routes
from auth.profile_account_id import profile_account_id
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.api.test_session_mfa_gate import (
    GATED,
    RENEWAL_TTL,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import SECOND, recording_store, use_access, use_profiles
from tests.auth._mfa_policy import set_policy
from utils.datetime import utcnow

ACCOUNT = "acct-7f3"
WORKSPACE = UUID("00000000-0000-4000-8000-000000000001")
SECOND_WITH_TERMS = dataclasses.replace(SECOND, terms_version="2026-10")
KEYS = [
    "id",
    "email",
    "name",
    "picture",
    "role",
    "timezone",
    "locale",
    "created_at",
    "server_time",
    "current_workspace_id",
    "auth_method",
    "auth_provider",
    "has_password",
    "mfa_enabled",
    "mfa_recovery_codes_remaining",
    "linked_user_ids",
    "is_initial_admin",
    "terms_acceptance_required",
    "terms_version",
    "workspace_selection_required",
    "announcement_prompt_version",
    "mcp_notice_prompt_version",
    "mfa_enrolment_required",
    "mfa_enforced",
    "mfa_password_removal_allowed",
]


class Reads:
    """The four reads about the default side, and the one about the terms."""

    def __init__(self, monkeypatch) -> None:
        self.linked = AsyncMock(return_value={ACCOUNT, "acct-other"})
        self.selection = AsyncMock(return_value=True)
        self.announcement = AsyncMock(return_value="announce-1")
        self.notice = AsyncMock(return_value="notice-1")
        self.terms = AsyncMock(return_value=True)
        monkeypatch.setattr(auth_routes, "linked_user_ids", self.linked)
        monkeypatch.setattr(auth_routes, "owner_selection_required", self.selection)
        monkeypatch.setattr(auth_routes, "announcement_prompt_version", self.announcement)
        monkeypatch.setattr(auth_routes, "mcp_notice_prompt_version", self.notice)
        monkeypatch.setattr(
            auth_routes,
            "TermsService",
            MagicMock(return_value=MagicMock(acceptance_required=self.terms)),
        )

    @property
    def default_side(self) -> list[AsyncMock]:
        return [self.linked, self.selection, self.announcement, self.notice]


@pytest.fixture
def reads(monkeypatch) -> Reads:
    use_profiles(monkeypatch, SECOND_WITH_TERMS)
    monkeypatch.setattr(get_settings(), "terms_version", "2026-09")
    return Reads(monkeypatch)


async def _identity(host: bytes, *, workspace: UUID | None = WORKSPACE) -> dict[str, Any]:
    db_user = SimpleNamespace(
        user_id=ACCOUNT,
        timezone="UTC",
        locale="en",
        auth_method="password",
        auth_provider=None,
        password_hash="hash",
        totp_enabled=False,
        totp_recovery_hashes=None,
        is_initial_admin=False,
        created_at=utcnow(),
    )
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=db_user))
    )
    answer = await auth_routes.get_current_user_info(
        request=profile_request(host, method="GET", path="/api/v1/auth/me"),
        user={
            "user_id": ACCOUNT,
            "sub": ACCOUNT,
            "email": "someone@example.test",
            "name": "Someone",
            "role": "user",
            "current_workspace_id": workspace,
        },
        db=db,
    )
    assert list(answer) == ["user"]
    return answer["user"]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [DEFAULT_HOST, SECOND_HOST])
async def test_both_profiles_answer_the_same_keys_in_the_same_order(reads, host):
    assert list(await _identity(host)) == KEYS


@pytest.mark.asyncio
async def test_an_additional_profile_never_answers_the_account_id(reads):
    user = await _identity(SECOND_HOST)
    assert user["id"] == profile_account_id("second", ACCOUNT)
    assert ACCOUNT not in json.dumps(user)
    assert "acct-other" not in json.dumps(user)


@pytest.mark.asyncio
async def test_an_additional_profile_runs_none_of_the_default_side_reads(reads):
    user = await _identity(SECOND_HOST)
    assert user["linked_user_ids"] == []
    assert user["workspace_selection_required"] is False
    assert user["announcement_prompt_version"] is None
    assert user["mcp_notice_prompt_version"] is None
    for read in reads.default_side:
        read.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_terms_keys_are_about_the_profile(monkeypatch, reads):
    user = await _identity(SECOND_HOST)
    assert (user["terms_acceptance_required"], user["terms_version"]) == (True, "2026-10")
    reads.terms.assert_awaited_once_with(ACCOUNT, host_profile="second")

    use_profiles(monkeypatch, SECOND)
    assert (await _identity(SECOND_HOST))["terms_version"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("host", [DEFAULT_HOST, SECOND_HOST])
async def test_the_workspace_is_the_one_the_session_dependency_gave(reads, host):
    assert (await _identity(host))["current_workspace_id"] == str(WORKSPACE)
    assert (await _identity(host, workspace=None))["current_workspace_id"] is None


@pytest.mark.asyncio
async def test_the_default_profile_answers_as_before_while_a_profile_is_enabled(reads):
    user = await _identity(DEFAULT_HOST)
    assert user["id"] == ACCOUNT
    assert user["linked_user_ids"] == ["acct-other"]
    assert (user["terms_acceptance_required"], user["terms_version"]) == (True, "2026-09")
    assert user["workspace_selection_required"] is True
    assert user["announcement_prompt_version"] == "announce-1"
    assert user["mcp_notice_prompt_version"] == "notice-1"
    reads.terms.assert_awaited_once_with(ACCOUNT)
    for read in reads.default_side:
        read.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "profile", "expected"),
    [
        (DEFAULT_HOST, "default", "u-gated"),
        (SECOND_HOST, "second", None),
    ],
)
async def test_the_account_list_answers_the_opaque_id(monkeypatch, host, profile, expected):
    use_profiles(monkeypatch, SECOND)
    sessions, _recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)
    account = {**GATED, "picture": "https://pictures.example.test/1"}
    sid = sessions.create_session(account, amr="pwd", host_profile=profile)

    answer = await auth_routes.list_signed_in_accounts(
        profile_request(host, cookies={SESSION_COOKIE_NAME: sid}, method="GET"),
        {"user_id": "u-gated"},
    )

    assert answer == {
        "accounts": [
            {
                "user_id": expected or profile_account_id("second", "u-gated"),
                "email": "gated@example.test",
                "name": "Gated",
                "picture": "https://pictures.example.test/1",
                "is_active": True,
            }
        ]
    }


def test_the_identity_route_through_the_application(monkeypatch, stack):  # noqa: F811
    client, _sessions = stack
    monkeypatch.setattr(config_settings.get_settings(), "mcp_public_domains_enabled", False)
    set_policy(monkeypatch, "off")
    use_profiles(monkeypatch, SECOND)
    use_access(monkeypatch, default="allow")
    sessions, _recorder = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(api_main, "_session_middleware_manager", sessions)
    monkeypatch.setattr(auth_routes, "_session_manager", sessions)
    client.cookies.set(
        SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd", host_profile="second")
    )

    response = client.get("/api/v1/auth/me", headers={"host": SECOND_HOST.decode()})

    assert response.status_code == 200
    answered = response.json()["user"]["id"]
    assert re.fullmatch(r"[0-9a-f]{32}", answered) and answered != "u-gated"
    assert "u-gated" not in response.text
