"""#3245: the caps of a context's user facts lane on the search config.

The columns and their CHECKs, the schemas, the owner gate, the REST PUT and
reset, the export, ``get_context_info``'s ``stats.user_facts_lane`` and the
reworded texts. The lane's own cut is pinned in
tests/services/test_user_facts_lane.py, the MCP reply's fit in
tests/mcp_server/test_recall_envelope.py, the database side in
tests/integration/test_3245_lane_caps_db.py.
"""

from __future__ import annotations

import contextlib
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError as PydanticValidationError

from models.config import ContextSearchConfig
from models.schemas import (
    ContextSearchConfigResponse,
    ContextSearchConfigUpdate,
    ExportedSearchConfig,
)
from tests.api.test_context_fusion_setting import _get, _row
from tests.api.test_search_config_user_fact_mark_setting import _BASE, _perms, _put, _stored
from tests.api.test_sleep_job_switch_settings import (
    _NOT_OWN,
    _no_agent,  # noqa: F401 — autouse fixture: every test starts on the person's own credential
)
from utils.exceptions import AuthorizationError

REPO = Path(__file__).resolve().parents[3]
_MODULE = "api.routes.context_search_config"
_CAPS = ("user_facts_lane_rows", "user_facts_lane_chars")

# ------------------------------------------------------------------ model


@pytest.mark.parametrize("name", _CAPS)
def test_the_columns_are_nullable_without_a_default(name):
    column = ContextSearchConfig.__table__.c[name]
    assert column.nullable is True
    assert column.server_default is None
    assert column.default is None


def test_the_column_types():
    table = ContextSearchConfig.__table__
    assert type(table.c.user_facts_lane_rows.type).__name__ == "SmallInteger"
    assert type(table.c.user_facts_lane_chars.type).__name__ == "Integer"


def test_the_table_has_both_checks():
    checks = {
        c.name: str(c.sqltext)
        for c in ContextSearchConfig.__table__.constraints
        if hasattr(c, "sqltext")
    }
    assert checks["user_facts_lane_rows_range"] == (
        "user_facts_lane_rows IS NULL OR (user_facts_lane_rows >= 1 AND user_facts_lane_rows <= 20)"
    )
    assert checks["user_facts_lane_chars_range"] == (
        "user_facts_lane_chars IS NULL OR "
        "(user_facts_lane_chars >= 500 AND user_facts_lane_chars <= 20000)"
    )


def test_the_migration_literals_match_the_model():
    """The f87 CHECK literals are the model's, byte for byte."""
    source = (REPO / "backend/alembic/versions/f87_3245_lane_caps.py").read_text()
    flat = re.sub(r'"\s*\n\s*"', "", source)
    for constraint in ContextSearchConfig.__table__.constraints:
        if constraint.name in ("user_facts_lane_rows_range", "user_facts_lane_chars_range"):
            assert f"CHECK ({constraint.sqltext}) NOT VALID" in flat


# ---------------------------------------------------------------- schemas


def test_the_update_leaves_the_caps_unset_by_default():
    update = ContextSearchConfigUpdate(**_BASE)
    assert update.user_facts_lane_rows is None and update.user_facts_lane_chars is None
    dumped = update.model_dump(exclude_unset=True)
    assert not set(_CAPS) & set(dumped)


@pytest.mark.parametrize(
    ("field", "good", "bad"),
    [
        ("user_facts_lane_rows", [1, 5, 20], [0, 21, -1]),
        ("user_facts_lane_chars", [500, 4000, 20000], [499, 20001, 0]),
    ],
)
def test_the_update_ranges(field, good, bad):
    for value in good:
        assert getattr(ContextSearchConfigUpdate(**_BASE, **{field: value}), field) == value
    for value in bad:
        with pytest.raises(PydanticValidationError):
            ContextSearchConfigUpdate(**_BASE, **{field: value})


def test_an_explicit_null_is_carried_as_set():
    update = ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=None)
    assert update.model_dump(exclude_unset=True)["user_facts_lane_rows"] is None


def test_the_response_fields_default_to_null():
    for name in _CAPS:
        assert ContextSearchConfigResponse.model_fields[name].default is None


def test_an_older_export_parses_and_a_new_one_round_trips():
    doc = {**_BASE, "embedding_model": "text-embedding-3-small", "embedding_dimensions": 512}
    older = ExportedSearchConfig(**doc)
    assert older.user_facts_lane_rows is None and older.user_facts_lane_chars is None
    newer = ExportedSearchConfig(**doc, user_facts_lane_rows=5, user_facts_lane_chars=4000)
    again = ExportedSearchConfig.model_validate(json.loads(newer.model_dump_json()))
    assert again == newer
    assert (again.user_facts_lane_rows, again.user_facts_lane_chars) == (5, 4000)


# ------------------------------------------------------------------- gate


async def _gate(update, *, current, owner: bool):
    from services.permission_service import gate_lane_settings_change

    perms = _perms(owner=owner)
    out = await gate_lane_settings_change(perms, "u-1", uuid4(), update, current=current)
    return out, perms


def _caps(rows=None, chars=None) -> SimpleNamespace:
    return SimpleNamespace(user_facts_lane_rows=rows, user_facts_lane_chars=chars)


@pytest.mark.asyncio
async def test_an_update_without_the_caps_passes_unchecked():
    update = ContextSearchConfigUpdate(**_BASE)
    out, perms = await _gate(update, current=_caps(5, 4000), owner=False)
    assert out is update
    perms.check_context_owner.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "sent"),
    [
        (_caps(5, 4000), {"user_facts_lane_rows": 5}),
        (_caps(5, 4000), {"user_facts_lane_rows": 5, "user_facts_lane_chars": 4000}),
        (_caps(), {"user_facts_lane_rows": None}),
        (None, {"user_facts_lane_chars": None}),
    ],
    ids=["one-stored", "both-stored", "null-on-null", "no-row"],
)
async def test_the_stored_value_from_an_editor_is_dropped_unchecked(current, sent):
    update = ContextSearchConfigUpdate(**{**_BASE, "use_rerank": True}, **sent)
    out, perms = await _gate(update, current=current, owner=False)
    perms.check_context_owner.assert_not_awaited()
    assert not set(_CAPS) & out.model_fields_set
    assert out.use_rerank is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("current", "sent"),
    [
        (_caps(), {"user_facts_lane_rows": 5}),
        (_caps(5), {"user_facts_lane_rows": None}),
        (_caps(5, 4000), {"user_facts_lane_rows": 5, "user_facts_lane_chars": 3000}),
        (None, {"user_facts_lane_chars": 500}),
    ],
    ids=["set", "clear", "one-of-two", "no-row"],
)
async def test_an_editor_changing_a_cap_is_refused(current, sent):
    from services.permission_service import LANE_SETTINGS_OWNER_ONLY_MESSAGE

    with pytest.raises(AuthorizationError) as exc:
        await _gate(ContextSearchConfigUpdate(**_BASE, **sent), current=current, owner=False)
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTH-101"
    assert exc.value.reason == "lane_settings_owner_only"
    assert exc.value.message == LANE_SETTINGS_OWNER_ONLY_MESSAGE


@pytest.mark.asyncio
async def test_an_owner_changes_one_cap_and_the_stored_one_is_dropped():
    update = ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5, user_facts_lane_chars=4000)
    out, perms = await _gate(update, current=_caps(2, 4000), owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert out.user_facts_lane_rows == 5
    assert "user_facts_lane_rows" in out.model_fields_set
    assert "user_facts_lane_chars" not in out.model_fields_set


@pytest.mark.asyncio
async def test_an_owner_clears_a_cap_with_null():
    update = ContextSearchConfigUpdate(**_BASE, user_facts_lane_chars=None)
    out, perms = await _gate(update, current=_caps(chars=4000), owner=True)
    perms.check_context_owner.assert_awaited_once()
    assert out.model_dump(exclude_unset=True)["user_facts_lane_chars"] is None


@pytest.mark.asyncio
async def test_a_mock_row_reads_as_no_cap():
    """A test double's attribute that is not an int counts as NULL."""
    update = ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=None)
    out, perms = await _gate(update, current=MagicMock(), owner=False)
    perms.check_context_owner.assert_not_awaited()
    assert "user_facts_lane_rows" not in out.model_fields_set


# ------------------------------------------------------------------- REST


@pytest.fixture(autouse=True)
def history():
    """#3245 (PR 2): the operation-history event the PUT queues for a real
    change of a lane setting. Patched: the session here is a mock."""
    with patch("api.routes.context_search_config.record_operation") as record:
        yield record


def _stored_caps(rows=None, chars=None) -> SimpleNamespace:
    stored = _stored()
    stored.user_facts_lane_rows = rows
    stored.user_facts_lane_chars = chars
    return stored


@pytest.mark.asyncio
async def test_rest_an_editor_changing_a_cap_is_refused_before_the_chunk_gate():
    chunk_gate = AsyncMock(side_effect=lambda *a, **kw: a[3])
    order: list[str] = []
    with pytest.raises(AuthorizationError) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5),
            stored=_stored_caps(),
            owner=False,
            order=order,
            chunk_gate=chunk_gate,
        )
    assert exc.value.reason == "lane_settings_owner_only"
    chunk_gate.assert_not_awaited()
    assert "update" not in order


@pytest.mark.asyncio
async def test_rest_an_owner_change_is_written():
    _, repo, _ = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=10, user_facts_lane_chars=4000),
        stored=_stored_caps(),
        owner=True,
    )
    applied = repo.update.await_args.args[1]
    assert (applied.user_facts_lane_rows, applied.user_facts_lane_chars) == (10, 4000)
    assert set(_CAPS) <= applied.model_fields_set


@pytest.mark.asyncio
async def test_rest_the_stored_value_from_an_editor_is_a_no_op():
    perms, repo, _ = await _put(
        ContextSearchConfigUpdate(**{**_BASE, "use_rerank": True}, user_facts_lane_rows=10),
        stored=_stored_caps(rows=10),
        owner=False,
    )
    perms.check_context_owner.assert_not_awaited()
    applied = repo.update.await_args.args[1]
    assert "user_facts_lane_rows" not in applied.model_fields_set
    assert applied.use_rerank is True


@pytest.mark.asyncio
async def test_rest_an_owner_clears_a_cap_with_null():
    _, repo, _ = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=None),
        stored=_stored_caps(rows=10),
        owner=True,
    )
    assert (
        repo.update.await_args.args[1].model_dump(exclude_unset=True)["user_facts_lane_rows"]
        is None
    )


@pytest.mark.asyncio
async def test_rest_a_real_cap_change_writes_one_history_event(history):
    _, _, order = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5, user_facts_lane_chars=4000),
        stored=_stored_caps(chars=4000),
        owner=True,
    )
    history.assert_called_once()
    kwargs = history.call_args.kwargs
    assert kwargs["operation"] == "context.updated"
    assert kwargs["actor_user_id"] == "u-1"
    assert kwargs["target_id"] == kwargs["context_id"]
    # The stored chars cap was dropped by the gate: only the rows cap changed.
    assert kwargs["changed_fields"] == ["user_facts_lane_rows"]
    assert "update" in order


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False], ids=["owner", "editor"])
async def test_rest_sending_the_stored_caps_writes_no_history_event(history, owner):
    await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=10, user_facts_lane_chars=None),
        stored=_stored_caps(rows=10),
        owner=owner,
    )
    history.assert_not_called()


@pytest.mark.asyncio
async def test_rest_a_refused_change_writes_no_history_event(history):
    with pytest.raises(AuthorizationError):
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5),
            stored=_stored_caps(),
            owner=False,
        )
    history.assert_not_called()


@pytest.mark.asyncio
async def test_rest_get_reports_the_stored_caps():
    response = await _get(
        _row(user_facts_lane_rows=5, user_facts_lane_chars=4000), deployment="rrf"
    )
    body = response.model_dump(mode="json")
    assert (body["user_facts_lane_rows"], body["user_facts_lane_chars"]) == (5, 4000)
    plain = (await _get(_row(), deployment="rrf")).model_dump(mode="json")
    assert plain["user_facts_lane_rows"] is None and plain["user_facts_lane_chars"] is None


# ------------------------------------------- lane_settings_can_change (#3245)


def test_the_response_field_defaults_to_false():
    field = ContextSearchConfigResponse.model_fields["lane_settings_can_change"]
    assert field.default is False
    assert "lane_settings_owner_only" in (field.description or "")


async def _responses_as(*, owner: bool, lane_check=None):
    """GET, PUT (no lane field) and reset, answered for an owner or an editor."""
    from api.routes.context_search_config import (
        get_context_search_config,
        reset_context_search_config,
        update_context_search_config,
    )
    from services.content_chunk_policy import ContentChunksStatus

    perms = _perms(owner=owner)
    repo = MagicMock()
    repo.create_or_get = AsyncMock(return_value=_row())
    repo.get_by_context = AsyncMock(return_value=_row())
    repo.update = AsyncMock(return_value=_row())
    repo.reset_to_default = AsyncMock(return_value=_row())
    repo.content_chunk_backfill_pending = AsyncMock(return_value=0)
    chunks = ContentChunksStatus(stored=False, supported=True, gated=False, in_use=0)
    patches = [
        patch(f"{_MODULE}.PermissionService", return_value=perms),
        patch(f"{_MODULE}.ContextSearchConfigRepository", return_value=repo),
        patch(f"{_MODULE}.chunk_points_supported", return_value=True),
        patch(f"{_MODULE}.content_chunks_status", AsyncMock(return_value=chunks)),
    ]
    if lane_check is not None:
        patches.append(patch(f"{_MODULE}.check_lane_settings_change", lane_check))
    user = {"user_id": "u-1"}
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        get = await get_context_search_config(uuid4(), user, db=AsyncMock())
        put = await update_context_search_config(
            uuid4(), ContextSearchConfigUpdate(**_BASE), user, db=AsyncMock()
        )
        reset = await reset_context_search_config(uuid4(), user, db=AsyncMock())
    return (get, put, reset), perms


@pytest.mark.asyncio
@pytest.mark.parametrize("owner", [True, False])
async def test_get_put_and_reset_say_whether_the_caller_may_change_the_lane_settings(owner):
    responses, _ = await _responses_as(owner=owner)
    assert [r.lane_settings_can_change for r in responses] == [owner] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("allowed", [True, False])
async def test_the_flag_is_the_puts_own_check(allowed):
    """Computed by ``check_lane_settings_change``, the check the PUT's gate
    raises from, so the two cannot disagree."""
    check = AsyncMock(
        side_effect=None if allowed else AuthorizationError("no", reason="lane_settings_owner_only")
    )
    # The owner rule of the other checks says yes: only the lane check decides.
    (get, _, _), _ = await _responses_as(owner=True, lane_check=check)
    assert get.lane_settings_can_change is allowed
    assert check.await_count == 3
    assert check.await_args.args[1] == "u-1"
    # The complete rule: the job switches' own-credential check included.
    assert check.await_args.kwargs == {"job_switch": True}


@pytest.mark.asyncio
async def test_the_flag_and_the_put_agree_for_an_editor():
    (get, _, _), _ = await _responses_as(owner=False)
    assert get.lane_settings_can_change is False
    with pytest.raises(AuthorizationError) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5),
            stored=_stored_caps(),
            owner=False,
        )
    assert exc.value.reason == "lane_settings_owner_only"


@pytest.mark.asyncio
async def test_reset_to_default_leaves_the_caps_out():
    from repositories.config_repository import ContextSearchConfigRepository

    repo = ContextSearchConfigRepository(AsyncMock())
    repo.update = AsyncMock(return_value=SimpleNamespace())
    await repo.reset_to_default(uuid4())
    await repo.reset_to_default(uuid4(), reset_content_chunks=True, reset_user_facts_lane=True)
    for call in repo.update.await_args_list:
        assert not set(_CAPS) & call.args[1].model_fields_set


# --------------------------------------------------------- the lane's caps


def test_stored_lane_caps_reads_ints_only():
    from services.user_facts_lane import stored_lane_caps

    assert stored_lane_caps(_caps(5, 4000)) == (5, 4000)
    assert stored_lane_caps(_caps()) == (None, None)
    assert stored_lane_caps(None) == (None, None)
    assert stored_lane_caps(SimpleNamespace()) == (None, None)
    assert stored_lane_caps(MagicMock()) == (None, None)
    assert stored_lane_caps(_caps(True, False)) == (None, None)


# --------------------------------------------------------- get_context_info


def _context(*, private: bool = True) -> SimpleNamespace:
    return SimpleNamespace(id=uuid4(), workspace_id=uuid4(), is_private=private)


def _lane_config(rows=None, chars=None, *, lane=True, mark="auto") -> SimpleNamespace:
    return SimpleNamespace(
        user_facts_lane=lane,
        user_fact_mark=mark,
        user_facts_lane_rows=rows,
        user_facts_lane_chars=chars,
    )


class _Nested:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exc):
        return False


def _db() -> MagicMock:
    db = MagicMock()
    db.begin_nested = MagicMock(return_value=_Nested())
    return db


async def _lane_stats(config, *, context=None, size=None, mark_authors=None, agent=None):
    from mcp_server.tools.context import _user_facts_lane_stats
    from services.memory_counts import LaneSize

    size = size or LaneSize(rows=3, chars=900, fact_rows=3, marked_rows=None)
    sizes = AsyncMock(return_value=size)
    marked = AsyncMock(return_value=mark_authors)
    authors = AsyncMock(return_value=["u-1", "u-1-linked"])
    with (
        patch("services.memory_counts.lane_size", sizes),
        patch("services.user_facts_lane.marked_arm_authors", marked),
        patch("services.search_service.own_author_ids", authors),
        patch("auth.agent_scope.get_agent_scope", return_value=agent),
    ):
        out = await _user_facts_lane_stats(_db(), "u-1", context or _context(), config)
    return out, sizes, marked, authors


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "config",
    [_lane_config(), _lane_config(5, lane=False), None, MagicMock()],
    ids=["no-cap", "lane-off", "no-row", "mock"],
)
async def test_no_stats_without_a_cap_or_with_the_lane_off(config):
    out, sizes, *_ = await _lane_stats(config)
    assert out is None
    sizes.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_stats_for_an_agent_bound_credential():
    out, sizes, *_ = await _lane_stats(_lane_config(5), agent=object())
    assert out is None
    sizes.assert_not_awaited()


@pytest.mark.asyncio
async def test_stats_with_a_row_cap_in_a_private_context():
    out, sizes, marked, authors = await _lane_stats(_lane_config(5))
    assert out == {"rows": 3, "chars": 900, "fact_rows": 3, "max_rows": 5}
    authors.assert_awaited_once()
    assert sizes.await_args.kwargs == {"fact_authors": ["u-1", "u-1-linked"], "mark_authors": None}
    assert marked.await_args.kwargs["context_mark_off"] is False


@pytest.mark.asyncio
async def test_stats_in_a_shared_context_count_every_fact_row():
    _, sizes, _, authors = await _lane_stats(_lane_config(5), context=_context(private=False))
    authors.assert_not_awaited()
    assert sizes.await_args.kwargs["fact_authors"] is None


@pytest.mark.asyncio
async def test_stats_count_the_marked_arm_only_where_the_lane_reads_it():
    from services.memory_counts import LaneSize

    size = LaneSize(rows=4, chars=5000, fact_rows=1, marked_rows=3)
    out, sizes, marked, _ = await _lane_stats(
        _lane_config(chars=4000, mark="off"), size=size, mark_authors=["u-1"]
    )
    assert marked.await_args.kwargs["context_mark_off"] is True
    assert sizes.await_args.kwargs["mark_authors"] == ["u-1"]
    assert out == {
        "rows": 4,
        "chars": 5000,
        "fact_rows": 1,
        "marked_rows": 3,
        "max_rows": 2,
        "max_chars": 4000,
        "over_cap": True,
    }


@pytest.mark.asyncio
async def test_a_failed_size_read_leaves_the_key_out():
    from mcp_server.tools.context import _user_facts_lane_stats

    with (
        patch("services.memory_counts.lane_size", AsyncMock(side_effect=RuntimeError("down"))),
        patch("services.user_facts_lane.marked_arm_authors", AsyncMock(return_value=None)),
        patch("services.search_service.own_author_ids", AsyncMock(return_value=["u-1"])),
        patch("auth.agent_scope.get_agent_scope", return_value=None),
    ):
        assert await _user_facts_lane_stats(_db(), "u-1", _context(), _lane_config(5)) is None


def test_search_config_carries_the_caps_only_when_set():
    from mcp_server.tools.context import _lane_cap_fields

    assert _lane_cap_fields(_lane_config()) == {}
    assert _lane_cap_fields(MagicMock()) == {}
    assert _lane_cap_fields(None) == {}
    assert _lane_cap_fields(_lane_config(5)) == {"user_facts_lane_rows": 5}
    assert _lane_cap_fields(_lane_config(5, 4000)) == {
        "user_facts_lane_rows": 5,
        "user_facts_lane_chars": 4000,
    }


# ------------------------------------------------------------------ texts


def test_the_update_search_config_lane_description_says_a_few():
    from mcp_server.tools._definitions import get_tool_definitions

    (tool,) = [t for t in get_tool_definitions() if t["name"] == "update_search_config"]
    text = tool["inputSchema"]["properties"]["user_facts_lane"]["description"]
    assert "under user_facts, a few memories about the user not in results" in text
    assert "up to two" not in text
    # 4 characters shorter than the released wording ("up to two" -> "a few").
    assert len(text) == 372 - 4


@pytest.mark.parametrize(
    "path",
    [
        "backend/src/models/schemas.py",
        "backend/src/mcp_server/tools/_definitions.py",
        "docs/mcp-tools.md",
        "docs/api-reference.md",
        "docs/api-surface-1.0/mcp-input-schemas.md",
        "frontend/src/messages/en.json",
    ],
)
def test_no_lane_text_says_up_to_two(path):
    text = (REPO / path).read_text()
    for match in re.finditer(r"[Uu]p to two", text):
        window = text[match.start() : match.start() + 200]
        assert "two minutes" in window or "more attempts" in window, window


def test_the_japanese_lane_description_names_the_cap():
    catalogue = json.loads((REPO / "frontend/src/messages/ja.json").read_text())
    en = json.loads((REPO / "frontend/src/messages/en.json").read_text())

    def lane_description(messages: dict) -> str:
        found: list[str] = []

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key == "description" and isinstance(value, str) and "recall" in value:
                        if "fact" in value and ("judge" in value or "判定" in value):
                            found.append(value)
                    walk(value)

        walk(messages)
        (text,) = found
        return text

    assert "最大 2 件" not in lane_description(catalogue)
    assert "up to two" not in lane_description(en)


# The PUT refuses a job switch change without the person's own credential
# (own_credential_required) before the owner rule, so an owner on such a
# credential reads false: the one flag is the stricter rule of the five
# fields (the caps alone would pass the owner rule).


def _agent_bound(_monkeypatch) -> None:
    from auth.agent_scope import AgentScope, set_agent_scope

    set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce"))


_NOT_OWN_CREDENTIALS = {**_NOT_OWN, "agent": _agent_bound}


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN_CREDENTIALS))
async def test_an_owner_on_a_credential_not_their_own_reads_false(monkeypatch, credential):
    _NOT_OWN_CREDENTIALS[credential](monkeypatch)
    responses, _ = await _responses_as(owner=True)
    assert [r.lane_settings_can_change for r in responses] == [False] * 3


@pytest.mark.asyncio
@pytest.mark.parametrize("credential", sorted(_NOT_OWN_CREDENTIALS))
async def test_the_flag_and_the_put_agree_for_an_owner_on_such_a_credential(
    monkeypatch, credential
):
    _NOT_OWN_CREDENTIALS[credential](monkeypatch)
    with pytest.raises(AuthorizationError) as exc:
        await _put(
            ContextSearchConfigUpdate(**_BASE, sleep_lane_picker=True),
            stored=_stored_caps(),
            owner=True,
        )
    assert exc.value.reason == "own_credential_required"
    # A cap alone keeps the owner rule; the flag is the stricter of the two.
    _, repo, _ = await _put(
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=5),
        stored=_stored_caps(),
        owner=True,
    )
    assert repo.update.await_args.args[1].user_facts_lane_rows == 5


@pytest.mark.asyncio
async def test_an_owner_in_a_session_reads_true():
    responses, _ = await _responses_as(owner=True)
    assert [r.lane_settings_can_change for r in responses] == [True] * 3
