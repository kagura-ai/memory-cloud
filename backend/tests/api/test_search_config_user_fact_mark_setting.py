"""#3095: a context's ``user_fact_mark`` setting (auto / off) on the search config.

The column, the schemas, :func:`stored_mark_setting`, the owner gate and its log
line, the REST route, the export and the MCP surfaces.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError

from models.config import CONTEXT_USER_FACT_MARK_VALUES, ContextSearchConfig
from models.schemas import (
    ContextSearchConfigResponse,
    ContextSearchConfigUpdate,
    ExportedSearchConfig,
)
from tests.api.test_context_fusion_setting import _get, _row
from utils.exceptions import AuthorizationError

_MODULE = "api.routes.context_search_config"
_MARK = "services.user_fact_mark.mark_enabled"
_PERM_LOG = "services.permission_service.logger"

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}

_CHANGE_EVENT = "user_fact_mark_setting_change"

# ------------------------------------------------------------------ model


def test_the_column_is_not_null_with_auto_as_default() -> None:
    column = ContextSearchConfig.__table__.c.user_fact_mark
    assert column.nullable is False
    assert column.server_default is not None
    assert column.server_default.arg == "auto"
    assert column.default is not None
    assert column.default.arg == "auto"
    assert CONTEXT_USER_FACT_MARK_VALUES == ("auto", "off")


def test_the_table_has_the_check() -> None:
    names = {c.name for c in ContextSearchConfig.__table__.constraints}
    assert "user_fact_mark_check" in names
    check = next(
        c for c in ContextSearchConfig.__table__.constraints if c.name == "user_fact_mark_check"
    )
    assert str(check.sqltext) == "user_fact_mark IN ('auto', 'off')"


# ---------------------------------------------------------------- schemas


def test_the_update_defaults_to_auto_and_leaves_it_unset():
    update = ContextSearchConfigUpdate(**_BASE)
    assert update.user_fact_mark == "auto"
    assert "user_fact_mark" not in update.model_dump(exclude_unset=True)
    assert ContextSearchConfigUpdate(**_BASE, user_fact_mark="off").user_fact_mark == "off"
    with pytest.raises(PydanticValidationError):
        ContextSearchConfigUpdate(**_BASE, user_fact_mark="on")


def test_the_response_field_defaults_to_auto():
    assert ContextSearchConfigResponse.model_fields["user_fact_mark"].default == "auto"


def test_an_older_export_parses_as_auto():
    doc = {**_BASE, "embedding_model": "text-embedding-3-small", "embedding_dimensions": 512}
    assert ExportedSearchConfig(**doc).user_fact_mark == "auto"
    assert ExportedSearchConfig(**doc, user_fact_mark="off").user_fact_mark == "off"


# ------------------------------------------------------------------- gate


def _perms(*, owner: bool) -> MagicMock:
    perms = MagicMock()
    perms.check_context_write = AsyncMock()
    perms.check_context_owner = AsyncMock(side_effect=None if owner else AuthorizationError())
    return perms


async def _gate(update: ContextSearchConfigUpdate, *, current: str, owner: bool):
    from services.permission_service import gate_user_fact_mark_change

    perms = _perms(owner=owner)
    with patch(_PERM_LOG) as log:
        out = await gate_user_fact_mark_change(perms, "u-1", uuid4(), update, current=current)
    return out, perms, log


@pytest.mark.asyncio
async def test_an_omitted_field_passes_the_gate_unchecked():
    update = ContextSearchConfigUpdate(**_BASE)
    out, perms, _ = await _gate(update, current="off", owner=False)
    assert out is update
    perms.check_context_owner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["auto", "off"])
async def test_the_stored_value_from_an_editor_is_dropped_unchecked(stored):
    update = ContextSearchConfigUpdate(**{**_BASE, "use_rerank": True}, user_fact_mark=stored)
    out, perms, _ = await _gate(update, current=stored, owner=False)
    perms.check_context_owner.assert_not_awaited()
    assert "user_fact_mark" not in out.model_fields_set
    assert out.use_rerank is True


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [("auto", "off"), ("off", "auto")])
@pytest.mark.parametrize("mark", [True, False])
async def test_an_editor_cannot_change_it_whatever_the_deployment_says(stored, requested, mark):
    from services.permission_service import USER_FACT_MARK_OWNER_ONLY_MESSAGE

    update = ContextSearchConfigUpdate(**_BASE, user_fact_mark=requested)
    with patch(_MARK, return_value=mark), pytest.raises(AuthorizationError) as exc:
        await _gate(update, current=stored, owner=False)
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.message == USER_FACT_MARK_OWNER_ONLY_MESSAGE
    assert exc.value.message == (
        "Only the context owner or a workspace owner/admin can change user_fact_mark"
    )
    assert exc.value.reason == "user_fact_mark_owner_only"


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [("auto", "off"), ("off", "auto")])
async def test_an_owner_changes_it_and_the_gate_logs_nothing(stored, requested):
    update = ContextSearchConfigUpdate(**_BASE, user_fact_mark=requested)
    out, perms, log = await _gate(update, current=stored, owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert out.user_fact_mark == requested
    assert "user_fact_mark" in out.model_fields_set
    assert log.info.call_args_list == []


def test_the_log_helper_writes_one_line_for_a_carried_field():
    from services.permission_service import log_user_fact_mark_change

    context_id = uuid4()
    with patch(_PERM_LOG) as log:
        log_user_fact_mark_change(
            ContextSearchConfigUpdate(**_BASE, user_fact_mark="off"),
            user_id="u-1",
            context_id=context_id,
        )
        log_user_fact_mark_change(
            ContextSearchConfigUpdate(**_BASE), user_id="u-1", context_id=context_id
        )
    assert [c.args for c in log.info.call_args_list] == [(_CHANGE_EVENT,)]
    assert log.info.call_args.kwargs == {
        "context_id": str(context_id),
        "user_id": "u-1",
        "value": "off",
    }


# ------------------------------------------------------------------- REST


def _stored(*, mark: str = "auto", lane: bool = False, chunks: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        content_chunks_enabled=chunks,
        user_facts_lane=lane,
        user_fact_mark=mark,
        semantic_weight=0.6,
        bm25_weight=0.4,
        fetch_factor=3,
        use_rerank=False,
        reranker_provider="voyage",
        reranker_model="rerank-2",
        reinforce_enabled=True,
        reinforce_max_boost=0.15,
        reinforce_require_host_arbitration=False,
        routing_mode="off",
    )


async def _put(
    update: ContextSearchConfigUpdate,
    *,
    stored: SimpleNamespace,
    owner: bool,
    mark_on: bool = True,
    order: list[str] | None = None,
    update_error: BaseException | None = None,
    chunk_gate: AsyncMock | None = None,
):
    from api.routes.context_search_config import update_context_search_config

    order = order if order is not None else []
    perms = _perms(owner=owner)
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=stored)

    async def write(_ctx, data):
        order.append("update")
        if update_error is not None:
            raise update_error
        return data

    repo.update = AsyncMock(side_effect=write)
    patches = [
        patch(_MARK, return_value=mark_on),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.build_search_config_response", AsyncMock(return_value=None)),
    ]
    if chunk_gate is not None:
        patches.append(patch(f"{_MODULE}.gate_content_chunks_change", chunk_gate))
    for p in patches:
        p.start()
    log = patch(_PERM_LOG).start()
    log.info.side_effect = lambda event, **kw: order.append(event)
    try:
        await update_context_search_config(uuid4(), update, {"user_id": "u-1"}, db=AsyncMock())
    finally:
        patch.stopall()
    return perms, repo, order


def _changes(order: list[str]) -> int:
    return order.count(_CHANGE_EVENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [("auto", "off"), ("off", "auto")])
async def test_rest_an_editor_changing_it_is_refused(stored, requested):
    order: list[str] = []
    with pytest.raises(AuthorizationError) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_fact_mark=requested),
            stored=_stored(mark=stored),
            owner=False,
            order=order,
        )
    assert exc.value.status_code == 403
    assert "user_fact_mark" in exc.value.message
    assert "update" not in order
    assert _changes(order) == 0


@pytest.mark.asyncio
async def test_rest_an_owner_change_is_written_then_logged_once():
    order: list[str] = []
    perms, repo, order = await _put(
        ContextSearchConfigUpdate(**_BASE, user_fact_mark="off"),
        stored=_stored(),
        owner=True,
        order=order,
    )
    applied = repo.update.await_args.args[1]
    assert applied.user_fact_mark == "off"
    assert "user_fact_mark" in applied.model_fields_set
    assert _changes(order) == 1
    assert order.index("update") < order.index(_CHANGE_EVENT)


@pytest.mark.asyncio
async def test_rest_a_failed_write_logs_no_change():
    from fastapi import HTTPException

    order: list[str] = []
    with pytest.raises(HTTPException) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_fact_mark="off"),
            stored=_stored(),
            owner=True,
            order=order,
            update_error=ValueError("no config row"),
        )
    assert exc.value.status_code == 404
    assert "update" in order
    assert _changes(order) == 0


@pytest.mark.asyncio
async def test_rest_a_refusal_of_the_chunk_gate_logs_no_change():
    from utils.exceptions import QuotaExceededError

    order: list[str] = []
    chunk_gate = AsyncMock(side_effect=QuotaExceededError("at the cap"))
    with pytest.raises(QuotaExceededError):
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_fact_mark="off", content_chunks_enabled=True),
            stored=_stored(),
            owner=True,
            order=order,
            chunk_gate=chunk_gate,
        )
    chunk_gate.assert_awaited_once()
    assert "update" not in order
    assert _changes(order) == 0


@pytest.mark.asyncio
async def test_rest_the_stored_value_logs_no_change():
    perms, repo, order = await _put(
        ContextSearchConfigUpdate(**{**_BASE, "use_rerank": True}, user_fact_mark="off"),
        stored=_stored(mark="off"),
        owner=False,
    )
    perms.check_context_owner.assert_not_awaited()
    assert "user_fact_mark" not in repo.update.await_args.args[1].model_fields_set
    assert _changes(order) == 0


@pytest.mark.asyncio
async def test_rest_one_request_turns_the_lane_on_with_the_mark_off():
    perms, repo, _ = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane=True, user_fact_mark="off"),
        stored=_stored(lane=False),
        owner=True,
        mark_on=True,
    )
    repo.update.assert_awaited_once()
    applied = repo.update.await_args.args[1]
    assert applied.user_facts_lane is True and applied.user_fact_mark == "off"
    assert {"user_facts_lane", "user_fact_mark"} <= applied.model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("mark_on", [True, False])
async def test_rest_it_is_accepted_while_the_lane_is_off(mark_on):
    _, repo, _ = await _put(
        ContextSearchConfigUpdate(**_BASE, user_fact_mark="off"),
        stored=_stored(lane=False),
        owner=True,
        mark_on=mark_on,
    )
    assert repo.update.await_args.args[1].user_fact_mark == "off"


@pytest.mark.asyncio
async def test_rest_an_editors_refusal_comes_before_the_chunk_gate():
    chunk_gate = AsyncMock(side_effect=lambda *a, **kw: a[3])
    with pytest.raises(AuthorizationError) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_fact_mark="off", content_chunks_enabled=True),
            stored=_stored(),
            owner=False,
            chunk_gate=chunk_gate,
        )
    assert "user_fact_mark" in exc.value.message
    chunk_gate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["auto", "off"])
async def test_rest_get_reports_the_stored_value(stored):
    response = await _get(_row(user_fact_mark=stored), deployment="weighted")
    assert response.model_dump(mode="json")["user_fact_mark"] == stored


@pytest.mark.asyncio
async def test_rest_get_of_a_row_without_the_attribute_reads_auto():
    response = await _get(_row(), deployment="weighted")
    assert response.user_fact_mark == "auto"


# ------------------------------------------------------------------ reset


@pytest.mark.asyncio
async def test_reset_to_default_leaves_the_setting_out():
    """(guard) A reset does not name the field, so a stored ``off`` is kept."""
    from repositories.config_repository import ContextSearchConfigRepository

    repo = ContextSearchConfigRepository(AsyncMock())
    repo.update = AsyncMock(return_value=SimpleNamespace())
    await repo.reset_to_default(uuid4())
    await repo.reset_to_default(uuid4(), reset_content_chunks=True, reset_user_facts_lane=True)
    for call in repo.update.await_args_list:
        assert "user_fact_mark" not in call.args[1].model_fields_set


@pytest.mark.asyncio
@pytest.mark.parametrize("mark_on", [True, False])
async def test_reset_by_an_editor_of_a_context_set_to_off_is_not_refused(mark_on):
    """(guard) The reset keeps the field, so it is not a change of it."""
    from api.routes.context_search_config import reset_context_search_config

    perms = _perms(owner=False)
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=_stored(mark="off", lane=False))
    repo.reset_to_default = AsyncMock(return_value=SimpleNamespace())
    with (
        patch(_MARK, return_value=mark_on),
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.build_search_config_response", AsyncMock(return_value=None)),
    ):
        await reset_context_search_config(uuid4(), {"user_id": "u-1"}, db=AsyncMock())
    perms.check_context_owner.assert_not_awaited()
    repo.reset_to_default.assert_awaited_once()


# ----------------------------------------------------------------- export


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["auto", "off"])
async def test_the_export_carries_the_stored_value(stored):
    from services.context_service import ContextService
    from tests.services.test_context_export import USER, _cfg, _ctx, _db_with, _patch_perm

    cfg = _cfg()
    cfg.user_fact_mark = stored
    ctx = _ctx(is_private=True)
    perm_patch, _ = _patch_perm(ctx)
    with perm_patch:
        out = await ContextService(_db_with([], cfg)).export_context(
            USER, ctx.id, key_workspace_id=None
        )
    assert out.search_config is not None
    assert out.search_config.user_fact_mark == stored


# -------------------------------------------------------------------- MCP


async def _mcp_update(
    args: dict,
    *,
    stored: SimpleNamespace,
    owner: bool = True,
    mark_on: bool = True,
    order: list[str] | None = None,
):
    import json

    from mcp_server.tools.search_config import handle_update_search_config

    order = order if order is not None else []
    db = MagicMock()
    db.rollback = AsyncMock()

    async def fake_get_db():
        yield db

    perms = _perms(owner=owner)
    repo = MagicMock()
    repo.get_by_context = AsyncMock(return_value=stored)

    async def write(_ctx, data):
        order.append("update")
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(stored, key, value)
        return stored

    repo.update = AsyncMock(side_effect=write)
    with (
        patch(_MARK, return_value=mark_on),
        patch("db.base.get_db", new=fake_get_db),
        patch("services.permission_service.PermissionService", return_value=perms),
        patch("repositories.config_repository.ContextSearchConfigRepository", return_value=repo),
        patch("mcp_server.tools.search_config._log_tool_usage", AsyncMock()),
        patch(_PERM_LOG) as log,
    ):
        log.info.side_effect = lambda event, **kw: order.append(event)
        result = await handle_update_search_config(
            {"context_id": str(uuid4()), **args}, "user-1", uuid4()
        )
    return json.loads(result[0].text), perms, repo, db, order


@pytest.mark.asyncio
async def test_mcp_an_omitted_argument_is_not_sent():
    payload, _, repo, _, order = await _mcp_update({"use_rerank": True}, stored=_stored(mark="off"))
    assert payload["status"] == "success"
    assert "user_fact_mark" not in repo.update.await_args.args[1].model_fields_set
    assert payload["config"]["user_fact_mark"] == "off"
    assert _changes(order) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [("auto", "off"), ("off", "auto")])
async def test_mcp_an_owner_change_is_applied_reported_and_logged_after_the_write(
    stored, requested
):
    payload, perms, repo, _, order = await _mcp_update(
        {"user_fact_mark": requested}, stored=_stored(mark=stored)
    )
    assert payload["status"] == "success"
    perms.check_context_owner.assert_awaited_once()
    assert repo.update.await_args.args[1].user_fact_mark == requested
    assert payload["config"]["user_fact_mark"] == requested
    assert _changes(order) == 1
    assert order.index("update") < order.index(_CHANGE_EVENT)


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "requested"), [("auto", "off"), ("off", "auto")])
@pytest.mark.parametrize("mark_on", [True, False])
async def test_mcp_an_editor_change_is_refused(stored, requested, mark_on):
    payload, _, repo, db, order = await _mcp_update(
        {"user_fact_mark": requested}, stored=_stored(mark=stored), owner=False, mark_on=mark_on
    )
    assert payload["error"] == "permission_denied"
    assert payload["message"] == (
        "Only the context owner or a workspace owner/admin can change user_fact_mark"
    )
    assert payload["required_role"] == "owner"
    assert payload["help"] == (
        "Ask the context owner or a workspace owner/admin to change user_fact_mark. "
        "Other search settings need only editor access."
    )
    repo.update.assert_not_awaited()
    db.rollback.assert_awaited()
    assert _changes(order) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", ["auto", "off"])
async def test_mcp_an_editor_sending_the_stored_value_is_a_no_op(stored):
    payload, perms, repo, _, order = await _mcp_update(
        {"user_fact_mark": stored, "use_rerank": True}, stored=_stored(mark=stored), owner=False
    )
    assert payload["status"] == "success"
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert "user_fact_mark" not in applied.model_fields_set
    assert applied.use_rerank is True
    assert _changes(order) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["on", "", "AUTO"])
async def test_mcp_an_invalid_value_is_refused(value):
    payload, perms, repo, _, _ = await _mcp_update(
        {"user_fact_mark": value}, stored=_stored(), owner=True
    )
    assert payload["error"] == "invalid_search_config"
    perms.check_context_owner.assert_not_awaited()
    repo.update.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_one_call_turns_the_lane_on_with_the_mark_off():
    payload, _, repo, _, _ = await _mcp_update(
        {"user_facts_lane": True, "user_fact_mark": "off"}, stored=_stored(lane=False)
    )
    assert payload["status"] == "success"
    repo.update.assert_awaited_once()
    applied = repo.update.await_args.args[1]
    assert applied.user_facts_lane is True and applied.user_fact_mark == "off"
    assert payload["config"]["user_fact_mark"] == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize(("stored", "expected"), [("off", "off"), ("auto", "auto"), (None, "auto")])
async def test_get_context_info_reports_the_stored_setting(stored, expected):
    from tests.api.test_context_fusion_setting import _context_info, _info_row

    row = _info_row("auto")
    if stored is not None:
        row.user_fact_mark = stored
    config = await _context_info(row, deployment="weighted")
    assert config["user_fact_mark"] == expected


@pytest.mark.asyncio
async def test_get_context_info_without_a_config_row_reads_auto():
    from tests.api.test_context_fusion_setting import _context_info

    config = await _context_info(None, deployment="weighted")
    assert config["user_fact_mark"] == "auto"


def test_the_tool_schema_offers_the_setting():
    from mcp_server.tools._definitions import get_tool_definitions

    tool = next(t for t in get_tool_definitions() if t["name"] == "update_search_config")
    prop = tool["inputSchema"]["properties"]["user_fact_mark"]
    assert prop["type"] == "string"
    assert prop["enum"] == ["auto", "off"]
    assert "user_fact_mark" not in tool["inputSchema"].get("required", [])
    assert "user_facts_lane, user_fact_mark, user_fact_mark_state?}" in tool["description"]
    assert "changing content_chunks_enabled or user_fact_mark" in tool["description"]
