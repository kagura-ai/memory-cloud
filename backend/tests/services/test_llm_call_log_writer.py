"""Unit tests for LLMCallLogWriter (#474).

Mocked-DB tests — match ``test_reporter_cost_grade.py`` style so the
suite runs without a Docker container. Database-level CHECK constraints
and DDL audit live in ``tests/integration/test_llm_call_log_schema.py``.

Coverage:

- Input validation (caller / call_type / paid_by enums, forbidden 'sleep',
  nullability matrix per caller).
- Cost computation happy path (single axis, multi axis).
- Pricing-miss propagation: any unit_type miss → ``cost_usd = 0`` +
  ``call_metadata.pricing_miss = true``.
- Row construction: identity columns, usage columns, and metadata land
  on the inserted ``LLMCallLog`` instance via ``db.add(...)``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from models.llm_call_log import LLMCallLog
from services.llm_call_log_writer import LLMCallLogWriter


@pytest.fixture
def mock_db():
    db = AsyncMock()
    db.add = MagicMock()
    db.flush = AsyncMock()
    return db


@pytest.fixture
def mock_pricing():
    """Pricing service mock — tests configure ``compute_cost_usd`` per case."""
    pricing = MagicMock()
    pricing.compute_cost_usd = AsyncMock()
    return pricing


@pytest.fixture
def writer(mock_db, mock_pricing):
    return LLMCallLogWriter(db=mock_db, pricing=mock_pricing)


def _added_row(mock_db) -> LLMCallLog:
    """Return the LLMCallLog instance passed to ``db.add()`` (exactly one)."""
    rows = [
        call.args[0] for call in mock_db.add.call_args_list if isinstance(call.args[0], LLMCallLog)
    ]
    assert len(rows) == 1, f"expected 1 LLMCallLog row, got {len(rows)}"
    return rows[0]


class TestInputValidation:
    """Defense-in-depth enum + nullability checks at the writer boundary."""

    @pytest.mark.asyncio
    async def test_invalid_caller_raises(self, writer):
        with pytest.raises(ValueError, match="invalid caller"):
            await writer.record(
                caller="bogus",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
            )

    @pytest.mark.asyncio
    async def test_forbidden_sleep_caller_raises(self, writer):
        """Sleep cost belongs in sleep_reports, not llm_call_log."""
        with pytest.raises(ValueError, match="caller 'sleep' is not allowed"):
            await writer.record(
                caller="sleep",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
                user_id="u",
                workspace_id=uuid4(),
                context_id=uuid4(),
            )

    @pytest.mark.asyncio
    async def test_invalid_call_type_raises(self, writer):
        with pytest.raises(ValueError, match="invalid call_type"):
            await writer.record(
                caller="admin",
                call_type="audio",
                provider="anthropic",
                model="claude-sonnet-4-6",
            )

    @pytest.mark.asyncio
    async def test_invalid_paid_by_raises(self, writer):
        with pytest.raises(ValueError, match="invalid paid_by"):
            await writer.record(
                caller="admin",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
                paid_by="user",
            )

    @pytest.mark.asyncio
    async def test_recall_caller_requires_full_identity(self, writer):
        """recall / rerank / ask must carry (user_id, workspace_id, context_id)."""
        with pytest.raises(ValueError, match="missing.*user_id"):
            await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                # no user_id, no workspace_id, no context_id
            )

    @pytest.mark.asyncio
    async def test_supersede_verify_caller_requires_full_identity(self, writer):
        """#2019: the ingest-time judge always runs for one memory's
        (user, workspace, context), so a row without them is a caller bug."""
        with pytest.raises(ValueError, match="missing.*context_id"):
            await writer.record(
                caller="supersede_verify",
                call_type="completion",
                provider="openai",
                model="gpt-5-nano",
                user_id="u",
                workspace_id="11111111-1111-1111-1111-111111111111",
            )

    @pytest.mark.asyncio
    async def test_subscription_pricing_excluded_for_supersede_verify_only(
        self, writer, mock_pricing
    ):
        """#2019: the judge's rows follow the cost aggregation's Sleep-leg rule
        (subscription rows are not a per-token price); recall keeps the lookup
        it always had."""
        mock_pricing.compute_cost_usd.return_value = 0.001
        identity = {
            "user_id": "u",
            "workspace_id": "11111111-1111-1111-1111-111111111111",
            "context_id": "22222222-2222-2222-2222-222222222222",
        }
        await writer.record(
            caller="supersede_verify",
            call_type="completion",
            provider="openai",
            model="gpt-5-nano",
            input_tokens=10,
            **identity,
        )
        assert mock_pricing.compute_cost_usd.await_args.kwargs["exclude_subscription"] is True
        await writer.record(
            caller="recall",
            call_type="embedding",
            provider="openai",
            model="text-embedding-3-small",
            embedding_tokens=10,
            **identity,
        )
        assert mock_pricing.compute_cost_usd.await_args.kwargs["exclude_subscription"] is False

    @pytest.mark.asyncio
    async def test_subscription_pricing_excluded_for_recall_selector_completions(
        self, writer, mock_pricing
    ):
        """#2154: recall's completion rows (the LLM selector stage) are priced by
        the judge's rule, so the dashboards price every completion the same way;
        recall embeddings and reranks keep their lookup."""
        mock_pricing.compute_cost_usd.return_value = 0.001
        identity = {
            "user_id": "u",
            "workspace_id": "11111111-1111-1111-1111-111111111111",
            "context_id": "22222222-2222-2222-2222-222222222222",
        }
        await writer.record(
            caller="recall",
            call_type="completion",
            provider="openai",
            model="gpt-5-nano",
            input_tokens=10,
            call_metadata={"stage": "llm_selector"},
            **identity,
        )
        assert mock_pricing.compute_cost_usd.await_args.kwargs["exclude_subscription"] is True
        await writer.record(
            caller="recall",
            call_type="rerank",
            provider="cohere",
            model="rerank-v3.5",
            rerank_search_units=1,
            **identity,
        )
        assert mock_pricing.compute_cost_usd.await_args.kwargs["exclude_subscription"] is False

    @pytest.mark.asyncio
    async def test_user_fact_mark_completion_skips_subscription_rows(
        self, writer, mock_pricing, mock_db
    ):
        """#3068: the user-fact mark is a completion on the Sleep judge model and
        is priced by the judge's rule: with only a subscription row for its model
        the row is a pricing miss (cost unknown), like supersede_verify."""

        async def subscription_only(**kwargs):
            # A subscription row is the only price: found only when not excluded.
            return None if kwargs["exclude_subscription"] else 0.0

        mock_pricing.compute_cost_usd.side_effect = subscription_only
        await writer.record(
            caller="user_fact_mark",
            call_type="completion",
            provider="ollama_cloud",
            model="judge-model",
            input_tokens=10,
            output_tokens=2,
            user_id="u",
            workspace_id="11111111-1111-1111-1111-111111111111",
            context_id="22222222-2222-2222-2222-222222222222",
        )
        row = _added_row(mock_db)
        assert row.cost_usd == Decimal("0")
        assert row.call_metadata == {"pricing_miss": True}
        assert all(
            call.kwargs["exclude_subscription"] is True
            for call in mock_pricing.compute_cost_usd.await_args_list
        )

    @pytest.mark.asyncio
    async def test_user_fact_mark_caller_requires_full_identity(self, writer):
        """#3068: the mark always judges one memory of one (user, workspace,
        context), so a row without them is a caller bug."""
        with pytest.raises(ValueError, match="missing.*context_id"):
            await writer.record(
                caller="user_fact_mark",
                call_type="completion",
                provider="openai",
                model="gpt-5-nano",
                user_id="u",
                workspace_id="11111111-1111-1111-1111-111111111111",
            )

    @pytest.mark.asyncio
    async def test_admin_caller_allows_null_identity(self, writer, mock_pricing):
        """admin caller may legitimately run without user/workspace/context."""
        mock_pricing.compute_cost_usd.return_value = 0.0
        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
        )
        # No exception → identity-optional contract honored.

    @pytest.mark.asyncio
    async def test_negative_usage_value_rejected(self, writer):
        """Negative usage counts raise ValueError, not silent drop.

        Defends against a bad caller passing a negative token count: the
        row would otherwise INSERT with cost_usd=0 (the filter excludes
        the axis from cost computation) and no signal would surface.
        """
        with pytest.raises(ValueError, match="input_tokens=-1 must be >= 0"):
            await writer.record(
                caller="admin",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
                input_tokens=-1,
            )

    @pytest.mark.asyncio
    async def test_completion_rejects_embedding_tokens(self, writer):
        """call_type='completion' must not populate embedding_tokens.

        Without this guard a caller could write a completion row with
        only embedding_tokens populated, resulting in cost_usd=0 (the
        pricing lookup uses unit_type='embedding_tokens' which has no
        rows for the completion model). The row would land silently
        under-counted and undetectable in dashboards.
        """
        with pytest.raises(
            ValueError, match=r"call_type='completion' does not allow embedding_tokens"
        ):
            await writer.record(
                caller="admin",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
                embedding_tokens=100,
            )

    @pytest.mark.asyncio
    async def test_completion_rejects_zero_value_on_disallowed_axis(self, writer):
        """Disallowed axis with value=0 (non-None) also raises.

        Downstream queries may treat ``IS NOT NULL`` as "this axis was
        relevant for this row"; permitting ``embedding_tokens=0`` on a
        completion row would write dirty data through that filter
        (Copilot loop 2 #3 — loop-1 fix only guarded value > 0).
        """
        with pytest.raises(
            ValueError, match=r"call_type='completion' does not allow embedding_tokens"
        ):
            await writer.record(
                caller="admin",
                call_type="completion",
                provider="anthropic",
                model="claude-sonnet-4-6",
                input_tokens=100,
                embedding_tokens=0,
            )

    @pytest.mark.asyncio
    async def test_embedding_rejects_input_tokens(self, writer):
        """call_type='embedding' must not populate input_tokens."""
        with pytest.raises(ValueError, match=r"call_type='embedding' does not allow input_tokens"):
            await writer.record(
                caller="admin",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                input_tokens=100,
            )

    @pytest.mark.asyncio
    async def test_rerank_rejects_both_token_axes(self, writer):
        """call_type='rerank' must populate exactly one of rerank_tokens / rerank_search_units.

        Voyage uses rerank_tokens, Cohere uses rerank_search_units. Both
        populated indicates a writer-side bug — the caller can't be both
        providers at once.
        """
        with pytest.raises(ValueError, match=r"call_type='rerank' must populate exactly one"):
            await writer.record(
                caller="admin",
                call_type="rerank",
                provider="voyage",
                model="rerank-2",
                rerank_tokens=100,
                rerank_search_units=10,
            )

    @pytest.mark.asyncio
    async def test_rerank_rejects_no_axis_populated(self, writer):
        """rerank with neither axis populated raises ValueError.

        Voyage / Cohere always return a usage figure from a successful
        rerank call, so a zero-axis rerank row is a caller-side bug,
        not a degenerate audit case (Copilot loop 5 #1). The "exactly
        one" contract enforces both rejection paths: both populated
        AND neither populated.
        """
        with pytest.raises(ValueError, match=r"call_type='rerank' must populate exactly one"):
            await writer.record(
                caller="admin",
                call_type="rerank",
                provider="voyage",
                model="rerank-2",
                # Neither rerank_tokens nor rerank_search_units set.
            )

    @pytest.mark.asyncio
    async def test_rerank_rejects_both_axes_with_zero_value(self, writer):
        """Exclusivity check fires even when one axis is 0 (non-None).

        Loop-2 fix only tracked rerank axes inside ``if value > 0:``,
        so ``rerank_tokens=0`` + ``rerank_search_units=10`` would bypass
        the check and store both columns as non-NULL — ambiguous for
        downstream queries that key off ``IS NOT NULL`` (Copilot loop 3 #1).
        """
        with pytest.raises(ValueError, match=r"call_type='rerank' must populate exactly one"):
            await writer.record(
                caller="admin",
                call_type="rerank",
                provider="voyage",
                model="rerank-2",
                rerank_tokens=0,
                rerank_search_units=10,
            )

    @pytest.mark.asyncio
    async def test_rerank_accepts_voyage_tokens(self, writer, mock_pricing, mock_db):
        """rerank with rerank_tokens only (Voyage) is allowed."""
        mock_pricing.compute_cost_usd.return_value = 0.000005
        await writer.record(
            caller="admin",
            call_type="rerank",
            provider="voyage",
            model="rerank-2",
            rerank_tokens=100,
        )
        row = _added_row(mock_db)
        assert row.rerank_tokens == 100
        assert row.rerank_search_units is None

    @pytest.mark.asyncio
    async def test_rerank_accepts_cohere_search_units(self, writer, mock_pricing, mock_db):
        """rerank with rerank_search_units only (Cohere) is allowed."""
        mock_pricing.compute_cost_usd.return_value = 0.002
        await writer.record(
            caller="admin",
            call_type="rerank",
            provider="cohere",
            model="rerank-3.5",
            rerank_search_units=1,
        )
        row = _added_row(mock_db)
        assert row.rerank_search_units == 1
        assert row.rerank_tokens is None


class TestCostComputation:
    """Write-time cost snapshot, single and multi-axis."""

    @pytest.mark.asyncio
    async def test_single_axis_cost(self, writer, mock_pricing, mock_db):
        """embedding call → one pricing lookup + cost on the inserted row."""
        mock_pricing.compute_cost_usd.return_value = 0.0001

        await writer.record(
            caller="recall",
            call_type="embedding",
            provider="openai",
            model="text-embedding-3-small",
            user_id="u",
            workspace_id=uuid4(),
            context_id=uuid4(),
            embedding_tokens=512,
        )

        # Only one priced axis (embedding_tokens), so only one lookup.
        assert mock_pricing.compute_cost_usd.call_count == 1
        kwargs = mock_pricing.compute_cost_usd.call_args.kwargs
        assert kwargs["unit_type"] == "embedding_tokens"
        assert kwargs["units"] == 512

        row = _added_row(mock_db)
        assert row.cost_usd == Decimal("0.0001")
        # Without a pricing miss the metadata flag is absent.
        assert row.call_metadata is None or "pricing_miss" not in row.call_metadata

    @pytest.mark.asyncio
    async def test_multi_axis_cost_sum(self, writer, mock_pricing, mock_db):
        """completion call sums input + output + cached_input pricings."""

        # Return distinct values per axis so the test can verify ordering
        # and that all three were summed.
        async def fake_compute_cost_usd(**kwargs):
            return {
                "input_tokens": 0.5,
                "output_tokens": 1.5,
                "cache_read_tokens": 0.05,
            }[kwargs["unit_type"]]

        mock_pricing.compute_cost_usd.side_effect = fake_compute_cost_usd

        await writer.record(
            caller="ask",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
            user_id="u",
            workspace_id=uuid4(),
            context_id=uuid4(),
            input_tokens=100,
            output_tokens=50,
            cached_input_tokens=10,
        )

        # Three priced axes → three lookups.
        assert mock_pricing.compute_cost_usd.call_count == 3

        row = _added_row(mock_db)
        # 0.5 + 1.5 + 0.05 = 2.05
        assert row.cost_usd == Decimal("2.05")

    @pytest.mark.asyncio
    async def test_zero_and_none_axes_are_skipped(self, writer, mock_pricing):
        """Only positive non-None counts trigger a pricing lookup."""
        mock_pricing.compute_cost_usd.return_value = 0.1

        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
            input_tokens=100,  # priced
            output_tokens=0,  # skipped (zero)
            cached_input_tokens=None,  # skipped (None)
        )

        # Only input_tokens → one lookup.
        assert mock_pricing.compute_cost_usd.call_count == 1
        assert mock_pricing.compute_cost_usd.call_args.kwargs["unit_type"] == "input_tokens"

    @pytest.mark.asyncio
    async def test_pricing_miss_collapses_cost_to_zero_with_flag(
        self, writer, mock_pricing, mock_db
    ):
        """Any miss → cost_usd=0 AND call_metadata.pricing_miss=true.

        A partial-sum return path would understate cost silently; the
        flag carries the signal instead.
        """

        # Two axes priced; the second returns None (lookup miss).
        async def partial_miss(**kwargs):
            return 0.5 if kwargs["unit_type"] == "input_tokens" else None

        mock_pricing.compute_cost_usd.side_effect = partial_miss

        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="newly-released-model",
            input_tokens=100,
            output_tokens=50,
        )

        row = _added_row(mock_db)
        assert row.cost_usd == Decimal("0")
        assert row.call_metadata == {"pricing_miss": True}

    @pytest.mark.asyncio
    async def test_pricing_miss_preserves_existing_metadata(self, writer, mock_pricing, mock_db):
        """pricing_miss flag merges with caller-supplied metadata; doesn't replace."""
        mock_pricing.compute_cost_usd.return_value = None

        await writer.record(
            caller="admin",
            call_type="embedding",
            provider="cohere",
            model="embed-experimental",
            embedding_tokens=100,
            call_metadata={"request_id": "req_abc"},
        )

        row = _added_row(mock_db)
        assert row.call_metadata == {"request_id": "req_abc", "pricing_miss": True}

    @pytest.mark.asyncio
    async def test_no_priced_axes_writes_zero_cost(self, writer, mock_pricing, mock_db):
        """A degenerate call with no usage counts writes a 0-cost row (no miss flag).

        This is the documented contract — a writer call with no token
        counts at all (e.g. a completion that returned an empty result)
        is valid and stores cost=0 without setting pricing_miss.
        """
        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
        )

        assert mock_pricing.compute_cost_usd.call_count == 0
        row = _added_row(mock_db)
        assert row.cost_usd == Decimal("0")
        assert row.call_metadata is None


class TestRowConstruction:
    """Identity + usage columns land on the inserted LLMCallLog instance."""

    @pytest.mark.asyncio
    async def test_uuid_string_coerced_to_uuid(self, writer, mock_pricing, mock_db):
        """workspace_id / context_id accept str AND UUID; both end up as UUID."""
        mock_pricing.compute_cost_usd.return_value = 0.0

        ws_uuid = uuid4()
        ctx_uuid = uuid4()
        await writer.record(
            caller="recall",
            call_type="embedding",
            provider="openai",
            model="text-embedding-3-small",
            user_id="u",
            workspace_id=str(ws_uuid),  # passed as str
            context_id=ctx_uuid,  # passed as UUID
            embedding_tokens=10,
        )

        row = _added_row(mock_db)
        assert row.workspace_id == ws_uuid
        assert row.context_id == ctx_uuid

    @pytest.mark.asyncio
    async def test_occurred_at_defaults_to_now(self, writer, mock_pricing, mock_db):
        """No occurred_at → writer fills in current UTC."""
        mock_pricing.compute_cost_usd.return_value = 0.0

        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
            input_tokens=10,
        )

        row = _added_row(mock_db)
        # ``utcnow()`` returns a naive datetime, not None.
        assert row.occurred_at is not None
        assert row.occurred_at.tzinfo is None

    @pytest.mark.asyncio
    async def test_explicit_occurred_at_passed_to_pricing_and_row(
        self, writer, mock_pricing, mock_db
    ):
        """Caller-supplied occurred_at is used for both pricing lookup and row."""
        mock_pricing.compute_cost_usd.return_value = 0.5
        ts = datetime(2026, 1, 1, 12, 0, 0)

        await writer.record(
            caller="admin",
            call_type="completion",
            provider="anthropic",
            model="claude-sonnet-4-6",
            input_tokens=100,
            occurred_at=ts,
        )

        row = _added_row(mock_db)
        assert row.occurred_at == ts
        # Pricing was looked up at the same timestamp (snapshot semantics).
        assert mock_pricing.compute_cost_usd.call_args.kwargs["started_at"] == ts

    @pytest.mark.asyncio
    async def test_flush_called_so_caller_can_read_id(self, writer, mock_pricing, mock_db):
        """db.flush() is awaited so the caller can access row.id."""
        mock_pricing.compute_cost_usd.return_value = 0.0
        await writer.record(
            caller="admin",
            call_type="embedding",
            provider="openai",
            model="text-embedding-3-small",
            embedding_tokens=1,
        )
        mock_db.flush.assert_awaited_once()


class TestFailOnErrorSemantics:
    """#475 PR-3 fail_on_error contract for read-path callers (recall).

    Sleep / admin write-path callers keep the default ``fail_on_error=True``
    so a missed ledger row surfaces as an exception. Recall pages a writer
    flake or ``llm_pricing`` outage into a structured warning and a
    ``None`` return so the user-facing recall response never 500s on
    observability infrastructure.

    Validation errors (bad enum, missing identity) always raise — see
    ``test_fail_on_error_false_does_not_suppress_validation`` — because
    they signal caller-side programming bugs that should not silently
    hide behind a warning log.
    """

    @pytest.mark.asyncio
    async def test_fail_on_error_true_is_default_and_raises_on_flush(
        self, writer, mock_pricing, mock_db
    ):
        """Default behavior unchanged: flush exceptions propagate."""
        mock_pricing.compute_cost_usd.return_value = 0.0001
        mock_db.flush.side_effect = RuntimeError("connection reset")

        with pytest.raises(RuntimeError, match="connection reset"):
            await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                user_id="u",
                workspace_id=uuid4(),
                context_id=uuid4(),
                embedding_tokens=100,
                # fail_on_error not passed — uses True default
            )

    @pytest.mark.asyncio
    async def test_fail_on_error_false_swallows_flush_and_returns_none(
        self, writer, mock_pricing, mock_db
    ):
        """Read-path opt-in: flush failure → warn log + None return."""
        mock_pricing.compute_cost_usd.return_value = 0.0001
        mock_db.flush.side_effect = RuntimeError("connection reset")

        with capture_logs() as captured:
            result = await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                user_id="u",
                workspace_id=uuid4(),
                context_id=uuid4(),
                embedding_tokens=100,
                fail_on_error=False,
            )

        assert result is None
        warn_events = [e for e in captured if e.get("event") == "llm_call_log_write_failed"]
        assert len(warn_events) == 1
        ev = warn_events[0]
        assert ev["caller"] == "recall"
        assert ev["call_type"] == "embedding"
        assert ev["provider"] == "openai"
        assert ev["model"] == "text-embedding-3-small"
        assert ev["error_type"] == "RuntimeError"
        # Credential-handling rule: str(exc) must never leak into the log
        # event (memory d5d09cd9). Verify no field carries the message.
        assert all("connection reset" not in str(v) for v in ev.values())

    @pytest.mark.asyncio
    async def test_fail_on_error_false_swallows_pricing_exception(
        self, writer, mock_pricing, mock_db
    ):
        """Pricing-service DB flake (not a clean miss) → warn + None."""
        mock_pricing.compute_cost_usd.side_effect = RuntimeError("pricing db timeout")

        with capture_logs() as captured:
            result = await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                user_id="u",
                workspace_id=uuid4(),
                context_id=uuid4(),
                embedding_tokens=100,
                fail_on_error=False,
            )

        assert result is None
        # The flush never happens because pricing raised first.
        mock_db.flush.assert_not_awaited()
        warn_events = [e for e in captured if e.get("event") == "llm_call_log_write_failed"]
        assert len(warn_events) == 1
        assert warn_events[0]["error_type"] == "RuntimeError"

    @pytest.mark.asyncio
    async def test_fail_on_error_false_does_not_suppress_validation(self, writer):
        """ValueError from validation always raises — it's a caller bug.

        The fail-open contract only catches infrastructure failures
        (pricing DB lookups, flush). Hiding an invalid ``caller`` /
        ``call_type`` / identity mismatch behind a warning log would
        let a deploy-time wiring bug rot in production undetected.
        """
        # Missing user_id for caller='recall' (full-identity required).
        with pytest.raises(ValueError, match="missing.*user_id"):
            await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                # no user_id / workspace_id / context_id
                embedding_tokens=100,
                fail_on_error=False,  # still raises
            )

    @pytest.mark.asyncio
    async def test_fail_on_error_false_happy_path_returns_row_no_warning(
        self, writer, mock_pricing, mock_db
    ):
        """Successful write under fail_on_error=False behaves identically.

        No warning, returns the row (not None), pricing/flush still ran.
        """
        mock_pricing.compute_cost_usd.return_value = 0.0001

        with capture_logs() as captured:
            result = await writer.record(
                caller="recall",
                call_type="embedding",
                provider="openai",
                model="text-embedding-3-small",
                user_id="u",
                workspace_id=uuid4(),
                context_id=uuid4(),
                embedding_tokens=512,
                fail_on_error=False,
            )

        assert result is not None
        assert isinstance(result, LLMCallLog)
        assert result.embedding_tokens == 512
        warn_events = [e for e in captured if e.get("event") == "llm_call_log_write_failed"]
        assert warn_events == []
        mock_db.flush.assert_awaited_once()
