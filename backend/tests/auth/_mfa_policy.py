"""Test helpers for ``REQUIRE_MFA_FOR_PASSWORD`` (#3162).

``set_policy`` sets the mode (and ``SYSTEM_ADMIN_MODE``) on the cached
settings object for the test, so every reader sees it, whichever way it
imported ``get_settings``. ``state`` builds an ``AccountState``; ``patch_state`` makes the verdict
read answer with one, without a database.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import config.settings as config_settings
from auth import sign_in_policy
from auth.sign_in_policy import AccountState


def set_policy(monkeypatch, mode: str, *, admin_mode: str = "session") -> None:
    settings = config_settings.get_settings()
    monkeypatch.setattr(settings, "require_mfa_for_password", mode)
    monkeypatch.setattr(settings, "system_admin_mode", admin_mode)


def state(**kw: Any) -> AccountState:
    base: dict[str, Any] = {
        "has_password": True,
        "has_totp": False,
        "role": "user",
        "has_passkey": False,
    }
    base.update(kw)
    return AccountState(**base)


def set_password_login(monkeypatch, enabled: bool) -> None:
    """Set ``PASSWORD_LOGIN_ENABLED`` on the cached settings for the test."""
    monkeypatch.setattr(config_settings.get_settings(), "password_login_enabled", enabled)


def set_providers(monkeypatch, *names: str) -> None:
    """Configure only these sign-in providers (their client ids) for the test."""
    for name, env in (("google", "GOOGLE_CLIENT_ID"), ("github", "GITHUB_CLIENT_ID")):
        if name in names:
            monkeypatch.setenv(env, f"{name}-client")
        else:
            monkeypatch.delenv(env, raising=False)


IN_SCOPE_NO_FACTOR = state()
IN_SCOPE_TOTP = state(has_totp=True)
IN_SCOPE_PASSKEY = state(has_passkey=True)


class FakePolicyDb:
    """Stands in for the verdict's own database session; counts opens and closes."""

    def __init__(self) -> None:
        self.opened = 0
        self.closed = 0

    def __call__(self):
        @asynccontextmanager
        async def _cm():
            self.opened += 1
            try:
                yield object()
            finally:
                self.closed += 1

        return _cm()


def patch_state(monkeypatch, result: AccountState | None | BaseException) -> FakePolicyDb:
    """Make ``session_verdict`` read ``result`` (or raise it) without a database."""
    fake_db = FakePolicyDb()
    monkeypatch.setattr(sign_in_policy, "_policy_db", fake_db)
    if isinstance(result, BaseException):
        monkeypatch.setattr(sign_in_policy, "load_account_state", AsyncMock(side_effect=result))
    else:
        monkeypatch.setattr(sign_in_policy, "load_account_state", AsyncMock(return_value=result))
    return fake_db


def no_policy_db(monkeypatch) -> None:
    """Fail the test if the verdict opens a database session."""

    def _refuse():
        raise AssertionError("no database session expected")

    monkeypatch.setattr(sign_in_policy, "_policy_db", _refuse)
