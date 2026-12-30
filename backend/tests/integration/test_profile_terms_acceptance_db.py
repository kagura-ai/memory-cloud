"""A terms re-acceptance on an additional host profile, on PostgreSQL (#3402).

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
import pytest_asyncio
from sqlalchemy import delete

from models.auth import User
from services.terms_service import TermsService
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST
from tests.auth._host_profiles import SECOND, use_profiles
from tests.integration._profile_session_paths import World
from tests.integration.test_email_signup_db import maker  # noqa: F401

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(monkeypatch, maker, async_engine) -> Any:  # noqa: F811
    world = World(monkeypatch, maker, async_engine)
    world.terms("2026-09")
    use_profiles(monkeypatch, dataclasses.replace(SECOND, terms_version="2026-10"))
    return world


async def _required(world: World, account: Any) -> dict[str, tuple[bool, bool]]:
    """Per profile: what the service says, and what the identity route reports."""
    said = {}
    for profile, host in (("default", DEFAULT_HOST), ("second", SECOND_HOST)):
        async with world.maker() as db:
            asked = await TermsService(db).acceptance_required(
                account.user_id, **({} if profile == "default" else {"host_profile": profile})
            )
        world.host = host
        reported = (await world.identity(account)).answer["user"]["terms_acceptance_required"]
        said[profile] = (asked, reported)
    return said


async def test_an_account_that_is_gone_is_not_named_there(world) -> None:
    """The request was admitted, then the account was deleted."""
    account = await world.account("owner")
    async with world.maker() as db:
        await db.execute(delete(User).where(User.user_id == account.user_id))
        await db.commit()

    world.host = SECOND_HOST
    answer = (await world.accept_terms(account, "2026-10")).answer

    assert "User not found" in str(answer)
    assert "owner" not in str(answer)


async def test_each_document_is_accepted_on_its_own(world) -> None:
    account = await world.account("owner")
    assert await _required(world, account) == {"default": (True, True), "second": (True, True)}

    world.host = SECOND_HOST
    accepted = await world.accept_terms(account, "2026-10")
    assert accepted.answer == {
        "version": "2026-10",
        "recorded": True,
        "terms_acceptance_required": False,
    }
    assert accepted.rows == [("2026-10", "reaccept", "second")]
    assert await _required(world, account) == {"default": (True, True), "second": (False, False)}

    world.host = DEFAULT_HOST
    accepted = await world.accept_terms(account, "2026-09")
    assert accepted.rows == [("2026-10", "reaccept", "second"), ("2026-09", "reaccept", None)]
    assert await _required(world, account) == {"default": (False, False), "second": (False, False)}
