"""The host profile decision of the account-link routes, on PostgreSQL (#3402).

With a profile listed and none enabled, the paths of
``test_profile_session_route_pins_db.py`` answer what they answer without a
profile, and three of them read the access rows of the account they name once.
The real rows then decide, and a failed read leaves the transaction usable.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from typing import Any

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import text

from models.account_host_profile import AccountHostProfile
from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration._profile_session_paths import PATHS, World
from tests.integration._sign_in_pins import shapes
from tests.integration.test_email_signup_db import maker  # noqa: F401
from tests.integration.test_profile_session_route_pins_db import EXPECTED

pytestmark = pytest.mark.asyncio(loop_scope="session")

LINK_FAILED = (303, "https://app.example.com/profile?error=link_failed")
READ = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]
#: The paths that read the access rows while a profile is listed, in full.
LISTED_STATEMENTS = {
    "provider link": [
        "SELECT users FOR UPDATE",
        *READ,
        "SELECT user_oauth_providers",
        "INSERT audit_logs",
        "INSERT user_oauth_providers",
    ],
    "identity links": [
        "SELECT identity_links",
        "SELECT user_oauth_providers",
        "SELECT users",
        *READ,
    ],
    "identity link": [
        *READ,
        "SELECT users FOR UPDATE",
        "SELECT pg_advisory_xact_lock",
        "SELECT identity_links",
        "INSERT audit_logs",
        "INSERT identity_links",
        "INSERT identity_links",
    ],
}


@pytest_asyncio.fixture(loop_scope="session")
async def world(monkeypatch, maker, async_engine) -> Any:  # noqa: F811
    world = World(monkeypatch, maker, async_engine)
    use_profiles(monkeypatch, LISTED)
    return world


async def _access_row(world: World, account: Any, profile: str) -> None:
    async with world.maker() as db:
        db.add(
            AccountHostProfile(
                user_id=account.user_id, host_profile=profile, state="active", started_via="signup"
            )
        )
        await db.commit()


@pytest.mark.parametrize("name", PATHS)
async def test_a_listed_profile_adds_one_access_read_at_three_places(world, name) -> None:
    empty = EXPECTED[name]

    listed = await PATHS[name](world)

    assert listed._replace(sql=empty.sql) == empty
    assert listed.sql == LISTED_STATEMENTS.get(name, empty.sql)
    # The literal is the list without a profile and one read, nothing else.
    without = list(listed.sql)
    if name in LISTED_STATEMENTS:
        at = without.index(READ[0])
        assert without[at : at + 3] == READ
        del without[at : at + 3]
    assert without == empty.sql
    reads = [sql for sql in world.statements if "account_host_profiles" in sql]
    assert len(reads) == (name in LISTED_STATEMENTS)
    assert shapes(reads) == READ[1:2] * len(reads)


async def test_real_rows_decide_the_three_places(world) -> None:
    owner, other = await world.account("owner"), await world.account("other")
    # Accounts of another profile only: they may not use the default one.
    await _access_row(world, owner, "elsewhere")
    await _access_row(world, other, "elsewhere")
    sid = world.session(other, owner)

    linked = await world.identity_link(owner, other, sid)
    assert linked.answer == EXPECTED["identity link, not in the session"].answer
    assert linked.rows == []
    assert (await world.identity_links(owner, sid)).answer["linkable"] == []
    started = await world.provider_link(owner, sid)
    assert (started.answer, started.rows) == (LINK_FAILED, [])

    await _access_row(world, owner, "default")
    await _access_row(world, other, "default")

    listed = await world.identity_links(owner, sid)
    assert listed.answer == EXPECTED["identity links"].answer
    started = await world.provider_link(owner, sid)
    assert (started.answer, started.rows) == (
        EXPECTED["provider link"].answer,
        EXPECTED["provider link"].rows,
    )
    linked = await world.identity_link(owner, other, sid)
    assert (linked.answer, linked.rows) == (
        EXPECTED["identity link"].answer,
        EXPECTED["identity link"].rows,
    )


async def test_a_failed_read_degrades_each_place_and_keeps_the_transaction(
    monkeypatch, world
) -> None:
    owner, other = await world.account("owner"), await world.account("other")
    sid = world.session(other, owner)

    async def _failing(db: Any, _user_id: str) -> dict[str, str]:
        # A statement the server refuses: only the SAVEPOINT is lost.
        await db.execute(text("SELECT 1 / 0"))
        raise AssertionError("not reached")

    monkeypatch.setattr("auth.host_profile_access._account_rows", _failing)
    # The policy reads the same session again after the failed read.
    monkeypatch.setattr("api.routes.me_account.verdict_needed", lambda: True)
    judged: list[str] = []

    async def _verdict(identity: Any, db: Any) -> Any:
        judged.append(await db.scalar(text("SELECT 'usable'")))
        return type("Verdict", (), {"full": True, "verdict": "full"})()

    monkeypatch.setattr("api.routes.me_account.session_verdict", _verdict)

    async def _once(call: Any) -> Any:
        with structlog.testing.capture_logs() as events:
            seen = await call
        failed = [e for e in events if e["event"] == "host_profile_access_read_failed"]
        assert len(failed) == 1
        return seen

    linked = await _once(world.identity_link(owner, other, sid))
    assert linked.answer[1:3] == (503, "AUTH-304")
    assert linked.rows == []

    empty = EXPECTED["identity links"].answer
    listed = await _once(world.identity_links(owner, sid))
    assert listed.answer == {
        **empty,
        "linkable": [{**empty["linkable"][0], "signed_in_recently": False}],
    }
    assert judged == ["usable"]

    started = await _once(world.provider_link(owner, sid))
    assert (started.answer, started.rows) == (LINK_FAILED, [])
