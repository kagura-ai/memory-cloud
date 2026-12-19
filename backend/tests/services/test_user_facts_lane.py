"""The user facts lane of recall (#3014), without a database.

When it runs (:func:`lane_applies`), which filters it keeps, that an error or a
timeout leaves the page as it was with one warning, the fixed query's vector
cache in ``hybrid_search``, which callers opt in, the binding filter's audit
row, and the MCP envelope. The lane against Postgres is pinned in
tests/integration/test_3014_user_facts_lane_db.py.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import MemoryResponse, RecallRequest, RecallResponse
from services import user_facts_lane
from services.user_facts_lane import (
    USER_FACTS_QUERY,
    USER_FACTS_ROWS,
    attach_user_facts,
    lane_applies,
    lane_filters,
)

SRC = Path(__file__).resolve().parents[2] / "src"


def _on(value=True):
    return SimpleNamespace(user_facts_lane=value)


def _response(**kw) -> RecallResponse:
    return RecallResponse(results=[], **kw)


def _applies(request: RecallRequest, config=None, **kw) -> bool:
    return lane_applies(
        request,
        search_config=_on() if config is None else config,
        context_ids=kw.get("context_ids"),
        selection=kw.get("selection", False),
        response=kw.get("response", _response()),
    )


# ------------------------------------------------------------- when it runs


def test_the_fixed_query_and_row_count():
    assert USER_FACTS_QUERY == (
        "facts about the user: health and physical limits, circumstances, constraints, needs"
    )
    assert USER_FACTS_ROWS == 2


def test_runs_when_the_switch_is_on():
    assert _applies(RecallRequest(query="q")) is True
    assert _applies(RecallRequest(query="q", filters={"tags": ["a"]})) is True


@pytest.mark.parametrize(
    "config", [None, _on(False), SimpleNamespace(), SimpleNamespace(user_facts_lane="yes")]
)
def test_off_or_unreadable_switch_skips(config):
    request = RecallRequest(query="q")
    assert (
        lane_applies(
            request, search_config=config, context_ids=None, selection=False, response=_response()
        )
        is False
    )


@pytest.mark.parametrize(
    ("request_kw", "kw"),
    [
        ({"filters": {"type": "fact"}}, {}),
        ({"filters": {"type": ["note", "fact"]}}, {}),
        ({"order": "date"}, {}),
        ({}, {"context_ids": [uuid4(), uuid4()]}),
        ({}, {"selection": True}),
        ({}, {"response": _response(degraded=True, degraded_reason="embedding_unavailable")}),
    ],
)
def test_skipped_cases(request_kw, kw):
    assert _applies(RecallRequest(query="q", **request_kw), **kw) is False


def test_lane_filters_keep_access_filters_only():
    request = RecallRequest(
        query="q",
        filters={
            "trust_tier": "trusted",
            "source_type": "manual",
            "source_uri_prefix": "https://example.com/",
            "tags": ["a"],
            "importance": 0.8,
            "scope": "persistent",
            "event_after": "2026-01-01",
            "context_id": str(uuid4()),
        },
    )
    assert lane_filters(request) == {
        "trust_tier": "trusted",
        "source_type": "manual",
        "source_uri_prefix": "https://example.com/",
        "type": "fact",
    }
    assert lane_filters(RecallRequest(query="q")) == {"type": "fact"}


# ---------------------------------------------------- never breaks a recall


def _service():
    service = MagicMock()
    service.db = MagicMock()
    service.db.commit = AsyncMock()
    return service


async def _attach(service, response):
    return await attach_user_facts(
        service,
        response,
        request=RecallRequest(query="q"),
        user_id="u-1",
        context_id=uuid4(),
        workspace_id=uuid4(),
        is_shared_context_read=False,
        content_trusted_only=True,
    )


@pytest.mark.asyncio
async def test_an_error_returns_the_page_with_one_warning():
    response = _response()
    with (
        patch.object(user_facts_lane, "_search", AsyncMock(side_effect=RuntimeError("boom"))),
        patch.object(user_facts_lane, "logger") as log,
    ):
        out = await _attach(_service(), response)
    assert out is response
    assert out.user_facts is None
    log.warning.assert_called_once()
    assert log.warning.call_args.args == ("user_facts_lane_failed",)
    assert set(log.warning.call_args.kwargs) == {"context_id", "error_class"}
    assert log.warning.call_args.kwargs["error_class"] == "RuntimeError"


@pytest.mark.asyncio
async def test_a_timeout_returns_the_page_with_one_warning():
    async def slow(*args, **kwargs):
        await asyncio.sleep(5)
        return []

    with (
        patch.object(user_facts_lane, "_search", slow),
        patch.object(user_facts_lane, "USER_FACTS_TIMEOUT_SECONDS", 0.01),
        patch.object(user_facts_lane, "logger") as log,
    ):
        out = await _attach(_service(), _response())
    assert out.user_facts is None
    log.warning.assert_called_once()
    assert log.warning.call_args.kwargs["error_class"] == "TimeoutError"


@pytest.mark.asyncio
async def test_rows_land_under_user_facts_after_the_recall_session_is_released():
    service = _service()
    row = MemoryResponse(
        memory_id=uuid4(),
        summary="The user injured a knee",
        type="fact",
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        tags=[],
        context_summary=None,
        client="test",
        context=None,
    )
    order: list[str] = []
    service.db.commit = AsyncMock(side_effect=lambda: order.append("commit"))

    async def search(*args, **kwargs):
        order.append("search")
        return [row]

    with patch.object(user_facts_lane, "_search", search):
        out = await _attach(service, _response())
    assert out.user_facts == [row]
    assert order == ["commit", "search"]


@pytest.mark.asyncio
async def test_the_binding_filter_writes_no_audit_row():
    memory = SimpleNamespace(id=uuid4(), context_id=uuid4(), type="fact", source_type="manual")
    hits = [{"id": str(memory.id), "score": 0.5}]
    with patch(
        "services.agent_binding_service.filter_memory_rows_by_binding",
        AsyncMock(return_value=([], 1)),
    ) as rows_filter:
        kept = await user_facts_lane._binding_filter(
            MagicMock(), hits, {str(memory.id): memory}, user_id="u-1"
        )
    assert rows_filter.await_args.kwargs["operation"] is None
    assert kept == {} and hits == []


# ------------------------------------------------ what the page already shows


def test_a_version_folded_under_a_page_row_counts_as_shown():
    from models.schemas import FoldedVersions
    from services.user_facts_lane import _page_ids

    newest, older, plain = uuid4(), uuid4(), uuid4()
    head = SimpleNamespace(memory_id=newest, folded=FoldedVersions(count=1, memory_ids=[older]))
    other = SimpleNamespace(memory_id=plain, folded=None)

    # The older version is not a row of the page, but the page already stands
    # for it: the lane must not bring it back next to its newer version.
    assert _page_ids(SimpleNamespace(results=[head, other])) == {newest, older, plain}


# ------------------------------------------------------- the cached vector


def _embed_svc():
    svc = MagicMock()
    svc.provider = "openai"
    svc.model = "text-embedding-3-small"
    svc.dimensions = 1536
    svc.embed_with_usage = AsyncMock(return_value=([0.1] * 8, 12))
    svc.resolve_paid_by = AsyncMock(return_value="platform")
    return svc


async def _search_with(cache, embed_svc, writer_cls):
    from services.search_service import SearchService

    config = SimpleNamespace(
        context_id=uuid4(), fetch_factor=2, use_rerank=False, semantic_weight=0.6, bm25_weight=0.4
    )
    with (
        patch("services.search_service.LLMCallLogWriter", writer_cls),
        patch(
            "services.search_service.resolve_routing_from_config",
            return_value=("default", embed_svc),
        ),
        patch("services.search_service.search_memories_qdrant", new=AsyncMock(return_value=[])),
        patch("services.search_service.search_memories_fulltext", new=AsyncMock(return_value=[])),
        patch(
            "services.context_service.ContextService.is_context_shared",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "services.permission_service.PermissionService.is_workspace_member",
            new=AsyncMock(return_value=True),
        ),
    ):
        service = SearchService(db=AsyncMock())
        service._get_search_config = AsyncMock(return_value=config)
        await service.hybrid_search(
            query=USER_FACTS_QUERY,
            user_id="u-1",
            workspace_id=str(uuid4()),
            context_id=str(uuid4()),
            k=2,
            use_rerank=False,
            filters={"type": "fact"},
            query_vectors=cache,
        )


@pytest.mark.asyncio
async def test_the_fixed_query_is_embedded_once_per_model():
    cache: dict = {}
    embed_svc = _embed_svc()
    writer_cls = MagicMock()
    await _search_with(cache, embed_svc, writer_cls)
    await _search_with(cache, embed_svc, writer_cls)
    assert embed_svc.embed_with_usage.await_count == 1
    assert cache == {("openai", "text-embedding-3-small", 1536): [0.1] * 8}
    # The lane writes no llm_call_log row of its own.
    writer_cls.assert_not_called()
    other = _embed_svc()
    other.model = "another-model"
    await _search_with(cache, other, writer_cls)
    assert other.embed_with_usage.await_count == 1
    assert len(cache) == 2
    # The same model at another size is another vector: a context that stores
    # 512-wide vectors never gets the 1536-wide one.
    narrow = _embed_svc()
    narrow.dimensions = 512
    await _search_with(cache, narrow, writer_cls)
    assert narrow.embed_with_usage.await_count == 1
    assert ("openai", "text-embedding-3-small", 512) in cache


# ------------------------------------------------------------- the callers


def _recall_calls_opting_in() -> set[str]:
    """Files whose ``.recall(...)`` call passes ``user_facts_lane=True``."""
    found: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "recall"
            ):
                for kw in node.keywords:
                    if kw.arg == "user_facts_lane":
                        assert isinstance(kw.value, ast.Constant) and kw.value.value is True
                        found.add(str(path.relative_to(SRC)))
    return found


def test_only_the_mcp_tool_and_the_rest_route_opt_in():
    assert _recall_calls_opting_in() == {"mcp_server/tools/memory.py", "api/routes/memory.py"}


# ---------------------------------------------------------- the MCP reply


def _row(summary: str, content: str | None = None) -> MemoryResponse:
    return MemoryResponse(
        memory_id=uuid4(),
        summary=summary,
        type="fact",
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        observed_at="2026-10-30",
        tags=[],
        content=content,
        context_summary=None,
        client="test",
        context=None,
    )


def _context():
    return SimpleNamespace(
        id=uuid4(), name="me", display_name="Me", is_private=True, is_locked=False
    )


def test_mcp_reply_carries_user_facts_after_count():
    from mcp_server.tools.memory import _recall_reply

    main = _row("Shopping list for the weekend")
    fact = _row("The user injured a knee", content="Stairs hurt.")
    reply = _recall_reply(
        RecallResponse(results=[main], user_facts=[fact]), _context(), "compact", 20_000
    )
    keys = list(reply)
    assert keys.index("user_facts") == keys.index("count") + 1
    assert reply["count"] == 1
    (item,) = reply["user_facts"]
    assert item["memory_id"] == str(fact.memory_id)
    assert item["content"] == "Stairs hurt."
    assert item["observed_at"] == "2026-10-30" and item["created_at"]


def test_mcp_reply_has_no_key_when_the_lane_did_not_run_and_an_empty_one_when_it_found_nothing():
    from mcp_server.tools.memory import _recall_reply

    assert "user_facts" not in _recall_reply(RecallResponse(results=[]), _context(), "full", 20_000)
    reply = _recall_reply(RecallResponse(results=[], user_facts=[]), _context(), "full", 20_000)
    assert reply["user_facts"] == []


def test_mcp_reply_over_budget_drops_lane_content_before_cutting_rows():
    from mcp_server.tools.memory import _recall_reply

    fact = _row("The user injured a knee", content="x" * 1_500)
    reply = _recall_reply(
        RecallResponse(results=[_row("A short main row here")], user_facts=[fact]),
        _context(),
        "compact",
        1_200,
    )
    assert reply["user_facts"][0]["summary"] == "The user injured a knee"
    assert "content" not in reply["user_facts"][0]


# ----------------------------------------------- #3020: Sleep-applied links


def _lane_memory():
    return SimpleNamespace(
        id=uuid4(),
        summary="The office is on floor 3",
        context_summary=None,
        type="fact",
        importance=0.5,
        scope="persistent",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        updated_at=None,
        details=None,
        client="test",
        tags=[],
        context=None,
        source_uri=None,
        source_type="manual",
        version=1,
        content="body",
        context_id=uuid4(),
    )


def test_a_lane_row_carries_superseded_by_from_the_shadow_map():
    memory, newer = _lane_memory(), uuid4()
    hit = {"id": str(memory.id), "score": 0.5}
    row = user_facts_lane._row(
        hit,
        memory,
        {},
        with_content=False,
        trusted_context_ids=None,
        shadow_map={memory.id: newer},
    )
    assert row.superseded_by == newer
    plain = user_facts_lane._row(
        hit, memory, {}, with_content=False, trusted_context_ids=None, shadow_map={}
    )
    assert plain.superseded_by is None


# ------------------------------------------- #3068: the server-side mark arm


def test_with_the_mark_the_lane_filter_carries_the_arm_instead_of_type():
    from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

    request = RecallRequest(query="q", filters={"trust_tier": "trusted", "tags": ["a"]})
    assert lane_filters(request, mark_authors=["u-2", "u-1", "u-2"]) == {
        "trust_tier": "trusted",
        USER_FACTS_ARM_FILTER_KEY: ["u-1", "u-2"],
    }
    # Switch off (no authors): exactly the released filter.
    assert lane_filters(request, mark_authors=None) == {"trust_tier": "trusted", "type": "fact"}


def _marked(**kw):
    from services.supersede_verify import embedded_text_digest

    memory = _lane_memory()
    memory.type = kw.get("type", "note")
    memory.user_id = kw.get("user_id", "u-1")
    memory.user_fact = kw.get("user_fact", True)
    memory.user_fact_digest = kw.get("digest", embedded_text_digest(memory.summary, memory.content))
    memory.deleted_at = None
    memory.details = kw.get("details")
    memory.source_type = kw.get("source_type", "manual")
    memory.summary_embedding_id = memory.id
    memory.resource_id = None
    memory.resource_doc_id = None
    memory.resource_version = None
    return memory


def test_the_row_check_reads_postgres_not_the_payload():
    from services.user_facts_lane import row_in_lane

    authors = ["u-1", "u-1-linked"]
    # A fact row is in the lane for every reader, with or without the arm.
    assert row_in_lane(_marked(type="fact", user_fact=None), mark_authors=None) is True
    assert row_in_lane(_marked(type="fact", user_fact=None), mark_authors=authors) is True
    # A validly marked row of the caller or a linked account.
    assert row_in_lane(_marked(), mark_authors=authors) is True
    assert row_in_lane(_marked(user_id="u-1-linked"), mark_authors=authors) is True
    # Switch off: marked rows are not read.
    assert row_in_lane(_marked(), mark_authors=None) is False
    # Another member's, not judged, judged false, stale.
    assert row_in_lane(_marked(user_id="u-2"), mark_authors=authors) is False
    assert row_in_lane(_marked(user_fact=None, digest=None), mark_authors=authors) is False
    assert row_in_lane(_marked(user_fact=False), mark_authors=authors) is False
    assert row_in_lane(_marked(digest="0" * 32), mark_authors=authors) is False


def test_a_marked_row_that_became_ineligible_leaves_the_lane():
    """A metadata edit that keeps the text (no re-embed, the digest still
    matches) can make a marked row one the mark never judges: a tool
    guardrail, a 'time' reminder, a connector row. The row check holds the
    mark's eligibility rule too, so such a row is not delivered as a user fact."""
    from services.user_facts_lane import row_in_lane

    authors = ["u-1"]
    assert row_in_lane(_marked(), mark_authors=authors) is True
    assert row_in_lane(_marked(type="time"), mark_authors=authors) is False
    assert row_in_lane(_marked(type=" Time "), mark_authors=authors) is False
    guardrail = _marked(details={"tool_trigger": {"tool": "Bash"}})
    assert row_in_lane(guardrail, mark_authors=authors) is False
    assert row_in_lane(_marked(source_type="connector"), mark_authors=authors) is False


def test_the_pool_counts_page_rows_while_the_arm_is_active():
    from services.user_facts_lane import USER_FACTS_POOL_MARGIN, pool_size

    assert pool_size(main_facts=1, page_rows=7, mark_active=False) == (
        USER_FACTS_ROWS + 1 + USER_FACTS_POOL_MARGIN
    )
    assert pool_size(main_facts=1, page_rows=7, mark_active=True) == (
        USER_FACTS_ROWS + 7 + USER_FACTS_POOL_MARGIN
    )
    assert pool_size(main_facts=0, page_rows=500, mark_active=True) == (
        USER_FACTS_ROWS + 50 + USER_FACTS_POOL_MARGIN
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_the_search_uses_the_arm_only_while_the_mark_is_enabled(enabled):
    from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

    search = AsyncMock(return_value=[])

    class _Service:
        search_service = SimpleNamespace(hybrid_search=search)

        def __init__(self, db=None):
            self.db = db

    lane_db = MagicMock()

    class _Session:
        async def __aenter__(self):
            return lane_db

        async def __aexit__(self, *exc):
            return False

    authors = AsyncMock(return_value=["u-1", "u-1-linked"])
    with (
        patch.object(user_facts_lane, "isolated_session", return_value=_Session()),
        patch("services.user_fact_mark.mark_enabled", return_value=enabled),
        patch("services.search_service.own_author_ids", authors),
    ):
        await user_facts_lane._search(
            _Service(MagicMock()),
            exclude=set(),
            main_facts=0,
            page_rows=4,
            request=RecallRequest(query="q"),
            user_id="u-1",
            context_id=uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
        )
    kwargs = search.await_args.kwargs
    if enabled:
        assert kwargs["filters"] == {USER_FACTS_ARM_FILTER_KEY: ["u-1", "u-1-linked"]}
        assert kwargs["k"] == USER_FACTS_ROWS + 4 + 10
        authors.assert_awaited_once()
    else:
        assert kwargs["filters"] == {"type": "fact"}
        assert kwargs["k"] == USER_FACTS_ROWS + 0 + 10
        authors.assert_not_awaited()


# ------------------------------------------------ the plan gate (#3076)


async def _lane_search(*, gated: bool, plan: object, context_id=None):
    """Run ``_search`` with the mark on and the gate as given; return the
    search kwargs, the author read, the plan read, the lane session and the log."""
    search = AsyncMock(return_value=[])

    class _Service:
        search_service = SimpleNamespace(hybrid_search=search)

        def __init__(self, db=None):
            self.db = db

    lane_db = MagicMock()

    class _Session:
        async def __aenter__(self):
            return lane_db

        async def __aexit__(self, *exc):
            return False

    authors = AsyncMock(return_value=["u-1"])
    plan_read = (
        AsyncMock(side_effect=plan)
        if isinstance(plan, BaseException)
        else AsyncMock(return_value=plan)
    )
    with (
        patch.object(user_facts_lane, "isolated_session", return_value=_Session()),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch(
            "config.settings.get_settings",
            return_value=SimpleNamespace(user_fact_mark_require_plan=gated),
        ),
        patch("services.user_fact_mark_policy.context_plan_name", plan_read),
        patch("services.search_service.own_author_ids", authors),
        patch.object(user_facts_lane, "logger") as log,
    ):
        await user_facts_lane._search(
            _Service(MagicMock()),
            exclude=set(),
            main_facts=0,
            page_rows=4,
            request=RecallRequest(query="q"),
            user_id="u-1",
            context_id=context_id or uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
        )
    return search.await_args.kwargs, authors, plan_read, lane_db, log


@pytest.mark.asyncio
async def test_gate_off_reads_no_plan_and_keeps_the_arm():
    from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

    kwargs, authors, plan_read, _db, _log = await _lane_search(gated=False, plan="free")
    assert kwargs["filters"] == {USER_FACTS_ARM_FILTER_KEY: ["u-1"]}
    authors.assert_awaited_once()
    plan_read.assert_not_awaited()


@pytest.mark.asyncio
async def test_gate_on_a_plan_without_the_feature_reads_fact_rows_only():
    # Marks stored earlier are kept and not read: the filter is the released
    # type == 'fact', the pool is the released one, and no author is resolved.
    context_id = uuid4()
    kwargs, authors, plan_read, _db, log = await _lane_search(
        gated=True, plan="free", context_id=context_id
    )
    assert kwargs["filters"] == {"type": "fact"}
    assert kwargs["k"] == USER_FACTS_ROWS + 0 + 10
    authors.assert_not_awaited()
    plan_read.assert_awaited_once()
    assert plan_read.await_args.args[1] == context_id
    assert log.warning.call_args_list == []


@pytest.mark.asyncio
@pytest.mark.parametrize("plan", ["basic", "pro", "promax"])
async def test_gate_on_an_entitled_plan_keeps_the_arm(plan):
    from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

    kwargs, authors, plan_read, lane_db, _log = await _lane_search(gated=True, plan=plan)
    assert kwargs["filters"] == {USER_FACTS_ARM_FILTER_KEY: ["u-1"]}
    authors.assert_awaited_once()
    # The plan read runs in a savepoint of the lane's session.
    lane_db.begin_nested.assert_called_once_with()


@pytest.mark.asyncio
async def test_a_failed_plan_read_keeps_the_fact_arm_and_logs_once():
    kwargs, authors, _plan, lane_db, log = await _lane_search(
        gated=True, plan=ConnectionError("down")
    )
    # The lane still searches, on 'fact' rows only.
    assert kwargs["filters"] == {"type": "fact"}
    authors.assert_not_awaited()
    lane_db.begin_nested.assert_called_once_with()
    assert [c.args for c in log.warning.call_args_list] == [("user_fact_mark_plan_read_failed",)]


# ----------------------------------------- the context setting (#3095)


@pytest.mark.asyncio
@pytest.mark.parametrize("gated", [False, True])
async def test_a_context_set_to_off_reads_fact_rows_only_and_drops_marked_hits(gated):
    """``context_mark_off``: the lane's filter is the released ``type='fact'``,
    no plan and no author is read, and a hit whose row holds a valid mark but
    is not ``fact`` is dropped while a ``fact`` row is returned."""
    marked_note = _marked(type="note")
    fact = _marked(type="fact", user_fact=None, digest=None)
    hits = [{"id": marked_note.id}, {"id": fact.id}]
    search = AsyncMock(return_value=hits)

    class _Service:
        search_service = SimpleNamespace(hybrid_search=search)

        def __init__(self, db=None):
            self.db = db

        async def _recall_hydrate_memories(self, *args, **kwargs):
            return {marked_note.id: marked_note, fact.id: fact}

        async def _apply_supersede_shadowing(self, *args, **kwargs):
            return {}, {}

        async def _apply_supersede_fold(self, *args, **kwargs):
            return None

    lane_db = MagicMock()
    lane_db.commit = AsyncMock()
    lane_db.rollback = AsyncMock()

    class _Session:
        async def __aenter__(self):
            return lane_db

        async def __aexit__(self, *exc):
            return False

    async def binding(_db, _hits, memories, *, user_id):
        return memories

    authors = AsyncMock(return_value=["u-1"])
    allowed = AsyncMock(return_value=True)
    with (
        patch.object(user_facts_lane, "isolated_session", return_value=_Session()),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch(
            "config.settings.get_settings",
            return_value=SimpleNamespace(user_fact_mark_require_plan=gated),
        ),
        patch.object(user_facts_lane, "_mark_arm_allowed", allowed),
        patch.object(user_facts_lane, "_binding_filter", binding),
        patch.object(user_facts_lane, "_row", lambda hit, memory, *a, **kw: memory.id),
        patch("services.search_service.own_author_ids", authors),
    ):
        rows = await user_facts_lane._search(
            _Service(MagicMock()),
            exclude=set(),
            main_facts=0,
            page_rows=4,
            request=RecallRequest(query="q", full=0),
            user_id="u-1",
            context_id=uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
            stamp_delivery=False,
            context_mark_off=True,
        )
    kwargs = search.await_args.kwargs
    assert kwargs["filters"] == {"type": "fact"}
    assert kwargs["k"] == USER_FACTS_ROWS + 0 + 10
    allowed.assert_not_awaited()
    authors.assert_not_awaited()
    assert rows == [fact.id]
    # The stored mark is kept: nothing touched the row.
    assert marked_note.user_fact is True


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [False, True])
async def test_attach_passes_the_setting_through(flag):
    search = AsyncMock(return_value=[])
    with patch.object(user_facts_lane, "_search", search):
        await attach_user_facts(
            _service(),
            _response(),
            request=RecallRequest(query="q"),
            user_id="u-1",
            context_id=uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
            context_mark_off=flag,
        )
    assert search.await_args.kwargs["context_mark_off"] is flag


def test_attach_defaults_to_the_mark_running():
    import inspect

    assert inspect.signature(attach_user_facts).parameters["context_mark_off"].default is False


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (SimpleNamespace(user_facts_lane=True, user_fact_mark="off"), True),
        (SimpleNamespace(user_facts_lane=True, user_fact_mark="auto"), False),
        (SimpleNamespace(user_facts_lane=True), False),
    ],
    ids=["off", "auto", "no-attribute"],
)
def test_the_recall_passes_the_stored_setting(config, expected):
    """The recall reads the setting from the search config it loaded at its
    start (no statement of its own) and hands it to the lane: the call in
    ``MemoryService.recall`` passes ``context_mark_off`` computed by
    ``stored_mark_setting(search_config) == MARK_SETTING_OFF``, checked here
    for each kind of config. The DB-backed run is in
    tests/integration/test_3095_user_fact_mark_setting_db.py."""
    from services import user_fact_mark_policy

    source = (SRC / "services" / "memory_service.py").read_text()
    tree = ast.parse(source)
    closure = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "with_user_facts"
    )
    (call,) = [
        node
        for node in ast.walk(closure)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "attach_user_facts"
    ]
    (keyword,) = [kw for kw in call.keywords if kw.arg == "context_mark_off"]
    assert isinstance(keyword.value, ast.Name)
    (assign,) = [
        node
        for node in ast.walk(closure)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == keyword.value.id for t in node.targets)
    ]
    assert ast.unparse(assign.value) == (
        "user_fact_mark_policy.stored_mark_setting(search_config) "
        "== user_fact_mark_policy.MARK_SETTING_OFF"
    )
    # The pinned expression, for each kind of config.
    assert (
        user_fact_mark_policy.stored_mark_setting(config) == user_fact_mark_policy.MARK_SETTING_OFF
    ) is expected


# ------------------------------------------------- #3245: the lane's caps


def _lane_row(summary: str, content: str | None = None) -> MemoryResponse:
    return MemoryResponse(
        memory_id=uuid4(),
        summary=summary,
        type="fact",
        importance=0.5,
        scope="working",
        created_at=datetime(2026, 11, 1, tzinfo=UTC),
        tags=[],
        content=content,
        content_truncated=True if content and len(content) >= 1_500 else None,
        content_next_offset=1_500 if content and len(content) >= 1_500 else None,
        context_summary=None,
        client="test",
        context=None,
    )


def test_without_a_character_cap_the_rows_are_returned_as_they_are():
    from services.user_facts_lane import fit_lane_chars

    rows = [_lane_row("a" * 300, "b" * 1_500) for _ in range(3)]
    assert fit_lane_chars(rows, None) is rows


def test_the_character_cap_takes_rows_in_rank_order_while_they_fit():
    from services.user_facts_lane import fit_lane_chars

    rows = [_lane_row("s" * 100, "c" * 200), _lane_row("s" * 100, "c" * 200)]
    assert fit_lane_chars(rows, 600) == rows
    assert fit_lane_chars(rows, 300) == rows[:1]
    assert fit_lane_chars(rows, 400) == rows[:1] + [
        rows[1].model_copy(
            update={"content": None, "content_truncated": None, "content_next_offset": None}
        )
    ]


def test_a_row_loses_its_content_before_a_row_is_dropped():
    from services.user_facts_lane import fit_lane_chars

    first = _lane_row("s" * 100, "c" * 1_500)
    second = _lane_row("t" * 100, "d" * 300)
    third = _lane_row("u" * 100)
    out = fit_lane_chars([first, second, third], 500)
    # first: 1,600 > 500, its summary fits (100); second: 400 fits (500);
    # third: 100 more does not fit and it has no content to give up.
    assert [r.memory_id for r in out] == [first.memory_id, second.memory_id]
    assert out[0].content is None
    assert out[0].content_truncated is None and out[0].content_next_offset is None
    assert out[0].summary == first.summary
    assert out[1] is second
    assert sum(len(r.summary) + len(r.content or "") for r in out) <= 500


def test_the_list_stops_at_a_summary_that_does_not_fit():
    from services.user_facts_lane import fit_lane_chars

    rows = [_lane_row("s" * 400), _lane_row("t" * 200), _lane_row("u" * 50)]
    # The second row's summary passes the cap: the list stops there, the
    # shorter third row is not taken past it.
    assert fit_lane_chars(rows, 500) == rows[:1]


def test_the_pool_follows_the_row_cap():
    from services.user_facts_lane import USER_FACTS_POOL_MARGIN, pool_size

    assert pool_size(main_facts=1, page_rows=3, mark_active=False) == (
        USER_FACTS_ROWS + 1 + USER_FACTS_POOL_MARGIN
    )
    assert pool_size(main_facts=1, page_rows=3, mark_active=False, rows=5) == (
        5 + 1 + USER_FACTS_POOL_MARGIN
    )


async def _capped_search(*, rows, chars, facts: int, content: str = "body", stamp=True, full=1):
    """``_search`` over ``facts`` fact rows with the given caps; returns the
    rows, the search kwargs and the stamped ids."""
    memories = []
    for i in range(facts):
        memory = _lane_memory()
        memory.summary = f"The user fact number {i}"
        memory.content = content
        memories.append(memory)
    hits = [{"id": m.id, "score": 0.9 - 0.01 * i} for i, m in enumerate(memories)]
    search = AsyncMock(return_value=hits)

    class _Service:
        search_service = SimpleNamespace(hybrid_search=search)

        def __init__(self, db=None):
            self.db = db

        async def _recall_hydrate_memories(self, *args, **kwargs):
            return {m.id: m for m in memories}

        async def _apply_supersede_shadowing(self, *args, **kwargs):
            return {}, {}

        async def _apply_supersede_fold(self, *args, **kwargs):
            return None

        async def _recall_trusted_context_ids(self, ids):
            return set(ids)

    lane_db = MagicMock()
    lane_db.commit = AsyncMock()
    lane_db.rollback = AsyncMock()

    class _Session:
        async def __aenter__(self):
            return lane_db

        async def __aexit__(self, *exc):
            return False

    async def binding(_db, _hits, found, *, user_id):
        return found

    stamped: list = []

    class _Repo:
        def __init__(self, db):
            pass

        async def stamp_delivery(self, ids):
            stamped.extend(ids)

    with (
        patch.object(user_facts_lane, "isolated_session", return_value=_Session()),
        patch("services.user_fact_mark.mark_enabled", return_value=False),
        patch.object(user_facts_lane, "_binding_filter", binding),
        patch.object(user_facts_lane, "MemoryRepository", _Repo),
    ):
        out = await user_facts_lane._search(
            _Service(MagicMock()),
            exclude=set(),
            main_facts=0,
            page_rows=0,
            request=RecallRequest(query="q", full=full, k=5),
            user_id="u-1",
            context_id=uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
            stamp_delivery=stamp,
            rows=rows,
            chars=chars,
        )
    return out, search.await_args.kwargs, stamped


@pytest.mark.asyncio
async def test_without_caps_the_lane_returns_two_of_six():
    out, kwargs, stamped = await _capped_search(rows=None, chars=None, facts=6)
    assert len(out) == USER_FACTS_ROWS == 2
    assert kwargs["k"] == 2 + 0 + 10
    assert stamped == [r.memory_id for r in out]


@pytest.mark.asyncio
async def test_a_row_cap_of_five_returns_five_of_six():
    out, kwargs, stamped = await _capped_search(rows=5, chars=None, facts=6)
    assert [r.summary for r in out] == [f"The user fact number {i}" for i in range(5)]
    assert kwargs["k"] == 5 + 0 + 10
    assert len(stamped) == 5


@pytest.mark.asyncio
async def test_the_character_cap_and_the_stamp_follow_what_is_shipped():
    # Each row: 23 characters of summary and 1,000 of content.
    out, _kwargs, stamped = await _capped_search(rows=5, chars=1_100, facts=6, content="x" * 1_000)
    assert [r.content is not None for r in out] == [True, False, False, False]
    assert sum(len(r.summary) + len(r.content or "") for r in out) <= 1_100
    # Only the row shipped with content is stamped.
    assert stamped == [out[0].memory_id]


def test_the_recall_passes_the_stored_caps():
    """``MemoryService.recall`` hands the lane the caps of the search config it
    loaded at its start: ``rows=caps.rows`` and ``chars=caps.chars`` with
    ``caps = stored_lane_caps(search_config)``."""
    source = (SRC / "services" / "memory_service.py").read_text()
    tree = ast.parse(source)
    closure = next(
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "with_user_facts"
    )
    (call,) = [
        node
        for node in ast.walk(closure)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "attach_user_facts"
    ]
    keywords = {kw.arg: ast.unparse(kw.value) for kw in call.keywords}
    assert keywords["rows"] == "caps.rows"
    assert keywords["chars"] == "caps.chars"
    (assign,) = [
        node
        for node in ast.walk(closure)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "caps" for t in node.targets)
    ]
    assert ast.unparse(assign.value) == "stored_lane_caps(search_config)"


@pytest.mark.asyncio
async def test_attach_passes_the_caps_through():
    search = AsyncMock(return_value=[])
    with patch.object(user_facts_lane, "_search", search):
        await attach_user_facts(
            _service(),
            _response(),
            request=RecallRequest(query="q"),
            user_id="u-1",
            context_id=uuid4(),
            workspace_id=uuid4(),
            is_shared_context_read=False,
            content_trusted_only=True,
            rows=7,
            chars=3_000,
        )
    assert search.await_args.kwargs["rows"] == 7
    assert search.await_args.kwargs["chars"] == 3_000
