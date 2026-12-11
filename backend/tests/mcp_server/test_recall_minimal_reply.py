"""``verbosity="minimal"``, recall's own ``max_chars`` floor and the small-budget fit (#3155).

Opt-in only: the default reply is pinned byte for byte by
``test_recall_default_reply_literal.py``. These tests pin what the third
verbosity keeps and drops, the 2,000-character floor (``full`` still needs
10,000), the fit that keeps a small-budget reply within ``max_chars`` without
emptying ``results``, and the size of minimal against compact for the same rows.
"""

from __future__ import annotations

import json
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from mcp_server.tools import memory as mcp_memory
from mcp_server.tools._helpers import _dumps
from models.schemas import (
    ExploreHint,
    FoldedVersions,
    MemoryResponse,
    RecallConfidence,
    RecallHybridWeights,
    RecallResponse,
    RelatedTagItem,
    SupersedeCandidate,
)
from utils.response_budget import MIN_MAX_CHARS, RECALL_MIN_MAX_CHARS, json_chars

CREATED = datetime(2026, 8, 1, 9, 30, tzinfo=UTC)
UPDATED = datetime(2026, 8, 20, 12, 0, tzinfo=UTC)


def _memory(n: int = 1, **overrides: Any) -> MemoryResponse:
    fields: dict[str, Any] = {
        "memory_id": UUID(int=n),
        "summary": f"JWT expiry caused 401 on deploy {n}; fixed with refresh token rotation",
        "context_summary": "Recall when auth starts failing after a deploy",
        "type": "bug-fix",
        "importance": 0.8,
        "scope": "persistent",
        "created_at": CREATED,
        "updated_at": UPDATED,
        "client": "mcp",
        "tags": ["auth", "jwt"],
        "context": None,
        "score": 0.8287090031354203,
    }
    fields.update(overrides)
    return MemoryResponse(**fields)


def _context() -> MagicMock:
    context = MagicMock()
    context.id = UUID("00000000-0000-4000-8000-000000000001")
    context.name = "dev"
    context.display_name = "Development"
    context.is_private = False
    context.is_locked = False
    return context


def _confidence() -> RecallConfidence:
    return RecallConfidence(
        level="high",
        top_score=0.91,
        prominence=0.42,
        relative_margin=2.8,
        result_count=25,
        rationale="Top semantic cosine 0.91, prominence 0.42 above the candidate-pool mean.",
    )


def _related_tags(count: int = 10) -> list[RelatedTagItem]:
    return [
        RelatedTagItem(tag=f"category:topic-{i}", count=10 - i, sample_summary="s")
        for i in range(count)
    ]


def _minimal(result: RecallResponse, **kw: Any) -> dict:
    return mcp_memory._recall_envelope(result, _context(), "minimal", **kw)


# ============================================================================
# The minimal row
# ============================================================================


class TestMinimalRow:
    def test_keys_of_a_plain_row(self):
        item = _minimal(RecallResponse(results=[_memory()]))["results"][0]
        assert list(item) == ["memory_id", "summary", "type"]

    def test_drops_score_importance_and_the_write_dates(self):
        item = _minimal(RecallResponse(results=[_memory()]))["results"][0]
        for key in ("score", "importance", "created_at", "updated_at"):
            assert key not in item
        # Still none of the full-only keys.
        for key in ("context_summary", "scope", "tags", "version"):
            assert key not in item

    def test_summary_is_cut_like_compact(self):
        long = "word " * 80
        compact = mcp_memory._recall_envelope(
            RecallResponse(results=[_memory(summary=long)]), _context(), "compact"
        )["results"][0]
        item = _minimal(RecallResponse(results=[_memory(summary=long)]))["results"][0]
        assert item["summary"] == compact["summary"]
        assert len(item["summary"]) <= 160
        assert item["summary_cut"] is True
        assert list(item)[:3] == ["memory_id", "summary", "summary_cut"]

    def test_content_keys_ride_on_the_top_rows(self):
        row = _memory(content="c" * 1_500, content_truncated=True, content_next_offset=1_500)
        item = _minimal(RecallResponse(results=[row]))["results"][0]
        assert list(item) == [
            "memory_id",
            "summary",
            "content",
            "content_truncated",
            "content_next_offset",
            "type",
        ]

    def test_keeps_the_observed_and_event_fields(self):
        row = _memory(observed_at="2026-08-01", event_start="2026-07-04", event_end="2026-07-05")
        item = _minimal(RecallResponse(results=[row]))["results"][0]
        assert item["observed_at"] == "2026-08-01"
        assert item["observed_weekday"] == "Sat"
        assert (item["event_start"], item["event_end"]) == ("2026-07-04", "2026-07-05")
        assert item["event_weekday"] == "Sat"

    def test_keeps_the_annotations(self):
        later, other, older = uuid4(), uuid4(), uuid4()
        row = _memory(
            superseded_by=later,
            contradicts=[other],
            supersede_candidate=SupersedeCandidate(
                memory_id=older, summary="older", similarity=0.97, verified=True
            ),
            folded=FoldedVersions(count=1, memory_ids=[older]),
        )
        item = _minimal(RecallResponse(results=[row]))["results"][0]
        assert item["superseded_by"] == str(later)
        assert item["contradicts"] == [str(other)]
        assert item["supersede_candidate"]["verified"] is True
        assert item["folded"] == {"count": 1, "memory_ids": [str(older)]}

    def test_date_order_puts_date_after_memory_id(self):
        row = _memory(observed_at="2026-08-01")
        envelope = _minimal(RecallResponse(results=[row]), order="date")
        item = envelope["results"][0]
        assert list(item)[:3] == ["memory_id", "date", "date_source"]
        assert envelope["order"] == "date"


# ============================================================================
# The minimal shell
# ============================================================================


class TestMinimalShell:
    def test_confidence_is_reduced_to_its_level(self):
        envelope = _minimal(RecallResponse(results=[_memory()], confidence=_confidence()))
        assert envelope["confidence"] == {"level": "high"}
        assert list(envelope)[:4] == ["confidence", "status", "results", "count"]

    def test_no_confidence_stays_absent(self):
        assert "confidence" not in _minimal(RecallResponse(results=[_memory()]))

    def test_drops_the_context_fields_related_tags_and_hint(self):
        result = RecallResponse(
            results=[_memory()], related_tags=_related_tags(), hint="More rows: list(tags=...)."
        )
        envelope = _minimal(result)
        assert not [key for key in envelope if key.startswith("context_")]
        assert "related_tags" not in envelope
        assert "hint" not in envelope

    def test_keeps_the_signals_an_agent_acts_on(self):
        result = RecallResponse(
            results=[],
            tag_suggestions={"atuh": ["auth"]},
            degraded=True,
            degraded_reason="embedding_unavailable",
            hybrid_weights=RecallHybridWeights(semantic_weight=0.3, bm25_weight=0.7),
            explore_hints=[ExploreHint(memory_id=UUID(int=7), reason="high_centrality")],
        )
        envelope = _minimal(result)
        assert envelope["tag_suggestions"] == {"atuh": ["auth"]}
        assert envelope["degraded"] is True
        assert envelope["degraded_reason"] == "embedding_unavailable"
        assert envelope["hybrid_weights"]["semantic_weight"] == 0.3
        assert envelope["explore_hints"] == [
            {"memory_id": str(UUID(int=7)), "reason": "high_centrality"}
        ]
        assert envelope["status"] == "success" and envelope["count"] == 0

    def test_keeps_the_omitted_hints_reason(self):
        envelope = _minimal(RecallResponse(results=[]), explore_hints_omitted="not_listed")
        assert envelope["explore_hints_omitted"] == "not_listed"

    def test_user_facts_rows_are_minimal_without_content(self):
        fact = _memory(9, type="fact", content="the user's fact in full", observed_at="2026-08-01")
        envelope = _minimal(RecallResponse(results=[_memory()], user_facts=[fact]))
        assert envelope["user_facts"] == [
            {
                "memory_id": str(UUID(int=9)),
                "summary": fact.summary,
                "type": "fact",
                "observed_at": "2026-08-01",
                "observed_weekday": "Sat",
            }
        ]

    def test_an_empty_lane_stays_present(self):
        assert _minimal(RecallResponse(results=[], user_facts=[]))["user_facts"] == []

    def test_compact_and_full_keep_their_shell(self):
        result = RecallResponse(
            results=[_memory()], confidence=_confidence(), related_tags=_related_tags(2)
        )
        for verbosity in ("compact", "full"):
            envelope = mcp_memory._recall_envelope(result, _context(), verbosity)
            assert envelope["confidence"] == _confidence().model_dump()
            assert envelope["context_id"] == str(_context().id)
            assert "related_tags" in envelope


# ============================================================================
# The fit: a small-budget reply stays within max_chars and keeps its top row
# ============================================================================


def _heavy_shell(results: list[MemoryResponse], **kw: Any) -> RecallResponse:
    """A recall whose shell alone is large: confidence, 10 tags, two lane rows, hints."""
    facts = [_memory(90 + i, type="fact", summary="u" * 400, content="f" * 1_500) for i in (0, 1)]
    return RecallResponse(
        results=results,
        confidence=_confidence(),
        related_tags=_related_tags(),
        user_facts=facts,
        explore_hints=[
            ExploreHint(memory_id=UUID(int=50 + i), reason="unexplored_neighbor") for i in (0, 1, 2)
        ],
        hint="Rows with this tag are more than the page shows: list(tags=['x']).",
        **kw,
    )


class TestSmallBudgetFit:
    @pytest.mark.parametrize("verbosity", ["compact", "minimal"])
    @pytest.mark.parametrize("budget", [2_000, 2_500, 3_000, 4_000])
    def test_the_reply_fits_and_keeps_a_row(self, verbosity, budget):
        rows = [_memory(i, summary="s " * 200, content="x" * 1_500) for i in range(1, 6)]
        reply = mcp_memory._recall_reply(_heavy_shell(rows), _context(), verbosity, budget)
        assert len(_dumps(reply)) <= budget
        assert reply["results"], "the top row is always kept"
        assert reply["results"][0]["memory_id"] == str(UUID(int=1))
        assert reply["count"] == len(reply["results"])
        if len(reply["results"]) < 5:
            assert reply["truncated"] is True

    @staticmethod
    def _shell_without(result: RecallResponse, *keys: str) -> int:
        """Characters of the compact envelope without ``keys`` and without lane content."""
        envelope = mcp_memory._recall_envelope(result, _context(), "compact")
        envelope = {k: v for k, v in envelope.items() if k not in keys}
        if "user_facts" in envelope:
            envelope["user_facts"] = [
                {k: v for k, v in item.items() if k != "content"} for item in envelope["user_facts"]
            ]
        return json_chars(envelope)

    def test_related_tags_and_hint_go_first(self):
        result = _heavy_shell([_memory(1)])
        budget = self._shell_without(result, "related_tags", "hint") + 40
        reply = mcp_memory._recall_reply(result, _context(), "compact", budget)
        assert len(_dumps(reply)) <= budget
        assert "related_tags" not in reply and "hint" not in reply
        assert "explore_hints" in reply and "user_facts" in reply
        assert reply["count"] == 1 and "truncated" not in reply

    def test_then_explore_hints(self):
        result = _heavy_shell([_memory(1)])
        budget = self._shell_without(result, "related_tags", "hint", "explore_hints") + 40
        reply = mcp_memory._recall_reply(result, _context(), "compact", budget)
        assert len(_dumps(reply)) <= budget
        assert "explore_hints" not in reply and "user_facts" in reply
        assert reply["results"][0]["memory_id"] == str(UUID(int=1))

    def test_user_facts_go_last(self):
        result = _heavy_shell([_memory(1)])
        budget = (
            self._shell_without(result, "related_tags", "hint", "explore_hints", "user_facts") + 40
        )
        reply = mcp_memory._recall_reply(result, _context(), "compact", budget)
        assert len(_dumps(reply)) <= budget
        assert "user_facts" not in reply and "explore_hints" not in reply
        assert reply["results"][0]["memory_id"] == str(UUID(int=1))
        # The verdict and the context fields are not shell to trim.
        assert reply["confidence"]["level"] == "high" and "context_id" in reply

    def test_an_oversized_top_row_is_kept_over_budget(self):
        # As public recall does: one row the caller can read beats results: [].
        row = _memory(1, observed_at="2026-08-01", contradicts=[uuid4() for _ in range(80)])
        reply = mcp_memory._recall_reply(
            RecallResponse(results=[row, _memory(2)]), _context(), "minimal", 2_000
        )
        assert [item["memory_id"] for item in reply["results"]] == [str(UUID(int=1))]
        assert reply["count"] == 1 and reply["truncated"] is True
        assert len(_dumps(reply)) > 2_000

    def test_a_single_oversized_row_is_not_marked_truncated(self):
        row = _memory(1, contradicts=[uuid4() for _ in range(80)])
        reply = mcp_memory._recall_reply(RecallResponse(results=[row]), _context(), "full", 2_000)
        assert reply["count"] == 1 and "truncated" not in reply

    def test_an_empty_recall_trims_its_shell(self):
        reply = mcp_memory._recall_reply(_heavy_shell([]), _context(), "compact", 2_000)
        assert len(_dumps(reply)) <= 2_000
        assert reply["results"] == [] and reply["count"] == 0
        assert "truncated" not in reply

    def test_a_reply_that_fits_is_untouched(self):
        rows = [_memory(i) for i in range(1, 6)]
        result = _heavy_shell(rows)
        for verbosity in ("compact", "full", "minimal"):
            envelope = mcp_memory._recall_envelope(result, _context(), verbosity)
            reply = mcp_memory._recall_reply(result, _context(), verbosity, 100_000)
            assert reply == envelope

    def test_a_cut_that_leaves_rows_keeps_the_shell(self):
        # The existing rule: rows are cut to the prefix that fits; the shell
        # is trimmed only when not one row would fit.
        rows = [_memory(i, summary="s " * 200) for i in range(1, 30)]
        result = RecallResponse(results=rows, related_tags=_related_tags())
        reply = mcp_memory._recall_reply(result, _context(), "compact", 4_000)
        assert reply["truncated"] is True and reply["results"]
        assert "related_tags" in reply
        assert len(_dumps(reply)) <= 4_000

    def test_a_full_cut_never_overshoots_and_keeps_the_shell(self):
        # A full reply that both omits context_summary and cuts rows used to
        # end up to 16 characters over max_chars (the bound reserved room for
        # context_summary_omitted, not for truncated). That overshoot must be
        # met by cutting one more row, never by trimming the shell.
        rows = [_memory(i, summary="s" * 300, context_summary="c" * 200) for i in range(1, 101)]
        facts = [_memory(90 + i, type="fact", summary="u" * 200) for i in (0, 1, 2)]
        for with_tags in (True, False):
            result = RecallResponse(
                results=rows,
                user_facts=facts,
                related_tags=_related_tags() if with_tags else [],
            )
            for budget in range(20_000, 20_800, 7):
                reply = mcp_memory._recall_reply(result, _context(), "full", budget)
                assert len(_dumps(reply)) <= budget, (with_tags, budget)
                assert reply["truncated"] is True and reply["results"], budget
                assert reply["count"] == len(reply["results"])
                assert "user_facts" in reply, (with_tags, budget)
                if with_tags:
                    assert "related_tags" in reply, budget


# ============================================================================
# The size of minimal against compact, for the same rows (#3155 Done-when)
# ============================================================================


def _sized_result(full: int) -> RecallResponse:
    """A k=5 recall: 5 rows with ~200-character summaries, ``full`` of them with
    1,200 characters of content, a full confidence block and 10 related tags."""
    rows = [
        _memory(
            i,
            summary=(
                f"Deploy {i}: the refresh token rotation stopped the 401 storm after the JWT "
                "expiry change; the fix moved token refresh into the gateway and added a "
                "retry with jitter for the background workers."
            ),
            content=("c" * 1_200) if i <= full else None,
        )
        for i in range(1, 6)
    ]
    return RecallResponse(results=rows, confidence=_confidence(), related_tags=_related_tags())


# Measured when #3155 landed, in characters of the reply a client receives:
#   full=0: compact 2,595, minimal 1,362 (-1,233, -47.5%)
#   full=3: compact 6,234, minimal 5,001 (-1,233, -19.8%)
# compact is pinned exactly (the opt-in must not move it); minimal under a ceiling.
_COMPACT_CHARS = {0: 2_595, 3: 6_234}
_MINIMAL_CEILING = {0: 1_400, 3: 5_050}


@pytest.mark.parametrize("full", [0, 3])
def test_minimal_is_smaller_than_compact_for_the_same_rows(full):
    result = _sized_result(full)
    compact = len(_dumps(mcp_memory._recall_reply(result, _context(), "compact", 20_000)))
    minimal = len(_dumps(mcp_memory._recall_reply(result, _context(), "minimal", 20_000)))
    # The rows keep their summaries and content; what goes is per-row metadata
    # (score, importance, created_at, updated_at) and the shell's confidence
    # detail, context fields and related tags.
    assert compact == _COMPACT_CHARS[full], (compact, minimal)
    assert minimal <= _MINIMAL_CEILING[full], (compact, minimal)
    assert compact - minimal >= 1_200, (compact, minimal)
    if full == 0:
        assert minimal <= compact * 0.55, (compact, minimal)


# ============================================================================
# Through the handler: the floor, the full refusal, the deployment default
# ============================================================================


def _get_db_yielding(db):
    async def mock_get_db():
        yield db

    return mock_get_db


async def _handle(args: dict, default_verbosity: str = "compact") -> dict:
    service = MagicMock()
    service.recall = AsyncMock(
        return_value=RecallResponse(results=[_memory()], confidence=_confidence())
    )
    service.record_delivery = AsyncMock(return_value=True)
    settings = SimpleNamespace(
        mcp_recall_default_verbosity=default_verbosity, mcp_recall_default_full=3
    )
    with ExitStack() as stack:
        stack.enter_context(patch("config.settings.get_settings", return_value=settings))
        stack.enter_context(patch("db.base.get_db", new=_get_db_yielding(AsyncMock())))
        stack.enter_context(
            patch(
                "mcp_server.tools.memory._resolve_context_for_read",
                new=AsyncMock(return_value=_context()),
            )
        )
        stack.enter_context(
            patch("mcp_server.tools.memory._touch_context_last_used", new=AsyncMock())
        )
        stack.enter_context(patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()))
        stack.enter_context(
            patch("services.memory_service.MemoryService", new=MagicMock(return_value=service))
        )
        result = await mcp_memory.handle_recall(
            {"query": "q", "context_id": str(uuid4()), **args}, "u", None
        )
    return json.loads(result[0].text)


class TestHandler:
    def test_the_floors(self):
        assert RECALL_MIN_MAX_CHARS == 2_000
        assert MIN_MAX_CHARS == 10_000  # the other tools keep the shared floor

    async def test_minimal_is_accepted(self):
        payload = await _handle({"verbosity": "minimal"})
        assert payload["status"] == "success"
        assert payload["confidence"] == {"level": "high"}
        assert list(payload["results"][0]) == ["memory_id", "summary", "type"]

    @pytest.mark.parametrize("verbosity", ["compact", "minimal", None])
    async def test_the_recall_floor_is_2000(self, verbosity):
        args = {"max_chars": RECALL_MIN_MAX_CHARS}
        if verbosity is not None:
            args["verbosity"] = verbosity
        assert (await _handle(args))["status"] == "success"

    async def test_under_the_floor_is_refused(self):
        payload = await _handle({"verbosity": "minimal", "max_chars": RECALL_MIN_MAX_CHARS - 1})
        assert payload["error"] == "validation_error"
        assert "between 2000 and 100000" in payload["message"]

    async def test_full_under_10000_is_refused(self):
        payload = await _handle({"verbosity": "full", "max_chars": 9_999})
        assert payload["error"] == "validation_error"
        assert "10000" in payload["message"]
        assert "compact" in payload["message"] and "minimal" in payload["message"]
        assert "max_chars" in payload["message"]

    async def test_full_at_10000_is_served(self):
        payload = await _handle({"verbosity": "full", "max_chars": MIN_MAX_CHARS})
        assert payload["status"] == "success"

    async def test_a_full_deployment_default_under_10000_is_refused(self):
        payload = await _handle({"max_chars": 5_000}, default_verbosity="full")
        assert payload["error"] == "validation_error"
        assert "10000" in payload["message"]
        # The caller can still ask for a smaller verbosity explicitly.
        served = await _handle({"max_chars": 5_000, "verbosity": "minimal"}, "full")
        assert served["status"] == "success"

    async def test_bad_verbosity_names_all_three(self):
        payload = await _handle({"verbosity": "tiny"})
        assert payload["error"] == "validation_error"
        for value in ("compact", "minimal", "full"):
            assert value in payload["message"]


def test_the_deployment_default_stays_compact_or_full(monkeypatch):
    from pydantic import ValidationError

    from config.settings import Settings

    monkeypatch.setenv("MCP_RECALL_DEFAULT_VERBOSITY", "minimal")
    with pytest.raises(ValidationError):
        Settings()


class TestToolSchema:
    @staticmethod
    def _recall_tool() -> dict:
        from mcp_server.tools._definitions import get_tool_definitions

        return next(t for t in get_tool_definitions() if t["name"] == "recall")

    def test_verbosity_enum_and_floor(self):
        props = self._recall_tool()["inputSchema"]["properties"]
        assert props["verbosity"]["enum"] == ["compact", "minimal", "full"]
        assert props["verbosity"]["default"] == "compact"
        assert props["max_chars"]["minimum"] == RECALL_MIN_MAX_CHARS

    def test_description_names_minimal(self):
        description = self._recall_tool()["description"]
        assert "'minimal' drops score, importance" in description
