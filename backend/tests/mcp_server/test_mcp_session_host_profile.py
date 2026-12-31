"""An MCP session belongs to the host profile of the request that opened it (#3403).

The session manager alone. Named after the MCP session: the browser session
store has a file of its own, ``tests/auth/test_session_host_profile.py``.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from mcp_server.session import MCPSession, MCPSessionManager

pytestmark = pytest.mark.asyncio

ACCOUNT = "user-1"
WORKSPACE = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
MINTED = "mcp-0123456789abcdef"
LONG_AGO = datetime(2020, 1, 1)


async def _open(manager: MCPSessionManager, host_profile: str) -> MCPSession:
    """A session of ``ACCOUNT`` on ``host_profile``, last active long ago."""
    session = await manager.get_or_create_session(ACCOUNT, WORKSPACE, host_profile=host_profile)
    session.last_active_at = LONG_AGO
    return session


def _messages(caplog: pytest.LogCaptureFixture) -> list[tuple[str, str]]:
    return [(record.levelname, record.getMessage()) for record in caplog.records]


async def test_a_session_keeps_the_profile_of_the_request_that_opened_it() -> None:
    manager = MCPSessionManager()
    assert (await manager.get_or_create_session(ACCOUNT, WORKSPACE)).host_profile == "default"
    assert (await _open(manager, "second")).host_profile == "second"


@pytest.mark.parametrize(
    ("opened", "asked"), [("default", "second"), ("second", "default"), ("second", "third")]
)
async def test_a_request_of_another_profile_does_not_own_the_session(
    opened: str, asked: str
) -> None:
    manager = MCPSessionManager()
    session = await _open(manager, opened)
    answer = await manager.get_owned_session(
        session.session_id, ACCOUNT, WORKSPACE, host_profile=asked
    )
    assert answer == ("foreign", None)
    assert session.last_active_at == LONG_AGO
    assert manager._sessions == {session.session_id: session}


@pytest.mark.parametrize("profile", ["default", "second"])
async def test_the_owner_on_its_own_profile_owns_the_session(profile: str) -> None:
    manager = MCPSessionManager()
    session = await _open(manager, profile)
    answer = await manager.get_owned_session(
        session.session_id, ACCOUNT, WORKSPACE, host_profile=profile
    )
    assert answer == ("owned", session)
    assert session.last_active_at > LONG_AGO


async def test_a_lookup_without_a_profile_is_of_the_default_profile() -> None:
    manager = MCPSessionManager()
    session = await _open(manager, "second")
    assert await manager.get_owned_session(session.session_id, ACCOUNT, WORKSPACE) == (
        "foreign",
        None,
    )


async def test_a_profile_mismatch_logs_one_line_without_the_account(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = MCPSessionManager()
    sid = (await _open(manager, "default")).session_id
    caplog.clear()
    await manager.get_owned_session(sid, ACCOUNT, WORKSPACE, host_profile="second")
    assert _messages(caplog) == [
        (
            "WARNING",
            f"MCP session host profile mismatch: session={sid}, "
            "stored_profile=default, requested_profile=second",
        )
    ]
    assert ACCOUNT not in caplog.text


async def test_another_account_on_another_profile_gets_the_owner_line(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = MCPSessionManager()
    sid = (await _open(manager, "default")).session_id
    caplog.clear()
    answer = await manager.get_owned_session(sid, "user-2", WORKSPACE, host_profile="second")
    assert answer == ("foreign", None)
    assert _messages(caplog) == [
        (
            "WARNING",
            f"MCP session owner mismatch: session={sid}, owner=user-1, requester=user-2, "
            f"stored_workspace={WORKSPACE}, requested_workspace={WORKSPACE}",
        )
    ]


async def test_naming_a_held_session_from_another_profile_raises(
    caplog: pytest.LogCaptureFixture,
) -> None:
    manager = MCPSessionManager()
    session = await _open(manager, "default")
    sid = session.session_id
    caplog.clear()
    with pytest.raises(PermissionError) as refused:
        await manager.get_or_create_session(ACCOUNT, WORKSPACE, sid, host_profile="second")
    assert str(refused.value) == "Session host profile mismatch"
    assert session.last_active_at == LONG_AGO
    assert manager._sessions == {sid: session}
    assert _messages(caplog) == [
        (
            "WARNING",
            f"MCP session host profile mismatch: session={sid}, "
            "stored_profile=default, requested_profile=second",
        )
    ]


async def test_naming_a_held_session_from_its_own_profile_returns_it() -> None:
    manager = MCPSessionManager()
    session = await _open(manager, "second")
    again: Any = await manager.get_or_create_session(
        ACCOUNT, WORKSPACE, session.session_id, host_profile="second"
    )
    assert again is session
    assert session.last_active_at > LONG_AGO


async def test_a_readopted_session_takes_the_profile_of_its_request() -> None:
    manager = MCPSessionManager()
    session = await manager.get_or_create_session(ACCOUNT, WORKSPACE, MINTED, host_profile="second")
    assert (session.session_id, session.host_profile) == (MINTED, "second")
    assert manager._sessions == {MINTED: session}


async def test_an_ended_id_is_ended_on_every_profile() -> None:
    manager = MCPSessionManager()
    sid = (await _open(manager, "default")).session_id
    await manager.terminate_session(sid)
    answer = await manager.get_owned_session(sid, ACCOUNT, WORKSPACE, host_profile="second")
    assert answer == ("terminated", None)
    with pytest.raises(PermissionError) as refused:
        await manager.get_or_create_session(ACCOUNT, WORKSPACE, sid, host_profile="second")
    assert str(refused.value) == "Session was terminated"


async def test_an_idle_session_asked_for_from_another_profile_still_idles_out() -> None:
    manager = MCPSessionManager()
    session = await _open(manager, "default")
    await manager.get_owned_session(session.session_id, ACCOUNT, WORKSPACE, host_profile="second")
    await manager.cleanup_inactive_sessions(timeout_seconds=3600)
    assert manager._sessions == {}
