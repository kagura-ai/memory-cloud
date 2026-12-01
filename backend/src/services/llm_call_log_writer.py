"""Writer service for the comprehensive LLM call ledger (#474).

Issue #474: Inserts one ``llm_call_log`` row per LLM/embedding/rerank
API call from non-Sleep paths (recall reranking, recall embedding via
#475 PR-3, future ``ask()``, admin actions, the ingest-time supersede judge
#2019). Sleep Maintenance never
emits here — Sleep cost stays in ``sleep_reports`` + ``sleep_report_llm_usage``
(canonical pattern, memory ``9db43e36`` / 2026-05-14 gate1 decision).

Design contract (mirrors ``services/sleep/reporter.py:SleepReporter``):

- ``__init__(db: AsyncSession)`` — caller injects the session, writer
  uses it directly. No internal session acquisition / commit / rollback.
- ``record()`` performs ``self.db.add(row)`` + ``await self.db.flush()``
  so the caller can read back ``row.id`` immediately. ``commit()`` is
  the orchestrator's responsibility.
- Errors propagate to the caller by default. Read-path call sites pass
  ``fail_on_error=False`` to opt into fail-open semantics: pricing /
  flush failures are caught, a structured ``llm_call_log_write_failed``
  warning is emitted, and ``record()`` returns ``None`` instead of
  raising. Validation errors (invalid caller / call_type / identity
  matrix) still raise unconditionally — those signal a caller-side
  programming bug and must surface, not be swallowed (#475 PR-3
  operator-pinned decision, 2026-05-14).

Cost computation is **write-time snapshot**: for each non-None positive
usage column, ``LLMPricingService.compute_cost_usd`` is called with
``occurred_at`` as the ``started_at`` and the result is summed into
``cost_usd``. A lookup miss on any axis stores ``cost_usd = 0`` and
sets ``call_metadata.pricing_miss = true`` so the row stays queryable
and the dashboard surfaces the gap. Lazy/read-time computation was
rejected at gate1 yellow #1 — it ties historical reports to the
current ``llm_pricing`` state and breaks reproducibility across price
changes.

The ``caller`` value ``'sleep'`` is permitted by the table CHECK
(forward-compat) but the writer refuses it — emitting Sleep cost twice
would force a reconciliation contract this PR explicitly avoids.

The nullability matrix per ``caller`` is asserted Python-side as
defense-in-depth on top of the schema. See ``models/llm_call_log.py``
module docstring for the canonical table.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.llm_call_log import (
    LLM_CALL_LOG_CALL_TYPES,
    LLM_CALL_LOG_CALLERS,
    LLM_CALL_LOG_PAID_BY_VALUES,
    LLMCallLog,
)
from services.llm_pricing_service import LLMPricingService
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)


# Caller values the writer refuses to emit. Sleep is included for the
# canonical-store reason; future "forbidden" callers can be added here
# without touching the CHECK constraint (the CHECK is a superset).
_FORBIDDEN_CALLERS: frozenset[str] = frozenset({"sleep"})

# Callers that require full (user_id, workspace_id, context_id) identity.
# ``admin`` is intentionally excluded — backfill / recalibration jobs
# may run without a user binding. The table CHECK is permissive (all
# three columns nullable); this Python-side assert enforces the
# operational contract.
_FULL_IDENTITY_CALLERS: frozenset[str] = frozenset(
    {"recall", "rerank", "ask", "supersede_verify", "user_fact_mark"}
)

# Callers whose cost snapshot skips ``pricing_model='subscription'`` rows
# (#2019) — the rule the cost aggregation's Sleep LLM leg applies, so a judge
# completion and a Sleep completion on the same model price the same way (a
# subscription row reads as a pricing miss, "cost unknown"). Recall's
# embedding and rerank rows are left out deliberately: they (and the embedding
# spend cap sharing the lookup) keep the pricing they always had. Recall's
# completion rows (the #2144 LLM selector) are a completion on the Sleep judge
# lane and follow the judge's rule (#2154), see :func:`_excludes_subscription`.
# The user-fact mark (#3068) is a completion on the Sleep judge model too.
_SUBSCRIPTION_EXCLUDED_CALLERS: frozenset[str] = frozenset({"supersede_verify", "user_fact_mark"})


def _excludes_subscription(caller: str, call_type: str) -> bool:
    """Whether a row's cost snapshot skips ``pricing_model='subscription'`` rows.

    The callers in :data:`_SUBSCRIPTION_EXCLUDED_CALLERS`, and recall's
    completion calls (the LLM selector stage, #2154), so that every completion
    the cost dashboards show is priced by one rule.
    """
    return caller in _SUBSCRIPTION_EXCLUDED_CALLERS or (
        caller == "recall" and call_type == "completion"
    )


# Column-name → llm_pricing.unit_type axis. ``cached_input_tokens`` maps
# to the ``cache_read_tokens`` pricing axis — naming differs because
# providers (Anthropic) return ``cached_input_tokens`` in their usage
# payload but pricing tables consistently use ``cache_read_tokens`` for
# the dimension. Same convention as ``sleep_report_llm_usage``.
_USAGE_TO_UNIT_TYPE: dict[str, str] = {
    "input_tokens": "input_tokens",
    "output_tokens": "output_tokens",
    "cached_input_tokens": "cache_read_tokens",
    "cache_write_tokens": "cache_write_tokens",
    "embedding_tokens": "embedding_tokens",
    "rerank_tokens": "rerank_tokens",
    "rerank_search_units": "rerank_search_units",
}

# Per ``call_type``, which usage axes are semantically allowed. The
# model docstring (``models/llm_call_log.py:187-194``) declares this
# contract — the writer enforces it here so a caller cannot mix
# axes across call_types (e.g., completion + embedding_tokens) and
# silently produce an under-counted row with ``cost_usd=0`` and no
# ``pricing_miss`` signal. Empty / all-zero rows are still allowed
# (a degenerate call that returned no usage is a valid audit row).
_CALL_TYPE_ALLOWED_USAGE: dict[str, frozenset[str]] = {
    "completion": frozenset(
        {"input_tokens", "output_tokens", "cached_input_tokens", "cache_write_tokens"}
    ),
    "embedding": frozenset({"embedding_tokens"}),
    "rerank": frozenset({"rerank_tokens", "rerank_search_units"}),
}

# Import-time guard: if anyone renames a usage column on ``LLMCallLog``
# (e.g., ``cached_input_tokens`` → ``cache_read_input_tokens`` to match
# the pricing axis), this assertion turns the silent miss into a hard
# AssertionError at module load — the writer would otherwise drop the
# axis silently because the ``_USAGE_TO_UNIT_TYPE`` key would no longer
# match any column and the loop in ``record()`` iterates the same
# hardcoded keys.
_LLM_CALL_LOG_COLUMN_KEYS: frozenset[str] = frozenset(LLMCallLog.__table__.columns.keys())
assert set(_USAGE_TO_UNIT_TYPE.keys()) <= _LLM_CALL_LOG_COLUMN_KEYS, (
    "_USAGE_TO_UNIT_TYPE keys must all be columns on LLMCallLog; "
    f"missing: {set(_USAGE_TO_UNIT_TYPE.keys()) - _LLM_CALL_LOG_COLUMN_KEYS}"
)


def _coerce_uuid(value: UUID | str | None) -> UUID | None:
    """Accept either ``UUID`` or ``str`` from callers; return ``UUID | None``.

    Recall/rerank call sites already hold ``UUID`` objects (from auth
    dependencies), but admin / MCP entry points may pass strings. Keep
    the writer's surface loose so callers don't have to coerce.
    """
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    return UUID(value)


class LLMCallLogWriter:
    """Inserts one ``llm_call_log`` row per provider call.

    Stateless from the caller's perspective; the only mutable state is
    the injected ``AsyncSession``. Reuse one instance per request /
    operation context — each ``record()`` call performs at most
    (1 + number_of_priced_unit_types) DB round trips: one or more
    ``llm_pricing`` SELECTs followed by a single INSERT via ``flush()``.
    """

    def __init__(self, db: AsyncSession, pricing: LLMPricingService | None = None) -> None:
        """Initialize the writer.

        Args:
            db: Async SQLAlchemy session. Same session pattern as every
                other service in this layer (compare ``SleepReporter``,
                ``LLMPricingService``).
            pricing: Optional pre-built pricing service — useful for
                tests that mock pricing without mocking the DB. When
                omitted, the writer constructs one from ``db``.
        """
        self.db = db
        self.pricing = pricing or LLMPricingService(db)

    async def record(
        self,
        *,
        caller: str,
        call_type: str,
        provider: str,
        model: str,
        occurred_at: datetime | None = None,
        user_id: str | None = None,
        workspace_id: UUID | str | None = None,
        context_id: UUID | str | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        cache_write_tokens: int | None = None,
        embedding_tokens: int | None = None,
        rerank_tokens: int | None = None,
        rerank_search_units: int | None = None,
        paid_by: str = "platform",
        call_metadata: dict[str, Any] | None = None,
        fail_on_error: bool = True,
    ) -> LLMCallLog | None:
        """Insert one llm_call_log row with a write-time cost snapshot.

        Returns the inserted ``LLMCallLog`` (post-flush, so ``id`` is
        populated). The caller is responsible for the surrounding
        transaction lifecycle. When ``fail_on_error=False``, returns
        ``None`` instead of raising if the pricing lookup or DB flush
        fails — used by read-path callers (recall) where cost-tracking
        loss must not break the user-facing request.

        Args:
            fail_on_error: When ``True`` (default), pricing / flush
                exceptions propagate — used by write-path callers
                (Sleep emitters, admin actions) where a missed ledger
                row is itself a failure. When ``False``, those
                exceptions are caught, a structured
                ``llm_call_log_write_failed`` warning is emitted with
                ``caller`` / ``call_type`` / ``provider`` / ``model``
                / ``error_type`` (never ``str(exc)`` — credential leak
                guard), and the method returns ``None``. Validation
                errors (bad enum, missing identity columns for the
                caller) always raise regardless: they signal a
                programming bug in the caller and would mask future
                regressions if swallowed (#475 PR-3, 2026-05-14).

        Raises:
            ValueError: ``caller`` / ``call_type`` / ``paid_by`` is
                outside its allowed set, OR ``caller`` is in
                ``_FORBIDDEN_CALLERS`` (today: 'sleep'), OR the
                nullability matrix is violated for the chosen caller,
                OR a usage axis is populated outside its ``call_type``
                allowlist, OR a usage value is negative. Always raised
                regardless of ``fail_on_error`` — see Args.
        """
        self._validate_inputs(
            caller=caller,
            call_type=call_type,
            paid_by=paid_by,
            user_id=user_id,
            workspace_id=workspace_id,
            context_id=context_id,
        )

        resolved_occurred_at: datetime = occurred_at if occurred_at is not None else utcnow()

        # Per-axis usage list (only positive counts contribute to cost;
        # zeros and Nones are skipped — saves a pricing round trip per
        # unused column). Negative values are an error: silent drop
        # would let bad data into the row with cost_usd=0, which would
        # under-count cost without any signal at the writer boundary.
        # The ``call_type``-allowed-axes contract from
        # ``_CALL_TYPE_ALLOWED_USAGE`` is enforced inside the loop so a
        # caller cannot silently mix axes across call_types.
        allowed_axes = _CALL_TYPE_ALLOWED_USAGE[call_type]
        usage_pairs: list[tuple[str, int]] = []
        rerank_axes_populated: list[str] = []
        for column_name, value in (
            ("input_tokens", input_tokens),
            ("output_tokens", output_tokens),
            ("cached_input_tokens", cached_input_tokens),
            ("cache_write_tokens", cache_write_tokens),
            ("embedding_tokens", embedding_tokens),
            ("rerank_tokens", rerank_tokens),
            ("rerank_search_units", rerank_search_units),
        ):
            if value is None:
                continue
            if value < 0:
                raise ValueError(f"{column_name}={value} must be >= 0")
            # Reject any non-None value on a disallowed axis — including
            # 0. Downstream queries may treat ``IS NOT NULL`` as "this
            # axis was relevant for this call_type"; permitting
            # ``embedding_tokens=0`` on a completion row would write
            # dirty data through that filter (Copilot loop 2 #3).
            if column_name not in allowed_axes:
                raise ValueError(
                    f"call_type={call_type!r} does not allow {column_name}; "
                    f"allowed axes: {sorted(allowed_axes)}"
                )
            # Track rerank axes on **any** non-None value (including 0) —
            # downstream queries treat ``IS NOT NULL`` as "this axis was
            # relevant for the call", so the exclusivity check has to
            # operate on the same signal that the schema produces, not
            # just positive values (Copilot loop 3 #1).
            if call_type == "rerank" and column_name in (
                "rerank_tokens",
                "rerank_search_units",
            ):
                rerank_axes_populated.append(column_name)
            if value > 0:
                usage_pairs.append((column_name, value))

        # Rerank semantics: Voyage uses ``rerank_tokens``, Cohere uses
        # ``rerank_search_units`` — exactly one provider per call, so
        # exactly one axis. The check rejects both-populated AND
        # neither-populated: the caller (``reranker_service``) always
        # has a usage figure from the provider, so a zero-axis rerank
        # row is a caller-side bug rather than a degenerate audit case.
        # An axis with value=0 still counts as "populated" via the
        # non-None tracking above (matches the schema's ``IS NOT NULL``
        # signal). (Copilot loop 5 #1.)
        if call_type == "rerank" and len(rerank_axes_populated) != 1:
            populated_repr = rerank_axes_populated or "neither"
            raise ValueError(
                f"call_type='rerank' must populate exactly one of "
                f"(rerank_tokens, rerank_search_units); got {populated_repr}"
            )

        # Pricing lookup + flush are the only async / IO-touching parts
        # below validation. Read-path callers (recall) pass
        # ``fail_on_error=False`` so a DB flake or ``llm_pricing`` outage
        # never propagates into the user-facing recall response —
        # observability loss is preferable to a recall 500. Validation
        # above always raises; ``CancelledError`` is a ``BaseException``
        # subclass so ``except Exception`` deliberately lets it through.
        try:
            cost_usd, pricing_miss = await self._compute_cost_usd(
                provider=provider,
                model=model,
                occurred_at=resolved_occurred_at,
                usage_pairs=usage_pairs,
                exclude_subscription=_excludes_subscription(caller, call_type),
            )

            final_metadata: dict[str, Any] | None = dict(call_metadata) if call_metadata else None
            if pricing_miss:
                final_metadata = final_metadata or {}
                final_metadata["pricing_miss"] = True
                # Pricing misses are expected (newly-deployed model before
                # its seed row lands; exotic provider). The signal is
                # already carried on the row via ``call_metadata.pricing_miss``
                # and surfaced in dashboards; logging at debug matches
                # ``LLMPricingService.lookup()`` (the lower-level "no row"
                # path) and avoids alert fatigue on a recall hot path
                # (Copilot loop 4 #2).
                logger.debug(
                    "llm_call_log_pricing_miss",
                    caller=caller,
                    provider=provider,
                    model=model,
                    call_type=call_type,
                )

            row = LLMCallLog(
                occurred_at=resolved_occurred_at,
                user_id=user_id,
                workspace_id=_coerce_uuid(workspace_id),
                context_id=_coerce_uuid(context_id),
                caller=caller,
                call_type=call_type,
                provider=provider,
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_input_tokens=cached_input_tokens,
                cache_write_tokens=cache_write_tokens,
                embedding_tokens=embedding_tokens,
                rerank_tokens=rerank_tokens,
                rerank_search_units=rerank_search_units,
                cost_usd=cost_usd,
                paid_by=paid_by,
                call_metadata=final_metadata,
            )
            self.db.add(row)
            await self.db.flush()
            return row
        except Exception as exc:
            if fail_on_error:
                raise
            # Structured-only — ``str(exc)`` can echo request bodies /
            # credentials from upstream SDKs and is forbidden in this
            # codebase's logging convention (memory ``d5d09cd9``).
            logger.warning(
                "llm_call_log_write_failed",
                caller=caller,
                call_type=call_type,
                provider=provider,
                model=model,
                error_type=type(exc).__name__,
            )
            return None

    @staticmethod
    def _validate_inputs(
        *,
        caller: str,
        call_type: str,
        paid_by: str,
        user_id: str | None,
        workspace_id: UUID | str | None,
        context_id: UUID | str | None,
    ) -> None:
        """Defense-in-depth enum + nullability checks before the DB sees them.

        Each constraint is mirrored by a CHECK constraint on the table;
        the Python-side validation just turns a future bug into a clear
        ``ValueError`` at the writer boundary instead of an
        ``IntegrityError`` from the COMMIT path.
        """
        if caller not in LLM_CALL_LOG_CALLERS:
            raise ValueError(f"invalid caller {caller!r}; must be one of {LLM_CALL_LOG_CALLERS}")
        if caller in _FORBIDDEN_CALLERS:
            raise ValueError(
                f"caller {caller!r} is not allowed in llm_call_log — "
                "Sleep Maintenance writes to sleep_reports + "
                "sleep_report_llm_usage; #472 UNION ALLs both tables"
            )
        if call_type not in LLM_CALL_LOG_CALL_TYPES:
            raise ValueError(
                f"invalid call_type {call_type!r}; must be one of {LLM_CALL_LOG_CALL_TYPES}"
            )
        if paid_by not in LLM_CALL_LOG_PAID_BY_VALUES:
            raise ValueError(
                f"invalid paid_by {paid_by!r}; must be one of {LLM_CALL_LOG_PAID_BY_VALUES}"
            )
        if caller in _FULL_IDENTITY_CALLERS:
            missing: list[str] = []
            if user_id is None:
                missing.append("user_id")
            if workspace_id is None:
                missing.append("workspace_id")
            if context_id is None:
                missing.append("context_id")
            if missing:
                raise ValueError(
                    f"caller {caller!r} requires all of "
                    f"(user_id, workspace_id, context_id); missing: {missing}"
                )

    async def _compute_cost_usd(
        self,
        *,
        provider: str,
        model: str,
        occurred_at: datetime,
        usage_pairs: list[tuple[str, int]],
        exclude_subscription: bool = False,
    ) -> tuple[Decimal, bool]:
        """Sum cost across all priced unit_types for this call.

        Returns ``(cost_usd, pricing_miss)``. ``pricing_miss`` is True
        iff at least one ``compute_cost_usd`` lookup returned ``None``
        (caller writes ``cost_usd = 0`` and sets the metadata flag).
        An empty ``usage_pairs`` list returns ``(Decimal(0), False)`` —
        a row with no priced units is valid (e.g., a degenerate
        completion with input_tokens=0).
        """
        if not usage_pairs:
            return Decimal("0"), False

        total = Decimal("0")
        for column_name, units in usage_pairs:
            unit_type = _USAGE_TO_UNIT_TYPE[column_name]
            partial = await self.pricing.compute_cost_usd(
                provider=provider,
                model=model,
                unit_type=unit_type,
                started_at=occurred_at,
                units=units,
                exclude_subscription=exclude_subscription,
            )
            if partial is None:
                # First miss collapses the whole cost to 0 — short-circuit
                # remaining lookups to save DB round-trips on the recall
                # hot path. The "new model not yet seeded" case is the
                # common cause and hitting all 4 axes adds no signal:
                # ``call_metadata.pricing_miss=true`` carries the gap to
                # the dashboard (Copilot loop 4 #1).
                return Decimal("0"), True
            # ``compute_cost_usd`` returns float — convert via str to
            # preserve precision the float repr would otherwise mangle
            # (e.g. 0.05 → 0.05000000000000000277...) when crossing the
            # Decimal boundary.
            total += Decimal(str(partial))

        return total, False
