"""The delegated-credential flag follows the verified key, with the agent scope.

Every adapter that authenticates an API key calls
``set_agent_scope_from_verified``; every adapter that starts a new principal
calls ``set_agent_scope(None)``. The flag rides on both, so it cannot be left
over from another principal or disagree with the agent scope.
"""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from auth.agent_scope import get_agent_scope, set_agent_scope, set_agent_scope_from_verified
from auth.credential_delegation import (
    credential_delegated_as,
    credential_is_delegated,
    set_credential_delegated,
)


@pytest.fixture(autouse=True)
def _reset():
    set_agent_scope(None)
    yield
    set_agent_scope(None)


def _verified(*, issued_by: str | None, agent: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        issued_by_user_id=issued_by,
        agent_id=uuid4() if agent else None,
        agent_enforcement_mode="shadow" if agent else None,
        workspace_id=uuid4(),
    )


@pytest.mark.parametrize("agent", [False, True])
def test_a_key_issued_by_someone_else_marks_the_request(agent: bool) -> None:
    set_agent_scope_from_verified(_verified(issued_by="owner-1", agent=agent))
    assert credential_is_delegated() is True
    assert (get_agent_scope() is not None) is agent


@pytest.mark.parametrize("agent", [False, True])
def test_a_key_its_holder_issued_does_not(agent: bool) -> None:
    set_credential_delegated(True)  # left over
    set_agent_scope_from_verified(_verified(issued_by=None, agent=agent))
    assert credential_is_delegated() is False


def test_a_new_principal_clears_the_flag() -> None:
    set_agent_scope_from_verified(_verified(issued_by="owner-1"))
    set_agent_scope(None)
    assert credential_is_delegated() is False


def test_no_key_clears_the_flag() -> None:
    set_credential_delegated(True)
    set_agent_scope_from_verified(None)
    assert credential_is_delegated() is False


def test_a_check_for_another_key_restores_the_flag() -> None:
    with credential_delegated_as(True):
        assert credential_is_delegated() is True
    assert credential_is_delegated() is False


def test_the_sql_filter_lists_no_private_context_under_a_delegated_key() -> None:
    from services.identity_link_service import private_context_visible

    plain = str(private_context_visible("u-1").compile())
    assert "created_by" in plain
    set_credential_delegated(True)
    delegated = str(private_context_visible("u-1").compile())
    assert "created_by" not in delegated and "is_private" in delegated
