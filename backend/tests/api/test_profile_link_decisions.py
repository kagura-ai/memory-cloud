"""The host profile decision for an account a link names (#3402).

Three places are about another account than the one the request was admitted
for: the callback of a provider link, the link of two accounts of a session,
and the list of the accounts that can be linked. Each asks the decision for
that account while a profile is listed, and asks nothing otherwise. The
statements and the real rows are in
``tests/integration/test_profile_link_decisions_db.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from fastapi import BackgroundTasks

from api.routes import auth as auth_routes
from api.routes import me_account
from auth.session import SESSION_COOKIE_NAME
from services.identity_link_service import LinkedIdentity
from tests.api._profile_requests import DEFAULT_HOST, profile_request
from tests.api.test_link_callback import (
    SESSION_ID,
    _link_state,
    _mock_session_manager_with_redis,
)
from tests.auth._host_profiles import LISTED, no_access_read, use_access, use_profiles
from tests.auth._mfa_policy import set_policy
from utils.datetime import utcnow
from utils.exceptions import HostProfileAccessUnavailableError, NotFoundException

ME, OTHER, THIRD, LINKED = "u-me", "u-other", "u-third", "u-linked"
ACCOUNT_ROW = "00000000-0000-4000-8000-0000000000aa"
FAILED = "https://app.example.com/profile?error=link_failed"
NOT_ALLOWED = ["refuse", "start"]


@pytest.fixture(autouse=True)
def _listed(monkeypatch) -> None:
    use_profiles(monkeypatch, LISTED)
    set_policy(monkeypatch, "off")
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.com")


def _request() -> Any:
    return profile_request(DEFAULT_HOST, cookies={SESSION_COOKIE_NAME: SESSION_ID})


def _of(events: list[Any], name: str) -> list[dict[str, Any]]:
    return [dict(event) for event in events if event["event"] == name]


# --- the callback of a provider link --------------------------------------------------------


class _Account:
    """The locked row. Its attributes cannot be read once the transaction is over."""

    def __init__(self, db: MagicMock) -> None:
        self._db = db

    def _read(self, value: str) -> str:
        assert not self._db.rollback.await_count, "read after the rollback"
        return value

    @property
    def id(self) -> str:
        return self._read(ACCOUNT_ROW)

    @property
    def email(self) -> str:
        return self._read("me@example.test")


class Callback:
    """``_maybe_link_redirect`` for a link ``ME`` started in the session."""

    def __init__(self, monkeypatch) -> None:
        self.log: list[Any] = []
        self.db = MagicMock(rollback=AsyncMock(), flush=AsyncMock())

        async def _execute(statement: Any) -> Any:
            self.log.append("lock" if "FOR UPDATE" in str(statement) else "read")
            return MagicMock(scalar_one_or_none=MagicMock(return_value=_Account(self.db)))

        async def _get_db() -> Any:
            yield self.db

        self.db.execute = _execute
        self.link = AsyncMock(return_value=True)
        store, _redis = _mock_session_manager_with_redis(_link_state("st1", ME))
        monkeypatch.setattr(auth_routes, "_session_manager", store)
        monkeypatch.setattr(auth_routes, "get_db", _get_db)
        monkeypatch.setattr(
            auth_routes, "AccountLinkingService", MagicMock(return_value=MagicMock(link=self.link))
        )

    async def run(self) -> tuple[str, list[Any]]:
        with structlog.testing.capture_logs() as events:
            answer = await auth_routes._maybe_link_redirect(
                state="st1",
                request=_request(),
                provider="github",
                idp_sub="github-1",
                idp_email="from-provider@example.test",
                ip_address=None,
                user_agent=None,
            )
        assert answer is not None and answer.status_code == 303
        return answer.headers["location"], events


@pytest.fixture
def callback(monkeypatch) -> Callback:
    return Callback(monkeypatch)


@pytest.mark.asyncio
async def test_the_callback_decides_the_pinned_account_under_the_lock(
    monkeypatch, callback
) -> None:
    access = use_access(monkeypatch, {(ME, "default"): "allow"}, log=callback.log)

    location, events = await callback.run()

    assert location == "https://app.example.com/profile?linked=1"
    callback.link.assert_awaited_once()
    assert access.calls == [(ME, "default")]
    assert access.sessions == [callback.db]
    assert callback.log == ["lock", ("access", ME, "default")]
    assert _of(events, "host_profile_link_refused") == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [*NOT_ALLOWED, "unavailable"])
async def test_the_callback_attaches_nothing_unless_allowed(monkeypatch, callback, outcome) -> None:
    use_access(monkeypatch, {(ME, "default"): outcome}, default="allow")

    location, events = await callback.run()

    assert location == FAILED
    callback.link.assert_not_awaited()
    callback.db.rollback.assert_awaited_once()
    assert _of(events, "host_profile_link_refused") == [
        {
            "event": "host_profile_link_refused",
            "log_level": "warning",
            "outcome": outcome,
            "provider": "github",
            "account_id": ACCOUNT_ROW,
        }
    ]


# --- the link of two accounts ------------------------------------------------------------------


class Accounts:
    """The two identity-link routes over a session that holds ``held``, all proven now."""

    def __init__(self, monkeypatch, held: list[str]) -> None:
        self.db = MagicMock(flush=AsyncMock())
        self.link = AsyncMock(return_value=frozenset())
        store = MagicMock()
        store.session_holds_user.side_effect = lambda _sid, account: account in held
        store.proven_within.return_value = True
        store.account_identity.side_effect = lambda _sid, account: {"user_id": account}
        store.list_accounts.return_value = [
            {"user_id": account, "email": f"{account}@example.test", "name": account}
            for account in held
        ]
        monkeypatch.setattr(auth_routes, "_session_manager", store)
        service = MagicMock(
            link=self.link,
            list_linked=AsyncMock(
                return_value=[
                    LinkedIdentity(
                        user_id=LINKED, email="linked@example.test", name=None, linked_at=utcnow()
                    )
                ]
            ),
        )
        monkeypatch.setattr(me_account, "IdentityLinkService", MagicMock(return_value=service))

        async def _providers(_db: Any, accounts: list[str]) -> dict[str, list[str]]:
            return {account: ["google"] for account in accounts}

        monkeypatch.setattr(me_account, "_sign_in_providers", _providers)

    async def link_to(self, target: str) -> Any:
        return await me_account.link_identity(
            me_account.IdentityLinkTarget(user_id=target),
            _request(),
            BackgroundTasks(),
            {"user_id": ME},
            self.db,
        )

    async def linkable(self) -> dict[str, dict[str, Any]]:
        answer = await me_account.list_identity_links(_request(), {"user_id": ME}, self.db)
        assert answer.signed_in_recently is True
        assert [item.user_id for item in answer.linked] == [LINKED]
        return {item.user_id: item.model_dump() for item in answer.linkable}


@pytest.fixture
def accounts(monkeypatch) -> Accounts:
    return Accounts(monkeypatch, [OTHER, ME, LINKED, THIRD])


def _refusal(exc: Any) -> tuple[Any, ...]:
    return (type(exc), exc.status_code, exc.error_code, exc.message)


@pytest.mark.asyncio
async def test_the_link_decides_the_target_only(monkeypatch, accounts) -> None:
    access = use_access(monkeypatch, {(OTHER, "default"): "allow"})

    assert (await accounts.link_to(OTHER)).status == "ok"

    accounts.link.assert_awaited_once()
    assert access.calls == [(OTHER, "default")]
    assert access.sessions == [accounts.db]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", NOT_ALLOWED)
async def test_a_target_that_is_not_allowed_is_one_that_is_not_signed_in(
    monkeypatch, accounts, outcome
) -> None:
    access = use_access(monkeypatch, {(OTHER, "default"): outcome}, default="allow")
    with pytest.raises(NotFoundException) as absent:
        await accounts.link_to("u-stranger")
    # An account that is not in the session is not decided at all.
    assert access.calls == []

    with structlog.testing.capture_logs() as events, pytest.raises(NotFoundException) as refused:
        await accounts.link_to(OTHER)

    assert _refusal(refused.value) == _refusal(absent.value)
    accounts.link.assert_not_awaited()
    assert _of(events, "host_profile_identity_link_refused") == [
        {
            "event": "host_profile_identity_link_refused",
            "log_level": "warning",
            "outcome": outcome,
        }
    ]


@pytest.mark.asyncio
async def test_a_target_whose_rows_cannot_be_read_is_not_linked_now(monkeypatch, accounts) -> None:
    use_access(monkeypatch, {(OTHER, "default"): "unavailable"}, default="allow")
    with pytest.raises(HostProfileAccessUnavailableError) as refused:
        await accounts.link_to(OTHER)
    assert (refused.value.status_code, refused.value.error_code) == (503, "AUTH-304")
    accounts.link.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_callers_own_id_is_not_decided(monkeypatch, accounts) -> None:
    access = use_access(monkeypatch)
    await accounts.link_to(ME)
    # The service refuses it, as before.
    accounts.link.assert_awaited_once()
    assert access.calls == []


# --- the list of linkable accounts ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_list_decides_each_linkable_account_once(monkeypatch, accounts) -> None:
    access = use_access(monkeypatch, default="allow")

    items = await accounts.linkable()

    assert access.calls == [(OTHER, "default"), (THIRD, "default")]
    assert access.sessions == [accounts.db, accounts.db]
    assert items == {
        account: {
            "user_id": account,
            "email": f"{account}@example.test",
            "name": account,
            "signed_in_recently": True,
            "providers": ["google"],
            "second_step_required": False,
        }
        for account in (OTHER, THIRD)
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", NOT_ALLOWED)
async def test_an_account_that_is_not_allowed_is_not_offered(
    monkeypatch, accounts, outcome
) -> None:
    use_access(monkeypatch, default="allow")
    everyone = await accounts.linkable()
    use_access(monkeypatch, {(OTHER, "default"): outcome}, default="allow")
    assert await accounts.linkable() == {THIRD: everyone[THIRD]}


@pytest.mark.asyncio
async def test_an_account_whose_rows_cannot_be_read_is_listed_as_not_linkable_now(
    monkeypatch, accounts
) -> None:
    use_access(monkeypatch, default="allow")
    everyone = await accounts.linkable()
    use_access(monkeypatch, {(OTHER, "default"): "unavailable"}, default="allow")
    assert await accounts.linkable() == {
        OTHER: {**everyone[OTHER], "signed_in_recently": False},
        THIRD: everyone[THIRD],
    }


@pytest.mark.asyncio
async def test_the_sign_in_policy_is_asked_for_the_kept_accounts_only(
    monkeypatch, accounts
) -> None:
    set_policy(monkeypatch, "all")
    judged: list[str] = []

    async def _verdict(identity: Any, _db: Any) -> Any:
        judged.append(identity["user_id"])
        return SimpleNamespace(full=True, verdict="full")

    monkeypatch.setattr(me_account, "session_verdict", _verdict)
    use_access(monkeypatch, {(OTHER, "default"): "refuse"}, default="allow")

    assert list(await accounts.linkable()) == [THIRD]
    assert judged == [THIRD]


# --- no profile ------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["decision", "rows"])
async def test_without_a_profile_nothing_is_asked(monkeypatch, callback, accounts, reader) -> None:
    use_profiles(monkeypatch)
    # Refused, or a failed read, if any of the three asked.
    asked = use_access(monkeypatch).calls if reader == "decision" else no_access_read(monkeypatch)

    assert list(await accounts.linkable()) == [OTHER, THIRD]
    assert (await accounts.link_to(OTHER)).status == "ok"
    store, _redis = _mock_session_manager_with_redis(_link_state("st1", ME))
    monkeypatch.setattr(auth_routes, "_session_manager", store)
    location, _events = await callback.run()

    assert location == "https://app.example.com/profile?linked=1"
    assert asked == []
    accounts.db.flush.assert_not_awaited()
    callback.db.flush.assert_not_awaited()
