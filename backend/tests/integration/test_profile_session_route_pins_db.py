"""What the identity, terms and account-link routes do with no host profile, on PostgreSQL (#3402).

``EXPECTED`` holds, per path of ``PATHS``, the answer, the commands of the
session store's Redis client, the shapes of the SQL statements in order and
what the path left in the tables. The literals were taken before these routes
knew about the host profile of a request and are not edited to follow a
change. Every path runs with the read of the access rows made to fail, and
that read is never entered.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio

from tests.auth._host_profiles import no_access_read
from tests.integration._profile_session_paths import PATHS, Seen, World
from tests.integration.test_email_signup_db import maker  # noqa: F401

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(monkeypatch, maker, async_engine) -> Any:  # noqa: F811
    return World(monkeypatch, maker, async_engine)


EXPECTED: dict[str, Seen] = {
    "identity": Seen(
        answer={
            "user": {
                "id": "<owner>",
                "email": "<owner>@example.test",
                "name": "owner",
                "picture": None,
                "role": "user",
                "timezone": "UTC",
                "locale": "en",
                "created_at": "<time>",
                "server_time": "<time>",
                "current_workspace_id": None,
                "auth_method": "oauth",
                "auth_provider": "google",
                "has_password": False,
                "mfa_enabled": False,
                "mfa_recovery_codes_remaining": 0,
                "linked_user_ids": [],
                "is_initial_admin": False,
                "terms_acceptance_required": False,
                "terms_version": None,
                "workspace_selection_required": False,
                "announcement_prompt_version": None,
                "mcp_notice_prompt_version": None,
                "mfa_enrolment_required": False,
                "mfa_enforced": False,
                "mfa_password_removal_allowed": False,
            }
        },
        redis=[],
        sql=["SELECT users", "SELECT identity_links"],
        rows=[],
    ),
    "identity, terms to accept": Seen(
        answer={
            "user": {
                "id": "<owner>",
                "email": "<owner>@example.test",
                "name": "owner",
                "picture": None,
                "role": "user",
                "timezone": "UTC",
                "locale": "en",
                "created_at": "<time>",
                "server_time": "<time>",
                "current_workspace_id": None,
                "auth_method": "oauth",
                "auth_provider": "google",
                "has_password": False,
                "mfa_enabled": False,
                "mfa_recovery_codes_remaining": 0,
                "linked_user_ids": [],
                "is_initial_admin": False,
                "terms_acceptance_required": True,
                "terms_version": "2026-09",
                "workspace_selection_required": False,
                "announcement_prompt_version": None,
                "mcp_notice_prompt_version": None,
                "mfa_enrolment_required": False,
                "mfa_enforced": False,
                "mfa_password_removal_allowed": False,
            }
        },
        redis=[],
        sql=["SELECT users", "SELECT identity_links", "SELECT terms_acceptances"],
        rows=[],
    ),
    "identity, a linked account": Seen(
        answer={
            "user": {
                "id": "<owner>",
                "email": "<owner>@example.test",
                "name": "owner",
                "picture": None,
                "role": "user",
                "timezone": "UTC",
                "locale": "en",
                "created_at": "<time>",
                "server_time": "<time>",
                "current_workspace_id": None,
                "auth_method": "oauth",
                "auth_provider": "google",
                "has_password": False,
                "mfa_enabled": False,
                "mfa_recovery_codes_remaining": 0,
                "linked_user_ids": ["<other>"],
                "is_initial_admin": False,
                "terms_acceptance_required": False,
                "terms_version": None,
                "workspace_selection_required": False,
                "announcement_prompt_version": None,
                "mcp_notice_prompt_version": None,
                "mfa_enrolment_required": False,
                "mfa_enforced": False,
                "mfa_password_removal_allowed": False,
            }
        },
        redis=[],
        sql=["SELECT users", "SELECT identity_links"],
        rows=[],
    ),
    "terms, switched off": Seen(
        answer=("HTTPException", 404, "Terms acceptance is not enabled"), redis=[], sql=[], rows=[]
    ),
    "terms, another version": Seen(
        answer=(
            "HTTPException",
            409,
            "The terms have changed since this page was loaded. Reload to see the current version.",
        ),
        redis=[],
        sql=[],
        rows=[],
    ),
    "terms, accepted": Seen(
        answer={"version": "2026-09", "recorded": True, "terms_acceptance_required": False},
        redis=[],
        sql=[
            "SELECT users FOR UPDATE",
            "SELECT terms_acceptances",
            "INSERT audit_logs",
            "INSERT terms_acceptances",
        ],
        rows=[("2026-09", "reaccept", None)],
    ),
    "terms, accepted again": Seen(
        answer={"version": "2026-09", "recorded": False, "terms_acceptance_required": False},
        redis=[],
        sql=["SELECT users FOR UPDATE", "SELECT terms_acceptances"],
        rows=[("2026-09", "reaccept", None)],
    ),
    "provider link": Seen(
        answer=(303, "https://app.example.com/profile?linked=1"),
        redis=[
            ("get", "oauth2_state_intent:st1"),
            ("delete", "oauth2_state_intent:st1"),
            ("get", "oauth2_state_user:st1"),
            ("delete", "oauth2_state_user:st1"),
            ("get", "oauth2_state_session:st1"),
            ("delete", "oauth2_state_session:st1"),
            ("get", "oauth2_return_to:st1"),
            ("delete", "oauth2_return_to:st1"),
            ("get", "session:<sid>"),
            ("get", "session:<sid>"),
        ],
        sql=[
            "SELECT users FOR UPDATE",
            "SELECT user_oauth_providers",
            "INSERT audit_logs",
            "INSERT user_oauth_providers",
        ],
        rows=[("<owner>", "<github sub>")],
    ),
    "provider link, session lost": Seen(
        answer=(303, "https://app.example.com/profile?error=link_failed"),
        redis=[
            ("get", "oauth2_state_intent:st1"),
            ("delete", "oauth2_state_intent:st1"),
            ("get", "oauth2_state_user:st1"),
            ("delete", "oauth2_state_user:st1"),
            ("get", "oauth2_state_session:st1"),
            ("delete", "oauth2_state_session:st1"),
            ("get", "oauth2_return_to:st1"),
            ("delete", "oauth2_return_to:st1"),
            ("get", "session:<sid>"),
            ("get", "session:<sid>"),
        ],
        sql=["SELECT users FOR UPDATE"],
        rows=[],
    ),
    "identity links": Seen(
        answer={
            "linked": [],
            "linkable": [
                {
                    "user_id": "<other>",
                    "email": "<other>@example.test",
                    "name": "other",
                    "signed_in_recently": True,
                    "providers": [],
                    "second_step_required": False,
                }
            ],
            "signed_in_recently": True,
            "sign_in_window_minutes": 10,
            "providers": [],
        },
        redis=[("get", "session:<sid>"), ("get", "session:<sid>"), ("get", "session:<sid>")],
        sql=["SELECT identity_links", "SELECT user_oauth_providers", "SELECT users"],
        rows=[],
    ),
    "identity link": Seen(
        answer={"status": "ok"},
        redis=[("get", "session:<sid>"), ("get", "session:<sid>"), ("get", "session:<sid>")],
        sql=[
            "SELECT users FOR UPDATE",
            "SELECT pg_advisory_xact_lock",
            "SELECT identity_links",
            "INSERT audit_logs",
            "INSERT identity_links",
            "INSERT identity_links",
        ],
        rows=["<other>", "<owner>"],
    ),
    "identity link, not in the session": Seen(
        answer=("NotFoundException", 404, "RES-001", "Account not found"),
        redis=[("get", "session:<sid>")],
        sql=[],
        rows=[],
    ),
}


@pytest.mark.parametrize("name", PATHS)
async def test_a_path_without_a_host_profile(monkeypatch, world, name) -> None:
    entered = no_access_read(monkeypatch)

    assert await PATHS[name](world) == EXPECTED[name]
    assert entered == []
    assert not [sql for sql in world.statements if "account_host_profiles" in sql]
