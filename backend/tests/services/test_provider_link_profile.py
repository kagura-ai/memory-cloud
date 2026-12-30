"""The host profile of a provider link confirmed by email (#3389).

The pending record carries the profile the sign-in started on (nothing is
added for the default one). The link is completed only there, and only for an
account that may use it: decided before the record is taken, and again under
the account's row lock, where a refusal puts the record and its pointer back.
"""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import fakeredis.aioredis
import pytest

from auth.roles import account_stamp
from services import provider_link_confirmation_service as svc
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from tests.services.test_provider_link_confirmation_service import NONCE, _account, _factory
from utils.datetime import utcnow
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    PasswordLinkInvalidError,
)
from utils.hashing import sha256_hex

TOKEN = "T" * 43
RECORD_KEY = f"link_confirm:{sha256_hex(TOKEN)}"
IDENTITY = "583231"

STORED_TODAY = (
    '{"account_user_id": "email:abc", "email_hmac": "e1", "provider": "github", '
    '"oauth_sub": "583231", "identity_hmac": "i1", "provider_login": "octo-cat", '
    '"provider_name": null, "provider_avatar_url": null, "browser_hash": "b1", '
    '"account_stamp": "s1", "return_to": null, "created_at": "2026-01-01T00:00:00", '
    '"expires_at": "2026-01-01T00:15:00"}'
)


def _plain(**overrides: Any) -> svc.PendingProviderLink:
    values: dict[str, Any] = {
        "account_user_id": "email:abc",
        "email_hmac": "e1",
        "provider": "github",
        "oauth_sub": IDENTITY,
        "identity_hmac": "i1",
        "provider_login": "octo-cat",
        "provider_name": None,
        "provider_avatar_url": None,
        "browser_hash": "b1",
        "account_stamp": "s1",
        "return_to": None,
        "created_at": "2026-01-01T00:00:00",
        "expires_at": "2026-01-01T00:15:00",
        **overrides,
    }
    return svc.PendingProviderLink(**values)


# --- the record --------------------------------------------------------------------------


def test_a_default_record_is_stored_as_today() -> None:
    assert _plain().to_json() == STORED_TODAY
    assert _plain(host_profile="default").to_json() == STORED_TODAY
    parsed = svc.PendingProviderLink.from_json(STORED_TODAY)
    assert parsed is not None and parsed.host_profile is None
    assert parsed == _plain(host_profile="default")


def test_a_profile_round_trips() -> None:
    record = _plain(host_profile="second")

    assert json.loads(record.to_json()) == {**json.loads(STORED_TODAY), "host_profile": "second"}
    assert svc.PendingProviderLink.from_json(record.to_json()) == record


@pytest.mark.parametrize("profile", ["", 1, ["second"], {}, False])
def test_a_malformed_profile_is_not_a_record(profile) -> None:
    stored = json.dumps({**json.loads(STORED_TODAY), "host_profile": profile})

    assert svc.PendingProviderLink.from_json(stored) is None


# --- the offer -----------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("keywords", "stored"), [({"host_profile": "second"}, "second"), ({}, None)]
)
async def test_the_offer_stores_the_profile(keywords, stored) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    user = _account()
    factory, _db = _factory(user)
    mail = MagicMock(send_provider_link_confirmation=AsyncMock(return_value=True))
    with patch(
        "services.security_notification_service.resolve_deliverable_address",
        AsyncMock(return_value=user.email),
    ):
        await svc.process_link_offer(
            account_user_id=user.user_id,
            account_stamp=account_stamp(user),
            provider="github",
            user_info={"sub": IDENTITY, "email": user.email, "login": "octo-cat"},
            browser_hash=sha256_hex(NONCE),
            return_to=None,
            ip_address=None,
            user_agent=None,
            session_factory=factory,
            email_service=mail,
            redis=redis,
            **keywords,
        )
    mail.send_provider_link_confirmation.assert_awaited_once()

    (key,) = [key async for key in redis.scan_iter("link_confirm:*")]
    values = json.loads(await redis.get(key))
    if stored is None:
        assert list(values) == list(json.loads(STORED_TODAY))
    else:
        assert values["host_profile"] == stored


# --- the completion ---------------------------------------------------------------------------


class LoggedRedis:
    """An asyncio fake Redis that appends each command to the order log."""

    def __init__(self, log: list[Any]) -> None:
        self.fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self._log = log

    def __getattr__(self, name: str) -> Any:
        real = getattr(self.fake, name)

        async def call(key: str, *args: Any, **kw: Any) -> Any:
            self._log.append(f"{name} {key.split(':', 1)[0]}")
            return await real(key, *args, **kw)

        return call


class Pending(SimpleNamespace):
    """A pending link of ``email:abc`` and the service that completes it."""

    async def complete(self, host_profile: str = "second") -> svc.ConfirmedProviderLink:
        return await svc.ProviderLinkConfirmationService(self.db, redis=self.redis).complete(
            raw_token=TOKEN,
            browser_nonce=NONCE,
            ip_address=None,
            user_agent=None,
            host_profile=host_profile,
        )

    async def stored(self) -> tuple[str | None, str | None]:
        return await self.redis.fake.get(RECORD_KEY), await self.redis.fake.get(self.pointer)


@pytest.fixture
async def pending(monkeypatch) -> Pending:
    use_profiles(monkeypatch, SECOND)
    log: list[Any] = []
    user = _account()
    now = utcnow()
    record = _plain(
        email_hmac=svc._address_hmac(user.email),
        identity_hmac=svc.identity_hmac("github", IDENTITY),
        browser_hash=sha256_hex(NONCE),
        account_stamp=account_stamp(user),
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=10)).isoformat(),
        host_profile="second",
    )
    redis = LoggedRedis(log)
    pointer = svc._pointer_key(record.account_user_id, "github", record.identity_hmac)
    await redis.fake.set(RECORD_KEY, record.to_json(), ex=600)
    await redis.fake.set(pointer, sha256_hex(TOKEN), ex=600)

    async def execute(statement: Any) -> Any:
        locked = statement._for_update_arg is not None
        log.append("locked read" if locked else "read")
        return MagicMock(
            scalar_one_or_none=MagicMock(return_value=user), first=MagicMock(return_value=None)
        )

    async def commit() -> None:
        log.append("commit")

    async def rollback() -> None:
        log.append("rollback")

    db = MagicMock(execute=execute, commit=commit, rollback=rollback)
    browser = svc.oauth_browser.matches

    def matches(*args: Any) -> bool:
        log.append("browser")
        return browser(*args)

    monkeypatch.setattr(svc.oauth_browser, "matches", matches)
    monkeypatch.setattr(svc, "stage_address_link", lambda *_a, **_kw: log.append("link"))
    notify = MagicMock()
    monkeypatch.setattr(
        "services.security_notification_service.spawn_security_notification", notify
    )
    return Pending(
        log=log, user=user, record=record, redis=redis, pointer=pointer, db=db, notify=notify
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("host_profile", ["default", "third"])
async def test_completion_on_another_profile_is_an_unknown_link(
    monkeypatch, pending, host_profile
) -> None:
    access = use_access(monkeypatch, default="allow")
    before = await pending.stored()

    with pytest.raises(PasswordLinkInvalidError):
        await pending.complete(host_profile)

    assert pending.log == ["get link_confirm", "browser"]
    assert await pending.stored() == before
    assert access.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("refuse", HostProfileAccessRefusedError),
        ("unavailable", HostProfileAccessUnavailableError),
    ],
)
async def test_a_refused_account_keeps_the_link(monkeypatch, pending, outcome, error) -> None:
    access = use_access(monkeypatch, default=outcome)
    before = await pending.stored()

    with pytest.raises(error):
        await pending.complete()

    assert access.calls == [("email:abc", "second")]
    assert access.sessions == [pending.db]
    assert pending.log == ["get link_confirm", "browser"]
    assert await pending.stored() == before


@pytest.mark.asyncio
async def test_the_order_of_completion(monkeypatch, pending) -> None:
    access = use_access(monkeypatch, default="allow", log=pending.log)

    confirmed = await pending.complete()

    assert confirmed.user_id == "email:abc"
    decision = ("access", "email:abc", "second")
    assert pending.log == [
        "get link_confirm",
        "browser",
        decision,
        "getdel link_confirm",
        "delete link_confirm_identity",
        "locked read",
        "read",
        "read",
        "read",
        decision,
        "link",
        "commit",
    ]
    assert access.sessions == [pending.db, pending.db]
    pending.notify.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("refuse", HostProfileAccessRefusedError),
        ("unavailable", HostProfileAccessUnavailableError),
    ],
)
async def test_a_refusal_under_the_lock_stages_nothing_and_restores_the_link(
    monkeypatch, pending, outcome, error
) -> None:
    access = use_access(monkeypatch, {("email:abc", "second"): ["allow", outcome]}, log=pending.log)
    before = await pending.stored()

    with pytest.raises(error):
        await pending.complete()

    assert access.calls == [("email:abc", "second")] * 2
    assert "link" not in pending.log and "commit" not in pending.log
    assert pending.log[-4:] == [
        ("access", "email:abc", "second"),
        "rollback",
        "set link_confirm",
        "set link_confirm_identity",
    ]
    pending.notify.assert_not_called()
    assert await pending.stored() == before
    assert before == (pending.record.to_json(), sha256_hex(TOKEN))
    for key in (RECORD_KEY, pending.pointer):
        assert 0 < await pending.redis.fake.ttl(key) <= 600


@pytest.mark.asyncio
async def test_a_failed_restore_of_the_pointer_does_not_hide_the_refusal(
    monkeypatch, pending
) -> None:
    use_access(monkeypatch, {("email:abc", "second"): ["allow", "refuse"]})
    real = pending.redis.fake.set

    async def fail_for_the_pointer(key: str, *args: Any, **kw: Any) -> Any:
        if key == pending.pointer:
            raise ConnectionError("redis down")
        return await real(key, *args, **kw)

    monkeypatch.setattr(pending.redis.fake, "set", fail_for_the_pointer)

    with pytest.raises(HostProfileAccessRefusedError):
        await pending.complete()

    assert await pending.stored() == (pending.record.to_json(), None)


@pytest.mark.asyncio
async def test_an_unusable_link_is_spent_before_the_second_decision(monkeypatch, pending) -> None:
    access = use_access(monkeypatch, default="allow")
    pending.user.password_hash = "$2b$changed"

    with pytest.raises(PasswordLinkInvalidError):
        await pending.complete()

    assert access.calls == [("email:abc", "second")]
    assert await pending.stored() == (None, None)
    assert "link" not in pending.log
