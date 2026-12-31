"""Which workspace a web session has as its current one (#3400). No database.

On the default profile it is the account's own choice; on an additional host
profile it is the workspace of that profile and never the account's choice.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from auth import dependencies
from services import profile_workspace
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.auth._host_profiles import LISTED, SECOND, use_profiles

SOURCE = Path(__file__).resolve().parents[2] / "src" / "auth" / "dependencies.py"
OF_THE_ACCOUNT = uuid4()
OF_THE_PROFILE = uuid4()


@pytest.fixture
def reads(monkeypatch) -> SimpleNamespace:
    """The two reads, replaced."""
    account = AsyncMock(return_value=OF_THE_ACCOUNT)
    profile = AsyncMock(return_value=OF_THE_PROFILE)
    monkeypatch.setattr(dependencies, "_get_user_workspace_id", account)
    monkeypatch.setattr(profile_workspace, "owned_profile_workspace_id", profile)
    return SimpleNamespace(account=account, profile=profile)


@pytest.mark.parametrize("profiles", [(), (LISTED,)], ids=["empty", "listed"])
async def test_the_default_profile_asks_the_account(monkeypatch, reads, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    db: Any = object()
    nothing_to_read: Any = object()
    answer = await dependencies._session_workspace_id(nothing_to_read, "u-1", db)
    assert answer == OF_THE_ACCOUNT
    reads.account.assert_awaited_once_with("u-1", db)
    reads.profile.assert_not_awaited()


@pytest.mark.parametrize("found", [OF_THE_PROFILE, None])
async def test_an_additional_profile_asks_the_reader(monkeypatch, reads, found) -> None:
    use_profiles(monkeypatch, SECOND)
    reads.profile.return_value = found
    db: Any = object()
    answer = await dependencies._session_workspace_id(profile_request(SECOND_HOST), "u-1", db)
    assert answer == found
    reads.profile.assert_awaited_once_with(db, "u-1", host_profile="second")
    reads.account.assert_not_awaited()


async def test_the_default_host_asks_the_account_while_a_profile_is_enabled(
    monkeypatch, reads
) -> None:
    use_profiles(monkeypatch, SECOND)
    db: Any = object()
    answer = await dependencies._session_workspace_id(profile_request(DEFAULT_HOST), "u-1", db)
    assert answer == OF_THE_ACCOUNT
    reads.account.assert_awaited_once_with("u-1", db)
    reads.profile.assert_not_awaited()


def _calls_by_function(name: str) -> dict[str, int]:
    """Function of ``auth/dependencies.py`` -> its calls of ``name``."""
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    return dict(
        Counter(
            function.name
            for function in tree.body
            if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
            for node in ast.walk(function)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == name
        )
    )


def test_the_two_session_sites_use_it() -> None:
    assert _calls_by_function("_get_user_workspace_id") == {
        "_build_api_key_user_dict": 1,
        "_build_oauth_user_dict": 1,
        "_session_workspace_id": 1,
    }
    assert _calls_by_function("_session_workspace_id") == {
        "require_session_auth": 1,
        "get_user_from_api_key_or_session": 1,
    }
