"""Settings with a fixed value in a workspace of a host profile (#3394). No database."""

from __future__ import annotations

from types import MappingProxyType
from typing import Any
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from models.auth import Workspace
from services import fixed_settings
from services.fixed_settings import (
    FIXED_CONTEXT_SETTINGS,
    assert_fixed_context_settings,
    assert_fixed_settings,
    fixed_violations,
)
from services.workspace_kind import assert_standard_workspace
from tests.integration._kind_checks import violating_value
from tests.services.test_workspace_kind import KindSession
from utils.exceptions import FixedSettingError

NAMES = list(FIXED_CONTEXT_SETTINGS)
VIOLATING = {name: violating_value(name) for name in NAMES}
STANDARD = Workspace(host_profile_id=None)
PROFILE = Workspace(host_profile_id="second")
UNUSABLE: Any = object()  # any use of the session fails


def test_the_table() -> None:
    assert dict(FIXED_CONTEXT_SETTINGS) == {
        "is_public": False,
        "resource_id": None,
        "is_private": True,
    }
    assert NAMES == ["is_public", "resource_id", "is_private"]
    table: Any = FIXED_CONTEXT_SETTINGS
    with pytest.raises(TypeError):
        table["is_public"] = True


@pytest.mark.parametrize("name", NAMES)
def test_one_setting(name: str) -> None:
    assert fixed_violations({name: FIXED_CONTEXT_SETTINGS[name]}) == ()
    assert fixed_violations({name: VIOLATING[name]}) == (name,)


def test_several_settings_keep_the_table_order() -> None:
    assert fixed_violations({}) == ()
    assert fixed_violations(dict(FIXED_CONTEXT_SETTINGS)) == ()
    assert fixed_violations(dict(reversed(VIOLATING.items()))) == tuple(NAMES)
    assert fixed_violations({"summary": "s", "sleep_mode": "skip"}) == ()


def test_a_value_is_compared_by_the_type_of_the_fixed_one(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {"flag": False, "nothing": None, "number": 30}
    monkeypatch.setattr(fixed_settings, "FIXED_CONTEXT_SETTINGS", MappingProxyType(table))
    assert fixed_violations({"flag": False, "nothing": "", "number": 30}) == ()
    assert fixed_violations({"nothing": None}) == ()
    assert fixed_violations({"flag": None}) == ("flag",)
    assert fixed_violations({"flag": 0}) == ("flag",)
    assert fixed_violations({"nothing": 0}) == ("nothing",)
    assert fixed_violations({"number": None}) == ("number",)


@pytest.mark.parametrize("workspace", [PROFILE, uuid4()], ids=["row", "id"])
@pytest.mark.parametrize("changes", [{}, dict(FIXED_CONTEXT_SETTINGS), {"summary": "s"}])
async def test_nothing_is_read_without_a_violation(workspace: Any, changes: dict[str, Any]) -> None:
    await assert_fixed_settings(UNUSABLE, workspace, changes)
    await assert_fixed_context_settings(UNUSABLE, uuid4(), changes)


async def test_a_loaded_row_needs_no_read() -> None:
    await assert_fixed_settings(UNUSABLE, STANDARD, VIOLATING)
    await assert_fixed_settings(UNUSABLE, MagicMock(), VIOLATING)
    with pytest.raises(FixedSettingError) as refused:
        await assert_fixed_settings(UNUSABLE, PROFILE, dict(reversed(VIOLATING.items())))
    assert refused.value.details == {
        "reason": "fixed_setting",
        "setting": NAMES[0],
        "settings": NAMES,
    }


@pytest.mark.parametrize("name", NAMES)
async def test_an_id_is_read_once_and_shares_the_memo(name: str) -> None:
    profile, standard = uuid4(), uuid4()
    db: Any = KindSession("second", None)
    for _ in range(2):
        with pytest.raises(FixedSettingError) as refused:
            await assert_fixed_settings(db, profile, {name: VIOLATING[name]})
        assert refused.value.details["settings"] == [name]
    await assert_standard_workspace(db, standard, action="member_add")
    await assert_fixed_settings(db, standard, {name: VIOLATING[name]})
    assert len(db.reads) == 2


async def test_a_context_id_resolves_its_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """A row added to the table reaches the callers that hold a context id only."""
    table = MappingProxyType({**FIXED_CONTEXT_SETTINGS, "turn_retention_days": None})
    monkeypatch.setattr(fixed_settings, "FIXED_CONTEXT_SETTINGS", table)
    changes = {"turn_retention_days": 30}

    profile: Any = KindSession(uuid4(), "second")
    with pytest.raises(FixedSettingError) as refused:
        await assert_fixed_context_settings(profile, uuid4(), changes)
    assert refused.value.details["settings"] == ["turn_retention_days"]
    assert [read.split(" FROM ")[0] for read in profile.reads] == [
        "SELECT contexts.workspace_id",
        "SELECT workspaces.host_profile_id",
    ]
    assert profile.unflushed == [True, True]

    standard: Any = KindSession(uuid4(), None)
    await assert_fixed_context_settings(standard, uuid4(), changes)
    assert len(standard.reads) == 2

    missing: Any = KindSession(None)
    await assert_fixed_context_settings(missing, uuid4(), changes)
    assert len(missing.reads) == 1
