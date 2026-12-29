"""Tests for GET /memory/list endpoint (Issue #431).

Covers the new ``context_id`` query-param filter:
  - Omitted: legacy behavior, no PermissionService call.
  - Provided: PermissionService.resolve_context_for_workspace_read enforces
    access and ``Memory.context_id`` is added to both data and count queries.
  - Provided but context denied / not found: NotFoundException 404 propagates.
"""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from api.routes.memory import list_memories
from models.memory import Memory
from services.capacity_lock import CapacityPolicy
from utils.exceptions import NotFoundException

pytestmark = pytest.mark.usefixtures("reach_everything", "no_measurement_counts")


MOCK_USER = {"user_id": "test_user_123"}


def _mock_memory_row():
    mem = MagicMock()
    mem.source_ref = None
    mem.id = uuid4()
    mem.summary = "Test memory"
    mem.type = "note"
    mem.scope = "persistent"
    mem.importance = 0.8
    mem.created_at = datetime(2026, 4, 1)
    mem.updated_at = datetime(2026, 4, 2)
    # Explicit None (a bare MagicMock attribute is truthy) so the #1334
    # location serialization takes the no-location branch.
    mem.location_lat = None
    mem.location_lon = None
    mem.tags = None
    mem.context_id = None
    mem.delivery_mode = "on_recall"
    return mem


def _db_with_rows(total: int, rows: list):
    """Build an AsyncMock db whose .execute() returns count then row results."""
    mock_db = AsyncMock()

    mock_count_result = MagicMock()
    mock_count_result.scalar.return_value = total

    mock_rows_result = MagicMock()
    mock_scalars = MagicMock()
    mock_scalars.all.return_value = rows
    mock_rows_result.scalars.return_value = mock_scalars

    mock_db.execute.side_effect = [mock_count_result, mock_rows_result]
    return mock_db


def _where_sql(mock_db, call_index: int) -> str:
    """Return the compiled WHERE clause for the Select passed to mock_db.execute(...).

    We target just the WHERE subtree (not the full SELECT) because the column
    list of ``select(Memory)`` always expands to include ``memories.context_id``
    as a projected column — a whole-statement string match would be useless.
    """
    stmt = mock_db.execute.call_args_list[call_index].args[0]
    whereclause = stmt.whereclause
    return str(whereclause.compile(compile_kwargs={"literal_binds": False}))


def _where_sql_and_params(mock_db, call_index: int) -> tuple[str, dict]:
    """WHERE clause AND its bound values (#1456 review).

    ``_where_sql`` renders binds as ``:user_id_1`` placeholders, so two filter
    sets that differ only in VALUE compile to identical text — a count scoped to
    one user and a page scoped to another would look equal. Comparing the
    ``params`` map alongside the SQL closes that hole.
    """
    stmt = mock_db.execute.call_args_list[call_index].args[0]
    compiled = stmt.whereclause.compile(compile_kwargs={"literal_binds": False})
    return str(compiled), dict(compiled.params)


class TestListMemoriesContextFilter:
    """Issue #431: context_id filter on GET /memory/list."""

    @pytest.mark.asyncio
    async def test_no_context_id_applies_the_reach_filter_to_both_queries(self):
        """Without context_id the rows are the caller's own in the contexts the
        caller reaches (#2325): the membership read's predicate is in the count
        and the page alike, and a workspace-scoped key passes its workspace."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])
        ws_id = uuid4()
        reach = AsyncMock(return_value=Memory.workspace_id == ws_id)

        with patch("api.routes.memory.reachable_memory_filter", reach):
            response = await list_memories(
                user={"user_id": "test_user_123", "api_key_workspace_id": ws_id},
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        assert response.total == 1
        reach.assert_awaited_once_with(mock_db, "test_user_123", key_workspace_id=ws_id)
        count_sql, count_params = _where_sql_and_params(mock_db, 0)
        page_sql, page_params = _where_sql_and_params(mock_db, 1)
        assert "memories.workspace_id = :workspace_id_1" in count_sql
        assert count_sql == page_sql and count_params == page_params
        assert ws_id in count_params.values()

    @pytest.mark.asyncio
    async def test_no_context_id_skips_permission_check(self):
        """Without context_id the context resolver is not consulted (the reach
        read is stubbed by the module fixture)."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService") as mock_perm_cls:
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        mock_perm_cls.assert_not_called()
        assert response.total == 1
        assert len(response.memories) == 1

        # Regression guard: when context_id is omitted, the predicate must
        # NOT be present in either the count query or the data query.
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "context_id" not in sql, (
                f"context_id unexpectedly appears in SQL when param omitted: {sql}"
            )

    @pytest.mark.asyncio
    async def test_context_id_enforces_permission_and_filters_private(self):
        """Private context: caller's user_id stays in the WHERE clause —
        only the creator sees their own memories.
        """
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])
        context_id = uuid4()

        mock_context = MagicMock()
        mock_context.is_private = True

        mock_perm_instance = MagicMock()
        mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)

        with patch(
            "api.routes.memory.PermissionService", return_value=mock_perm_instance
        ) as mock_perm_cls:
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=context_id,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        mock_perm_cls.assert_called_once_with(mock_db)
        mock_perm_instance.resolve_context_for_workspace_read.assert_awaited_once_with(
            user_id="test_user_123",
            context_id=context_id,
            key_workspace_id=None,
            capacity=CapacityPolicy.ALLOWED,
            # #3165: a refused list writes its access-event deny row.
            operation="list",
        )
        assert response.total == 1

        # Regression guard: BOTH the count query and the data query must
        # carry the context_id predicate AND the user_id predicate (private
        # context = creator-only).
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "context_id" in sql, (
                f"context_id predicate missing from SQL (call_index={call_index}): {sql}"
            )
            assert "user_id" in sql, (
                f"user_id predicate missing for private context (call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_context_id_shared_drops_user_id_filter(self):
        """Shared context: user_id filter is dropped so workspace members
        see every memory in the context, not only their own.

        Mirrors the graph endpoint's
        ``owner_filter = user_id if context.is_private else None`` pattern
        — without this, admin/non-creator viewers see an empty list even
        though PermissionService granted access.
        """
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])
        context_id = uuid4()

        mock_context = MagicMock()
        mock_context.is_private = False

        mock_perm_instance = MagicMock()
        mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)

        with patch(
            "api.routes.memory.PermissionService", return_value=mock_perm_instance
        ) as mock_perm_cls:
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=context_id,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        # Permission gate must still run on the shared path — without these
        # assertions a future refactor that accidentally drops the gate would
        # silently expose every shared-context memory to anyone who can guess
        # the context_id (CWE-639 regression).
        mock_perm_cls.assert_called_once_with(mock_db)
        mock_perm_instance.resolve_context_for_workspace_read.assert_awaited_once_with(
            user_id="test_user_123",
            context_id=context_id,
            key_workspace_id=None,
            capacity=CapacityPolicy.ALLOWED,
            # #3165: a refused list writes its access-event deny row.
            operation="list",
        )
        assert response.total == 1

        # Regression guard: with a shared context, the WHERE clause must
        # NOT contain a `memories.user_id =` predicate in either query.
        # `context_id` MUST still be present so other contexts don't leak.
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "context_id" in sql, (
                f"context_id predicate missing from SQL (call_index={call_index}): {sql}"
            )
            assert "user_id" not in sql, (
                f"user_id predicate must be dropped for shared context "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_null_updated_at_falls_back_to_created_at(self):
        """Memory.updated_at is nullable (set onupdate). Fresh-insert rows have
        updated_at=NULL; serializer must not crash and should fall back to
        created_at to keep the response shape stable."""
        mem = _mock_memory_row()
        mem.updated_at = None  # simulates a never-updated row
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        assert response.total == 1
        assert response.memories[0].updated_at == response.memories[0].created_at

    @pytest.mark.asyncio
    async def test_soft_deleted_memories_excluded(self):
        """``deleted_at IS NULL`` is in WHERE on every code path (regression #433):
        forget() is a soft-delete, so the list must hide tombstones."""
        mock_db = _db_with_rows(total=0, rows=[])

        with patch("api.routes.memory.PermissionService"):
            await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "deleted_at IS NULL" in sql, (
                f"deleted_at filter missing (call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_context_id_denied_propagates_404(self):
        """PermissionService 404 on forbidden/missing context propagates as NotFoundException."""
        mock_db = AsyncMock()  # must not reach .execute()
        context_id = uuid4()

        mock_perm_instance = MagicMock()
        mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(
            side_effect=NotFoundException("Context", str(context_id))
        )

        with patch("api.routes.memory.PermissionService", return_value=mock_perm_instance):
            with pytest.raises(NotFoundException) as exc:
                await list_memories(
                    user=MOCK_USER,
                    db=mock_db,
                    scope=None,
                    type=None,
                    context_id=context_id,
                    q=None,
                    limit=50,
                    offset=0,
                )

        assert exc.value.status_code == 404
        mock_db.execute.assert_not_called()


class TestListMemoriesQueryFilter:
    """Issue #580: optional ``q`` substring filter on GET /memory/list.

    The filter compiles to ``lower(memories.summary) LIKE lower(:param)`` under
    SQLAlchemy's default dialect — assertions target that exact substring so
    they aren't fooled by ``memories.summary`` appearing in ``select(Memory)``'s
    projection list (it does, by definition).
    """

    ILIKE_PREDICATE = "lower(memories.summary) LIKE lower("

    @pytest.mark.asyncio
    async def test_q_omitted_does_not_add_summary_filter(self):
        """When ``q`` is omitted, neither query carries the ILIKE predicate."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q=None,
                tags=None,
                limit=50,
                offset=0,
            )

        assert response.total == 1
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert self.ILIKE_PREDICATE not in sql, (
                f"summary ILIKE unexpectedly present when q omitted "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_q_provided_adds_summary_ilike_to_both_queries(self):
        """With ``q="hello"``, the ILIKE predicate appears in count + data queries."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q="hello",
                tags=None,
                limit=50,
                offset=0,
            )

        assert response.total == 1
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert self.ILIKE_PREDICATE in sql, (
                f"summary ILIKE missing when q provided (call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_q_whitespace_only_treated_as_none(self):
        """``q="   "`` normalizes to None — neither query carries the predicate."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q="   ",
                tags=None,
                limit=50,
                offset=0,
            )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert self.ILIKE_PREDICATE not in sql, (
                f"summary ILIKE unexpectedly present for whitespace-only q "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_q_works_on_shared_context_without_user_id_filter(self):
        """Critical regression guard for #435: q filter must work for non-creator
        workspace members searching a shared context. The WHERE clause must
        contain the ILIKE predicate AND ``context_id`` AND must NOT carry a
        ``memories.user_id =`` predicate.
        """
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])
        context_id = uuid4()

        mock_context = MagicMock()
        mock_context.is_private = False

        mock_perm_instance = MagicMock()
        mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)

        with patch(
            "api.routes.memory.PermissionService", return_value=mock_perm_instance
        ) as mock_perm_cls:
            response = await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=context_id,
                q="found",
                tags=None,
                limit=50,
                offset=0,
            )

        mock_perm_cls.assert_called_once_with(mock_db)
        mock_perm_instance.resolve_context_for_workspace_read.assert_awaited_once_with(
            user_id="test_user_123",
            context_id=context_id,
            key_workspace_id=None,
            capacity=CapacityPolicy.ALLOWED,
            # #3165: a refused list writes its access-event deny row.
            operation="list",
        )
        assert response.total == 1

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert self.ILIKE_PREDICATE in sql, (
                f"summary ILIKE missing on shared-context q path (call_index={call_index}): {sql}"
            )
            assert "context_id" in sql, (
                f"context_id predicate missing on shared-context q path "
                f"(call_index={call_index}): {sql}"
            )
            assert "memories.user_id" not in sql, (
                f"user_id predicate must be dropped for shared context "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_q_strips_surrounding_whitespace(self):
        """Surrounding whitespace is stripped before composing the ILIKE pattern."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q="  hello  ",
                tags=None,
                limit=50,
                offset=0,
            )

        for call_index in (0, 1):
            stmt = mock_db.execute.call_args_list[call_index].args[0]
            literal_sql = str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))
            assert "'%hello%'" in literal_sql, (
                f"trimmed ILIKE pattern missing (call_index={call_index}): {literal_sql}"
            )
            assert "'%  hello  %'" not in literal_sql, (
                f"un-trimmed ILIKE pattern leaked (call_index={call_index}): {literal_sql}"
            )

    @pytest.mark.asyncio
    async def test_q_escapes_like_wildcards(self):
        """SQL LIKE wildcards in user input must be escaped so ``q="50%"``
        searches for the literal substring "50%", not "50 followed by
        anything". Same for ``_`` (single-character wildcard) and ``\\``
        (the escape character itself)."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        with patch("api.routes.memory.PermissionService"):
            await list_memories(
                user=MOCK_USER,
                db=mock_db,
                scope=None,
                type=None,
                context_id=None,
                q="50%_\\bar",
                tags=None,
                limit=50,
                offset=0,
            )

        for call_index in (0, 1):
            stmt = mock_db.execute.call_args_list[call_index].args[0]
            literal_sql = str(stmt.whereclause.compile(compile_kwargs={"literal_binds": True}))
            # The compiled pattern must contain the escaped form (each of %, _, \
            # prefixed with a backslash), surrounded by the implicit % wildcards.
            assert "'%50\\%\\_\\\\bar%'" in literal_sql, (
                f"escaped ILIKE pattern missing (call_index={call_index}): {literal_sql}"
            )
            # And the SQL must declare the escape character so the DB engine
            # interprets the backslash-prefixed metacharacters correctly.
            assert "ESCAPE '\\'" in literal_sql, (
                f"ESCAPE clause missing (call_index={call_index}): {literal_sql}"
            )


class TestListMemoriesTagsFilter:
    """Issue #618: ANY-match ``tags`` filter on GET /memory/list."""

    @pytest.mark.asyncio
    async def test_tags_filter_applied_to_both_queries(self):
        """When tags are given, the array-overlap predicate is added to the data
        AND count queries (so the total reflects the filter)."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        response = await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=["python", "auth"],
            limit=50,
            offset=0,
        )

        assert response.total == 1
        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            # Array overlap (&&) on memories.tags — ANY-match.
            assert "tags" in sql and "&&" in sql, (
                f"tags overlap predicate missing (call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_no_tags_skips_filter(self):
        """Omitting tags leaves the tags predicate out of both queries."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=None,
            limit=50,
            offset=0,
        )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "&&" not in sql, (
                f"tags overlap unexpectedly present when omitted (call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_blank_tags_ignored(self):
        """Whitespace-only / empty tag entries normalize to no filter, so a stray
        ``?tags=`` does not pin results to the empty set."""
        mem = _mock_memory_row()
        mock_db = _db_with_rows(total=1, rows=[mem])

        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=["   ", ""],
            limit=50,
            offset=0,
        )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "&&" not in sql, f"blank tags should be ignored (call_index={call_index}): {sql}"


class TestListMemoriesTagsMatch:
    """Issue #830: ``tags_match`` selects ANY (default) vs ALL tag matching."""

    @pytest.mark.asyncio
    async def test_tags_match_default_is_any_overlap(self):
        """Regression pin: omitting tags_match preserves #618 ANY-match (&&)."""
        mock_db = _db_with_rows(total=1, rows=[_mock_memory_row()])

        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=["python", "auth"],
            limit=50,
            offset=0,
        )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "&&" in sql and "@>" not in sql, (
                f"default tags_match must be ANY-overlap (&&), not @> "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_tags_match_all_uses_contains(self):
        """tags_match='all' switches to PG array contains (@>) on both queries."""
        mock_db = _db_with_rows(total=1, rows=[_mock_memory_row()])

        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=["python", "auth"],
            tags_match="all",
            limit=50,
            offset=0,
        )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "@>" in sql and "&&" not in sql, (
                f"tags_match='all' must use ALL-contains (@>), not && "
                f"(call_index={call_index}): {sql}"
            )

    @pytest.mark.asyncio
    async def test_tags_match_all_no_tags_skips_filter(self):
        """tags_match='all' without tags adds no predicate (no empty-set pin)."""
        mock_db = _db_with_rows(total=1, rows=[_mock_memory_row()])

        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=None,
            tags_match="all",
            limit=50,
            offset=0,
        )

        for call_index in (0, 1):
            sql = _where_sql(mock_db, call_index)
            assert "@>" not in sql and "&&" not in sql, (
                f"no tags → no predicate (call_index={call_index}): {sql}"
            )


@pytest.mark.asyncio
async def test_context_id_forwards_api_key_workspace():
    """Issue #963: a workspace-scoped API key forwards its scope as
    key_workspace_id so the REST /memory/list path is confined too. Proven with a
    real (non-None) value, not just the session default (#963 Copilot follow-up)."""
    mem = _mock_memory_row()
    mock_db = _db_with_rows(total=1, rows=[mem])
    context_id = uuid4()
    ws = uuid4()

    mock_context = MagicMock()
    mock_context.is_private = False
    mock_perm_instance = MagicMock()
    mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)

    with patch("api.routes.memory.PermissionService", return_value=mock_perm_instance):
        await list_memories(
            user={"user_id": "test_user_123", "api_key_workspace_id": ws},
            db=mock_db,
            scope=None,
            type=None,
            context_id=context_id,
            q=None,
            tags=None,
            limit=50,
            offset=0,
        )

    mock_perm_instance.resolve_context_for_workspace_read.assert_awaited_once_with(
        user_id="test_user_123",
        context_id=context_id,
        key_workspace_id=ws,
        capacity=CapacityPolicy.ALLOWED,
        # #3165: a refused list writes its access-event deny row.
        operation="list",
    )


@pytest.mark.asyncio
async def test_count_and_page_queries_carry_identical_filters():
    """#1456: the count and the page must filter by exactly the same predicates.

    These were two hand-maintained sequences of ``if x: query = query.where(...)``
    / ``if x: count_query = count_query.where(...)``. They agreed, but only
    because someone kept them in step — and a drifted pair is not a cosmetic
    bug: ``total`` becomes an existence oracle over rows the page filter hides,
    and pagination (``has_more``) goes wrong against a total the page can never
    reach. The refactor builds one list and applies it to both; this asserts the
    property directly rather than trusting that the two blocks still match.

    Every filter is engaged at once — including the #1301 binding predicate,
    which an earlier version of this test stubbed to ``None`` and therefore did
    not cover at all (review finding). A predicate dropped from one side shows
    up here regardless of which one it is.
    """
    mem = _mock_memory_row()
    mock_db = _db_with_rows(total=1, rows=[mem])
    context_id = uuid4()

    mock_context = MagicMock()
    mock_context.is_private = True
    mock_perm_instance = MagicMock()
    mock_perm_instance.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)

    with (
        patch("api.routes.memory.PermissionService", return_value=mock_perm_instance),
        patch(
            "api.routes.memory.binding_memory_sql_predicate",
            # A real predicate, not None: otherwise the branch that appends it
            # is never taken and this guard would miss a future edit that put
            # the binding filter on only one of the two queries (#1301).
            new=AsyncMock(return_value=Memory.type != "agent_private"),
        ),
    ):
        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope="persistent",
            type="note",
            context_id=context_id,
            q="hello%",
            tags=["a", "b"],
            tags_match="all",
            trigger_from="2026-07-01T00:00:00",
            trigger_until="2026-07-31T00:00:00",
            lat_min=35.0,
            lat_max=36.0,
            lon_min=139.0,
            lon_max=140.0,
            created_after="2026-01-01",
            created_before="2026-02-01",
            observed_after="2025-01-01",
            observed_before="2025-02-01",
            order_by="created_at",
            limit=50,
            offset=0,
        )

    count_where, count_params = _where_sql_and_params(mock_db, 0)
    page_where, page_params = _where_sql_and_params(mock_db, 1)
    assert count_where == page_where, (
        "count and page queries filter differently — total would not describe "
        f"the rows the page can return.\ncount: {count_where}\npage:  {page_where}"
    )
    # Same SQL shape is not enough. Binds render as ``:user_id_1`` placeholders,
    # so a count scoped to one user and a page scoped to another compile to
    # identical text; only the bound VALUES tell them apart (review finding).
    assert count_params == page_params, (
        "count and page filter on the same columns but different values — "
        f"total would describe a different row set.\ncount: {count_params}\n"
        f"page:  {page_params}"
    )
    # Sanity: the comparison is meaningful only if the filters actually landed.
    for fragment in (
        "deleted_at IS NULL",
        "memories.user_id =",
        "memories.scope =",
        "memories.type =",
        "memories.context_id =",
        "lower(memories.summary) LIKE",
        "memories.tags @>",
        "memories.trigger_until >=",
        "memories.trigger_from <=",
        "memories.location_lat >=",
        "memories.location_lon <=",
        "memories.location_lat IS NOT NULL",
        "memories.created_at >=",
        "memories.created_at <",
        "memories.observed_at >=",
        "memories.observed_at <",
        # #1301 binding predicate — the one this test used to skip.
        "memories.type !=",
    ):
        assert fragment in page_where, f"expected filter missing: {fragment}\n{page_where}"


# --- #3022: never_delivered -------------------------------------------------


def _pg_where(mock_db, call_index: int) -> str:
    from sqlalchemy.dialects import postgresql

    stmt = mock_db.execute.call_args_list[call_index].args[0]
    return str(
        stmt.whereclause.compile(
            dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}
        )
    )


async def _list_in_context(*, private: bool, **kwargs):
    from datetime import datetime as _dt

    mock_db = _db_with_rows(total=1, rows=[_mock_memory_row()])
    mock_context = MagicMock()
    mock_context.is_private = private
    perm = MagicMock()
    perm.resolve_context_for_workspace_read = AsyncMock(return_value=mock_context)
    frozen = _dt(2026, 11, 27, 9, 0, 0)
    with (
        patch("api.routes.memory.PermissionService", return_value=perm),
        patch("services.never_delivered.utcnow", return_value=frozen),
        patch("services.never_delivered.exempt_tags", return_value=frozenset({"status:open"})),
    ):
        response = await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=uuid4(),
            q=None,
            tags=None,
            limit=50,
            offset=0,
            **kwargs,
        )
    return response, mock_db


@pytest.mark.asyncio
@pytest.mark.parametrize("private", [True, False])
async def test_never_delivered_adds_the_predicate_to_both_statements(private):
    _, mock_db = await _list_in_context(private=private, never_delivered=True)
    count_where = _pg_where(mock_db, 0)
    page_where = _pg_where(mock_db, 1)
    assert count_where == page_where
    for fragment in (
        "memories.first_delivered_at IS NULL",
        "memories.access_count = 0",
        "memories.user_id = 'test_user_123'",
        "(memories.details -> 'tool_trigger') IS NULL",
        "contexts.is_public IS true",
        "neural_memory_edges.edge_type = 'supersedes'",
    ):
        assert fragment in page_where, fragment


@pytest.mark.asyncio
async def test_never_delivered_omitted_adds_nothing():
    # Called directly, the omitted parameter arrives as its Query(...) default
    # object, which is truthy: the route tests the value with ``is True``.
    _, mock_db = await _list_in_context(private=False)
    for call_index in (0, 1):
        sql = _pg_where(mock_db, call_index)
        assert "first_delivered_at" not in sql
        assert "user_id" not in sql


@pytest.mark.asyncio
async def test_never_delivered_false_adds_nothing():
    _, mock_db = await _list_in_context(private=False, never_delivered=False)
    assert "first_delivered_at" not in _pg_where(mock_db, 1)


@pytest.mark.asyncio
async def test_never_delivered_needs_a_context():
    from utils.exceptions import ValidationError

    mock_db = AsyncMock()
    with pytest.raises(ValidationError) as exc:
        await list_memories(
            user=MOCK_USER,
            db=mock_db,
            scope=None,
            type=None,
            context_id=None,
            q=None,
            tags=None,
            limit=50,
            offset=0,
            never_delivered=True,
        )
    assert exc.value.status_code == 422
    assert exc.value.message == "never_delivered needs context_id"
    mock_db.execute.assert_not_called()


@pytest.mark.asyncio
async def test_the_context_branch_scopes_with_listing_scope():
    """The context branch builds its scope with the shared ``listing_scope``."""
    from unittest.mock import patch as _patch

    from api.routes import memory as route_module
    from services.memory_listing import listing_scope as real_scope

    spy = MagicMock(side_effect=real_scope)
    with _patch.object(route_module, "listing_scope", spy):
        await _list_in_context(private=True)
    assert spy.call_count == 1
    kwargs = spy.call_args.kwargs
    assert kwargs["owner_user_id"] == "test_user_123"
    assert kwargs["binding"] is None
