"""The one-time question about service notices, on real Postgres (Issue #3324).

- Who is asked: no answer yet, or a "yes" to an earlier wording; never after a
  "no" or a "yes" to the current wording, never while notices are not offered,
  and once per wording version;
- what each way of closing it writes: a consent row with source ``prompt``,
  or none, and ``users.mcp_notice_prompt_seen_version`` only for a request
  that names the current version;
- the late answers, the ``users`` row lock, and the state going with the
  account;
- end to end: ``/auth/me``, ``POST /me/mcp-notices/prompt`` and ``GET``.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import app
from auth.dependencies import require_session_auth
from config.settings import get_settings
from db.base import get_db
from models.auth import User
from models.mcp_notice import McpNoticeConsent
from services import mcp_notice_service as svc
from services.user_deletion_service import delete_user_rows
from utils.exceptions import NotFoundException

V = svc.MCP_NOTICES_WORDING_VERSION
EARLIER = "2026-12"


def _new_user() -> User:
    user_id = f"mnp_{uuid4().hex[:12]}"
    return User(
        email=f"{user_id}@notice.invalid",
        user_id=user_id,
        name="Notice Prompt Test",
        role="user",
        is_initial_admin=False,
        auth_method="oauth",
        auth_provider="google",
    )


@pytest_asyncio.fixture(loop_scope="session")
async def user(db_session: AsyncSession) -> AsyncIterator[User]:
    row = _new_user()
    user_id = row.user_id
    db_session.add(row)
    await db_session.commit()
    yield row
    await db_session.rollback()
    await db_session.execute(delete(User).where(User.user_id == user_id))
    await db_session.commit()


@pytest.fixture
def enabled(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", True)


def _maker(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)


async def _set(db: AsyncSession, user_id: str, value: bool, version: str | None = V) -> None:
    await svc.record_mcp_notice_consent(
        db, user_id=user_id, value=value, wording_version=version if value else None
    )
    await db.commit()


async def _close(db: AsyncSession, user_id: str, answer, version: str | None = V):
    result = await svc.record_mcp_notice_prompt_outcome(
        db, user_id=user_id, answer=answer, wording_version=version
    )
    await db.commit()
    return result


async def _history(db: AsyncSession, user_id: str) -> list[tuple]:
    rows = await db.execute(
        select(McpNoticeConsent.value, McpNoticeConsent.source, McpNoticeConsent.wording_version)
        .where(McpNoticeConsent.user_id == user_id)
        .order_by(McpNoticeConsent.id)
    )
    return [tuple(row) for row in rows]


async def _seen(db: AsyncSession, user_id: str) -> str | None:
    return (
        await db.execute(select(User.mcp_notice_prompt_seen_version).where(User.user_id == user_id))
    ).scalar_one()


async def _asked(db: AsyncSession, user_id: str) -> str | None:
    db.expire_all()
    account = (await db.execute(select(User).where(User.user_id == user_id))).scalar_one()
    return await svc.mcp_notice_prompt_version(db, account)


# --- who is asked -------------------------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("answers", "asked"),
    [
        ([], True),
        ([(True, EARLIER)], True),
        ([(True, V)], False),
        ([(False, None)], False),
        ([(True, EARLIER), (False, None)], False),
        ([(False, None), (True, EARLIER)], True),
        ([(True, EARLIER), (True, V)], False),
    ],
    ids=["none", "old-yes", "yes", "no", "old-yes-no", "no-old-yes", "old-yes-yes"],
)
async def test_who_is_asked(db_session, user, enabled, answers, asked) -> None:
    user_id = user.user_id
    for value, version in answers:
        await _set(db_session, user_id, value, version)

    assert await _asked(db_session, user_id) == (V if asked else None)


@pytest.mark.asyncio(loop_scope="session")
async def test_nobody_is_asked_while_notices_are_not_offered(db_session, user, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", False)

    assert await _asked(db_session, user.user_id) is None


@pytest.mark.asyncio(loop_scope="session")
async def test_a_new_wording_asks_again_except_after_a_no(
    db_session, user, enabled, monkeypatch
) -> None:
    user_id = user.user_id
    await _close(db_session, user_id, "dismissed")
    assert await _asked(db_session, user_id) is None

    monkeypatch.setattr(svc, "MCP_NOTICES_WORDING_VERSION", "2099-01")
    assert await _asked(db_session, user_id) == "2099-01"

    await _close(db_session, user_id, "no", "2099-01")
    monkeypatch.setattr(svc, "MCP_NOTICES_WORDING_VERSION", "2099-02")
    assert await _asked(db_session, user_id) is None


# --- closing it ---------------------------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("before", [[], [(True, "settings", EARLIER)]], ids=["none", "old-yes"])
@pytest.mark.parametrize(
    ("answer", "written"),
    [("yes", [(True, "prompt", V)]), ("no", [(False, "prompt", None)]), ("dismissed", [])],
)
async def test_each_outcome_writes_its_row_and_is_asked_once(
    db_session, user, enabled, before, answer, written
) -> None:
    user_id = user.user_id
    for value, _, version in before:
        await _set(db_session, user_id, value, version)

    result = await _close(db_session, user_id, answer)

    assert result.recorded is bool(written)
    assert await _history(db_session, user_id) == before + written
    assert await _seen(db_session, user_id) == V
    assert await _asked(db_session, user_id) is None
    if answer == "dismissed":
        assert (result.state is None) is (not before)
    else:
        assert result.state is not None and result.state.source == "prompt"
        assert result.state.in_effect is (answer == "yes")


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("version", [EARLIER, None])
@pytest.mark.parametrize("answer", ["no", "dismissed"])
async def test_an_outdated_page_does_not_mark_the_current_wording_as_asked(
    db_session, user, enabled, answer, version
) -> None:
    user_id = user.user_id

    result = await _close(db_session, user_id, answer, version)

    assert await _seen(db_session, user_id) is None
    assert result.recorded is (answer == "no")
    assert await _history(db_session, user_id) == (
        [(False, "prompt", None)] if answer == "no" else []
    )
    assert await _asked(db_session, user_id) == (None if answer == "no" else V)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_late_yes_after_a_no_changes_nothing(db_session, user, enabled) -> None:
    user_id = user.user_id
    await _set(db_session, user_id, True, EARLIER)
    await _set(db_session, user_id, False)

    late = await _close(db_session, user_id, "yes")

    assert late.recorded is False and late.state is not None
    assert late.state.value is False and late.state.source == "settings"
    assert [row[0] for row in await _history(db_session, user_id)] == [True, False]
    assert await _seen(db_session, user_id) == V


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("version", [V, EARLIER])
async def test_a_no_withdraws_any_yes(db_session, user, enabled, version) -> None:
    user_id = user.user_id
    await _set(db_session, user_id, True, version)

    first = await _close(db_session, user_id, "no")
    again = await _close(db_session, user_id, "no")

    assert first.recorded is True and again.recorded is False
    assert again.state is not None and again.state.source == "prompt"
    assert await _history(db_session, user_id) == [
        (True, "settings", version),
        (False, "prompt", None),
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_yes_already_given_is_not_written_again(db_session, user, enabled) -> None:
    user_id = user.user_id
    await _set(db_session, user_id, True)

    late = await _close(db_session, user_id, "yes")

    assert late.recorded is False
    assert late.state is not None and late.state.in_effect is True
    assert await _history(db_session, user_id) == [(True, "settings", V)]


@pytest.mark.asyncio(loop_scope="session")
async def test_the_setting_can_be_changed_after_an_answer_in_the_prompt(
    db_session, user, enabled
) -> None:
    user_id = user.user_id
    await _close(db_session, user_id, "no")
    await _set(db_session, user_id, True)

    assert await _history(db_session, user_id) == [(False, "prompt", None), (True, "settings", V)]


@pytest.mark.asyncio(loop_scope="session")
async def test_parallel_answers_append_one_row(db_session, user) -> None:
    user_id = user.user_id

    async def _one() -> bool:
        async with _maker(db_session)() as session:
            return (await _close(session, user_id, "yes")).recorded

    outcomes = await asyncio.gather(*(_one() for _ in range(6)))

    assert outcomes.count(True) == 1
    assert await _history(db_session, user_id) == [(True, "prompt", V)]


@pytest.mark.asyncio(loop_scope="session")
async def test_the_answer_does_not_wait_on_a_row_that_references_the_user(db_session, user) -> None:
    """FOR NO KEY UPDATE, the lock of ``record_mcp_notice_consent``."""
    user_id = user.user_id
    async with _maker(db_session)() as holder:
        await holder.execute(
            select(User.user_id)
            .where(User.user_id == user_id)
            .with_for_update(read=True, key_share=True)
        )
        async with _maker(db_session)() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '500ms'"))
            result = await _close(writer, user_id, "yes")
        await holder.rollback()

    assert result.recorded is True
    assert await _seen(db_session, user_id) == V


@pytest.mark.asyncio(loop_scope="session")
async def test_a_missing_user_is_refused(db_session) -> None:
    with pytest.raises(NotFoundException):
        await svc.record_mcp_notice_prompt_outcome(
            db_session, user_id="mnp_nobody", answer="dismissed", wording_version=V
        )
    await db_session.rollback()


@pytest.mark.asyncio(loop_scope="session")
async def test_the_state_goes_with_the_account(db_session, user, enabled) -> None:
    """The same sign-in creating a new account later is asked again."""
    user_id, email = user.user_id, user.email
    await _close(db_session, user_id, "no")

    # The account deletion every erasure path ends in.
    await delete_user_rows(db_session, user_id)
    await db_session.commit()
    db_session.expunge_all()
    assert await _history(db_session, user_id) == []

    again = _new_user()
    again.user_id, again.email = user_id, email
    db_session.add(again)
    await db_session.commit()
    assert await _asked(db_session, user_id) == V


# --- end to end ---------------------------------------------------------------


@pytest.mark.asyncio(loop_scope="session")
async def test_auth_me_and_the_prompt_route(db_session, user, enabled) -> None:
    user_id = user.user_id
    principal = {"user_id": user_id, "email": user.email, "role": "user"}

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db_session

    async def _session() -> dict:
        return dict(principal, current_workspace_id=None)

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[require_session_auth] = _session
    url = "/api/v1/me/mcp-notices"
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            before = (await client.get("/api/v1/auth/me")).json()["user"]
            closed = await client.post(
                f"{url}/prompt", json={"answer": "dismissed", "wording_version": V}
            )
            after = (await client.get("/api/v1/auth/me")).json()["user"]
            answered = await client.post(
                f"{url}/prompt", json={"answer": "yes", "wording_version": V}
            )
            setting = (await client.get(url)).json()
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(require_session_auth, None)

    assert before["mcp_notice_prompt_version"] == V
    assert closed.status_code == 200, closed.text
    assert closed.json() == {
        "recorded": False,
        "mcp_notices": False,
        "answered": False,
        "source": None,
        "recorded_at": None,
    }
    assert after["mcp_notice_prompt_version"] is None
    assert answered.status_code == 200, answered.text
    assert answered.json()["recorded"] is True and answered.json()["mcp_notices"] is True
    assert setting["mcp_notices"] is True and setting["source"] == "prompt"
    assert await _history(db_session, user_id) == [(True, "prompt", V)]
