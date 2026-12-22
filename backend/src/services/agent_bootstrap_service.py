"""Agent bootstrap composition service (RFC-0002 P0-3, Issue #1276).

``get_agent_bootstrap`` is the single session-start call that rehydrates an
agent's cognitive state by **composing existing primitives** — it adds no
parallel retrieval path and no second scoring surface (F2 design invariant 1,
``docs/design/agent-bootstrap-contract.md``). Each component delegates to the
exact service chokepoint the standalone primitive uses, so bounds, ordering,
trust filtering, ranking, and IDOR posture are inherited, not re-specified.

Shared by the MCP tool (``mcp_server/tools/agent_bootstrap.py``) and the REST
companion (``POST /api/v1/agents/{agent_id}/bootstrap``).

Total, fail-closed errors (identity/authorization) raise ``BootstrapError``;
component failures are fail-soft — a failing component yields
``{"status": "error", ...}`` for that component only, with top-level
``degraded: true``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from services.capacity_lock import CapacityPolicy
from services.memory_origin import attach_origins
from services.recall_selection import RecallSelectionConfig
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger
from utils.recall_projection import RECALL_CONTENT_KEYS, recall_result_item
from utils.response_budget import (
    DEFAULT_MAX_CHARS,
    BudgetArgumentError,
    fit_lanes,
    json_chars,
    parse_max_chars,
)

logger = get_logger(__name__)

# Component health vocabulary (per-component; distinct from the top-level
# house envelope status which stays "success").
STATUS_OK = "ok"
STATUS_ERROR = "error"
STATUS_SKIPPED = "skipped"

_ALL_COMPONENTS = ("pinned", "recall", "upcoming", "state", "policy")
_QUERY_MAX_LEN = 1024
_SESSION_ID_MAX_LEN = 128

# #1743: bootstrap composes five components into one reply, so it has its own
# pinned default (load_pinned's is 100) and a whole-envelope character budget
# (``max_chars``, the #1685 unit). The state component gets a quarter of it
# as a get_state page; the item lists — pinned, then recall, then upcoming —
# share what is left after the fixed blocks.
BOOTSTRAP_DEFAULT_PINNED_CAP = 20
_STATE_SHARE = 4
# The component item lists fitted to the envelope budget, in priority order.
_BUDGETED_LISTS = (("pinned", "memories"), ("recall", "results"), ("upcoming", "results"))
# #2013: the recall component's rows are recall's verbosity="full" items.
BOOTSTRAP_RECALL_VERBOSITY = "full"


class BootstrapError(Exception):
    """A total, fail-closed bootstrap failure (identity/authorization/args).

    ``code`` is the snake_case ``_error_response`` code the surfaces render;
    ``message`` is the generic caller-facing string (never leaks existence).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class BootstrapParams:
    """Validated request parameters (surface-agnostic)."""

    agent_id: UUID
    context_id: UUID | None = None
    session_id: str | None = None
    query: str | None = None
    recall_k: int | None = None
    pinned_cap: int | None = None
    upcoming_until: str | None = None
    include: tuple[str, ...] = _ALL_COMPONENTS
    # #1306: absent for every normal client.  When present, MemoryService still
    # owns retrieval/ranking; bootstrap only requests reproducible selection
    # evidence from the authorized trusted candidate pool.
    recall_evaluation: RecallSelectionConfig | None = None
    # #1743: whole-envelope budget in characters of compact JSON.
    max_chars: int = DEFAULT_MAX_CHARS


@dataclass
class BootstrapPrincipal:
    """Who is bootstrapping — an agent-bound key, or an owner/admin operator."""

    user_id: str
    workspace_id: UUID
    principal_type: str  # "agent" | "owner" | "admin"
    on_behalf_of: str | None = None  # set for non-agent (operator) bootstraps
    # The pure API-key workspace scope (#963), forwarded to the resolver.
    key_workspace_id: UUID | None = None
    metadata: dict[str, Any] = field(default_factory=dict)


def parse_include(raw: Any) -> tuple[str, ...]:
    """Validate the optional ``include`` selector; default = all components."""
    if raw is None:
        return _ALL_COMPONENTS
    if not isinstance(raw, list) or not all(isinstance(v, str) for v in raw):
        raise BootstrapError("invalid_arguments", "'include' must be a list of strings.")
    unknown = sorted(set(raw) - set(_ALL_COMPONENTS))
    if unknown:
        raise BootstrapError(
            "invalid_arguments",
            f"'include' has unknown components {unknown} (valid: {list(_ALL_COMPONENTS)}).",
        )
    # Preserve declared order, dedup.
    return tuple(c for c in _ALL_COMPONENTS if c in raw)


def parse_bootstrap_max_chars(raw: Any) -> int:
    """Validate the optional ``max_chars`` budget (#1743); default 20,000."""
    try:
        return parse_max_chars(raw)
    except BudgetArgumentError as e:
        raise BootstrapError("invalid_arguments", e.message) from e


def validate_session_id(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > _SESSION_ID_MAX_LEN:
        raise BootstrapError(
            "invalid_arguments",
            f"'session_id' must be a string of at most {_SESSION_ID_MAX_LEN} chars.",
        )
    if raw and not all(c.isalnum() or c in "._-" for c in raw):
        raise BootstrapError("invalid_arguments", "'session_id' allows only [A-Za-z0-9._-].")
    return raw or None


def validate_query(raw: Any) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str) or len(raw) > _QUERY_MAX_LEN:
        raise BootstrapError(
            "invalid_arguments",
            f"'query' must be a string of at most {_QUERY_MAX_LEN} chars.",
        )
    return raw or None


def parse_recall_evaluation(raw: Any) -> RecallSelectionConfig | None:
    """Parse the additive #1306 eval policy identically on REST and MCP."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise BootstrapError("invalid_arguments", "'recall_evaluation' must be an object.")
    expected = {"seed", "exploration_floor", "candidate_pool_k"}
    if set(raw) != expected:
        raise BootstrapError(
            "invalid_arguments",
            "'recall_evaluation' requires exactly seed, exploration_floor, and candidate_pool_k.",
        )
    seed = raw["seed"]
    floor = raw["exploration_floor"]
    pool_k = raw["candidate_pool_k"]
    if isinstance(seed, bool) or not isinstance(seed, int) or not -(2**63) <= seed < 2**63:
        raise BootstrapError(
            "invalid_arguments", "'recall_evaluation.seed' must be a signed 64-bit integer."
        )
    if isinstance(floor, bool) or not isinstance(floor, (int, float)):
        raise BootstrapError(
            "invalid_arguments", "'recall_evaluation.exploration_floor' must be a number."
        )
    floor = float(floor)
    if not math.isfinite(floor) or not 0.0 <= floor <= 1.0:
        raise BootstrapError(
            "invalid_arguments",
            "'recall_evaluation.exploration_floor' must be finite and in [0, 1].",
        )
    if isinstance(pool_k, bool) or not isinstance(pool_k, int) or not 1 <= pool_k <= 100:
        raise BootstrapError(
            "invalid_arguments", "'recall_evaluation.candidate_pool_k' must be in [1, 100]."
        )
    return RecallSelectionConfig(seed=seed, exploration_floor=floor, candidate_pool_k=pool_k)


def validate_recall_evaluation_usage(params: BootstrapParams) -> None:
    """Fail closed when an eval policy cannot produce recall evidence."""
    if params.recall_evaluation is None:
        return
    if params.query is None or "recall" not in params.include:
        raise BootstrapError(
            "invalid_arguments",
            "'recall_evaluation' requires a query and the recall component.",
        )
    effective_k = params.recall_k if params.recall_k is not None else 5
    if effective_k < 1 or effective_k > params.recall_evaluation.candidate_pool_k:
        raise BootstrapError(
            "invalid_arguments",
            "'recall_evaluation.candidate_pool_k' must be at least recall_k.",
        )


async def context_and_instructions(db: AsyncSession, context: Any) -> tuple[dict[str, Any], str]:
    """The context block (byte-compatible with ``get_context_info``) and the
    static instructions string. Shared by the agent bootstrap and the session
    ``bootstrap`` tool (#1851) so the block cannot drift between them."""
    from sqlalchemy import select

    from config.settings import get_settings
    from mcp_server.tools._constants import KAGURA_MEMORY_INSTRUCTIONS
    from models.config import ContextSearchConfig

    settings = get_settings()
    config = (
        await db.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == context.id)
        )
    ).scalar_one_or_none()

    usage_guide = context.usage_guide or (
        "No usage guide provided. Please add usage guidelines in the context settings."
    )
    context_block = {
        "id": str(context.id),
        "name": context.name,
        "display_name": context.display_name,
        "summary": context.summary
        or "No summary provided. Please add a summary in the context settings.",
        "usage_guide": usage_guide,
        "is_private": context.is_private,
        "is_locked": context.is_locked,
        "embedding_model": config.embedding_model if config else settings.embedding_model,
        "embedding_dimensions": config.embedding_dimensions
        if config
        else settings.embedding_dimensions,
    }
    # #3091: the stored-turn block, only while the context's setting is on
    # (a missing key means "do not send"). Read here, before any lane can
    # roll the session back.
    from services.turn_store import store_turns_block

    block = await store_turns_block(db, context)
    if block is not None:
        context_block["store_turns"] = block
    # #1682: ``instructions`` is the static quick reference only — the same
    # string get_context_info returns. The owner-written usage_guide is data
    # and stays in context_block["usage_guide"]; it used to be prefixed here,
    # which put stored text inside the ``instructions`` field.
    return context_block, KAGURA_MEMORY_INSTRUCTIONS


def pinned_item(m: Any) -> dict[str, Any]:
    """One ``load_pinned`` memory as the bootstrap envelopes render it."""
    return {
        "memory_id": str(m.memory_id),
        "summary": m.summary,
        "context_summary": m.context_summary,
        "type": m.type,
        "importance": m.importance,
        "delivery_mode": m.delivery_mode,
    }


async def fail_soft_component(
    db: AsyncSession, name: str, fn: Any, *, error_code: str
) -> dict[str, Any]:
    """Run one component whose service may own the transaction, fail-soft.

    ``{status: ok, ...}`` on success. On any exception a guarded full rollback
    clears the failed transaction so the components after this one still run
    (``MemoryService.recall`` and ``load_pinned`` commit their own writes, so a
    SAVEPOINT is not safe here); the component becomes ``{status: error,
    error: <error_code>}``. The rollback itself can raise (a dead connection),
    so it is guarded too — this boundary always returns.
    """
    try:
        body = await fn()
        return {"status": STATUS_OK, **body}
    except Exception as exc:
        try:
            await db.rollback()
        except Exception as rollback_exc:  # noqa: BLE001 — fail-soft boundary
            logger.error(
                f"bootstrap_component_rollback_failed: {name}: {rollback_exc}",
                exc_info=True,
            )
        logger.error(f"bootstrap_component_failed: {name}: {exc}", exc_info=True)
        return {"status": STATUS_ERROR, "error": error_code}


class AgentBootstrapService:
    """Compose the agent bootstrap envelope from existing primitives."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def resolve_principal_and_agent(
        self,
        *,
        requested_agent_id: UUID,
        user: dict,
        agent_scope: Any,
    ) -> tuple[BootstrapPrincipal, Any]:
        """Apply the F2 identity rule and resolve the agent (fail-closed).

        ``agent_scope`` is the per-request AgentScope (or None). Raises
        ``BootstrapError('agent_not_found')`` uniformly for both "no such
        agent" and "not yours" (no existence oracle).
        """
        from services.agent_registry_service import AgentRegistryService

        user_id = user.get("user_id")
        if not user_id:
            raise BootstrapError("agent_not_found", "Agent not found.")

        if agent_scope is not None:
            # Agent-bound key: the requested agent MUST equal the key's agent.
            if requested_agent_id != agent_scope.agent_id:
                raise BootstrapError("agent_not_found", "Agent not found.")
            workspace_id = _coerce_uuid(user.get("current_workspace_id"))
            key_workspace_id = _coerce_uuid(user.get("api_key_workspace_id"))
            if workspace_id is None:
                raise BootstrapError("agent_not_found", "Agent not found.")
            agent = await AgentRegistryService(self.db).get_agent(workspace_id, requested_agent_id)
            if agent is None:
                raise BootstrapError("agent_not_found", "Agent not found.")
            return (
                BootstrapPrincipal(
                    user_id=user_id,
                    workspace_id=workspace_id,
                    principal_type="agent",
                    key_workspace_id=key_workspace_id,
                    metadata={"principal_type": "agent"},
                ),
                agent,
            )

        # Non-agent credential: only a workspace owner/admin may bootstrap an
        # agent of their workspace (e.g. for testing), recorded as on_behalf_of.
        workspace_id = _coerce_uuid(user.get("current_workspace_id"))
        if workspace_id is None:
            raise BootstrapError("agent_not_found", "Agent not found.")
        agent = await AgentRegistryService(self.db).get_agent(workspace_id, requested_agent_id)
        if agent is None:
            raise BootstrapError("agent_not_found", "Agent not found.")

        from services.permission_service import PermissionService
        from utils.exceptions import AuthorizationError

        try:
            member = await PermissionService(self.db).check_workspace_admin(user_id, workspace_id)
        except AuthorizationError as exc:
            # Not owner/admin — uniform agent_not_found (no existence oracle).
            raise BootstrapError("agent_not_found", "Agent not found.") from exc

        role = getattr(member, "role", "admin")
        principal_type = "owner" if str(role) in ("owner", "WorkspaceRole.OWNER") else "admin"
        return (
            BootstrapPrincipal(
                user_id=user_id,
                workspace_id=workspace_id,
                principal_type=principal_type,
                on_behalf_of=user_id,
                key_workspace_id=_coerce_uuid(user.get("api_key_workspace_id")),
                metadata={"principal_type": principal_type, "on_behalf_of": user_id},
            ),
            agent,
        )

    async def resolve_context(
        self, *, agent: Any, params: BootstrapParams, principal: BootstrapPrincipal
    ) -> tuple[Any, dict[str, Any]]:
        """Resolve the bootstrap context + its binding descriptor (fail-closed).

        Returns ``(context, binding_info)`` where binding_info is
        ``{context_id, is_default}``. Raises ``BootstrapError`` with
        ``context_id_required`` / ``context_not_found`` per F2, and
        ``CapacityLockedError`` (#1954) once the caller is authorized for a
        context whose workspace is over its Free capacity.
        """
        from services.agent_binding_service import AgentBindingService
        from services.permission_service import PermissionService
        from utils.exceptions import NotFoundException

        binding_service = AgentBindingService(self.db)
        context_id = params.context_id
        is_default = False

        if context_id is None:
            binding, outcome = await binding_service.resolve_default_binding(agent.id)
            if binding is None:
                # none / ambiguous — do NOT enumerate bindings (no oracle).
                raise BootstrapError(
                    "context_id_required",
                    "context_id is required — the agent has no default binding.",
                )
            context_id = binding.context_id
            is_default = binding.is_default
        else:
            existing = await binding_service.get_binding_for_context(agent.id, context_id)
            is_default = bool(existing and existing.is_default)

        # Authorization is additive on the existing chain: uniform-404 resolver
        # first (with #963 key-workspace forwarding + allowed_context_ids), and
        # the AgentContextBinding intersection is applied inside it because the
        # per-request agent scope is set — it MAY narrow, MUST NOT widen.
        decision_holder: list[str] = []
        try:
            context = await PermissionService(self.db).resolve_context_for_workspace_read(
                user_id=principal.user_id,
                context_id=context_id,
                key_workspace_id=principal.key_workspace_id,
                # #1954: a bootstrap rehydrates memory content (pinned,
                # recall, state), and both callers — the REST route and MCP
                # get_agent_bootstrap — are BLOCKED surfaces: the lock is
                # checked here, after authorization, for both.
                capacity=CapacityPolicy.BLOCKED,
                # #1402: thread the MAE operation so an enforce-mode agent-binding
                # deny at this pre-gate persists a binding_denied row (in shadow
                # mode, a would_deny row). Without it bootstrap — the surface that
                # rehydrates an agent's whole cognitive state — was the one audited
                # operation whose binding denials were silent.
                operation="bootstrap",
                # #1402: capture the evaluated decision so the success audit row
                # reflects the REAL decision (allowed vs shadow would_deny), not a
                # flat "allowed" that would contradict the paired would_deny row
                # emitted inside evaluate_context_access on the shadow ramp.
                binding_decision_out=decision_holder,
            )
        except NotFoundException as exc:
            raise BootstrapError("context_not_found", "Context not found.") from exc

        # #1402: stamp the evaluated binding decision on the (later) bootstrap
        # success audit row (written in mcp_server/tools/agent_bootstrap.py from
        # principal.metadata["policy_decision"]). A hard binding_denied raised
        # above; on the allow / shadow-would-deny path evaluate_context_access
        # emits no success row itself, so the success row must carry the decision.
        # decision_holder is populated only for agent-bound requests — non-agent
        # principals leave policy_decision NULL (binding evaluation not applicable).
        if decision_holder:
            principal.metadata["policy_decision"] = decision_holder[0]

        return context, {"context_id": str(context_id), "is_default": is_default}

    async def build_envelope(
        self,
        *,
        agent: Any,
        context: Any,
        binding_info: dict[str, Any],
        params: BootstrapParams,
        principal: BootstrapPrincipal,
        recall_metered: bool,
    ) -> dict[str, Any]:
        """Compose the response envelope with per-component fail-soft.

        ``recall_metered`` is True when the recall component (query present)
        exceeded the caller's rate budget — the component degrades to
        ``rate_limited`` while the cheap components still return.
        """
        components: dict[str, Any] = {}
        degraded = False

        # context block + instructions (byte-compatible with get_context_info).
        context_block, instructions = await self._context_and_instructions(context)

        include = set(params.include)

        if "pinned" in include:
            components["pinned"] = await self._component(
                "pinned", lambda: self._pinned(context, principal, params.pinned_cap)
            )
        if "recall" in include:
            components["recall"] = await self._recall_component(
                context, params, principal, recall_metered
            )
        if "upcoming" in include:
            components["upcoming"] = await self._component(
                "upcoming", lambda: self._upcoming(context, params)
            )
        if "state" in include:
            components["state"] = await self._transaction_owning_component(
                "state", lambda: self._state(context, params.max_chars // _STATE_SHARE)
            )
        if "policy" in include:
            components["policy"] = {"status": STATUS_SKIPPED, "reason": "no_policy_bundle"}

        # #1515: a component can be OK-but-impaired, not just error. The recall
        # component sets ``degraded`` when it was served without the semantic
        # arm; that must reach the top-level flag, because BOTH transports
        # derive their audit outcome from it ("partial" vs "success") and would
        # otherwise record an impaired bootstrap as a clean one.
        degraded = any(
            c.get("status") == STATUS_ERROR or c.get("degraded") is True
            for c in components.values()
        )

        return _fit_envelope(
            {
                "status": "success",
                "degraded": degraded,
                "agent": {
                    "agent_id": str(agent.id),
                    "name": agent.name,
                    "binding": binding_info,
                },
                "context": context_block,
                "instructions": instructions,
                "components": components,
                "correlation": self._correlation_block(agent, params),
                "generated_at": to_utc_iso(utcnow()),
            },
            params.max_chars,
        )

    # ------------------------------------------------------------------
    # Components
    # ------------------------------------------------------------------

    async def _component(self, name: str, fn: Any) -> dict[str, Any]:
        """Run one component fail-soft: {status: ok, ...} or {status: error}.

        Each component runs inside a SAVEPOINT (``begin_nested``): a genuine
        Postgres-level error in one component (lock timeout, transient blip)
        rolls back ONLY that component's partial work and leaves the shared
        session usable, so the remaining components — and the final commit —
        do not hit ``PendingRollbackError``. Without the savepoint, a single
        component's DB error would poison the transaction and deny the agent
        everything, defeating the fail-soft design (the ``get_db()``
        auto-commit trap; inner code review). The #1255 per-event SAVEPOINT
        pattern.
        """
        try:
            async with self.db.begin_nested():
                body = await fn()
            return {"status": STATUS_OK, **body}
        except Exception as exc:  # fail-soft per component; savepoint rolled back
            logger.error(f"bootstrap_component_failed: {name}: {exc}", exc_info=True)
            return {"status": STATUS_ERROR, "error": "component_error"}

    async def _transaction_owning_component(self, name: str, fn: Any) -> dict[str, Any]:
        """Run a component whose service owns the session transaction.

        ``MemoryService.recall`` commits its access/adoption updates, and
        ``AgentStateService.list_state`` commits its opportunistic TTL reap.
        Wrapping either in ``begin_nested`` makes that successful commit close
        the savepoint context, so ``__aexit__`` turns a valid read into
        ``component_error``. On failure, a full rollback is the safe boundary:
        earlier bootstrap components are reads, while later audit writes have
        not been staged yet. The boundary itself is ``fail_soft_component``,
        shared with the session ``bootstrap`` tool.
        """
        return await fail_soft_component(self.db, name, fn, error_code="component_error")

    def _correlation_block(self, agent: Any, params: BootstrapParams) -> dict[str, Any]:
        """Build the correlation block, populating trace/span from the P0-4
        (#1277) per-request correlation context when present.

        ``session_id`` prefers the explicit bootstrap arg (functional input),
        falling back to the baggage-derived session id.
        """
        from api.correlation import get_correlation

        corr = get_correlation()
        return {
            "agent_id": str(agent.id),
            "session_id": params.session_id or (corr.session_id if corr else None),
            "run_id": corr.run_id if corr else None,
            "trace_id": corr.trace_id if corr else None,
            "span_id": corr.span_id if corr else None,
        }

    async def audit_on_behalf_of(
        self, *, agent: Any, principal: BootstrapPrincipal, session_id: str | None
    ) -> None:
        """Write the on-behalf-of audit row for an operator bootstrap (#1276).

        F2 normative: a non-agent (owner/admin) credential bootstrapping an
        agent MUST record ``on_behalf_of`` + ``principal_type`` so operator
        activity is distinguishable from the agent's own and cannot masquerade
        as it. No-op for agent-bound calls (``on_behalf_of`` is None — the
        activity IS the agent's, covered by usage + correlation). Added to the
        session but NOT committed — the caller commits atomically.
        """
        if not principal.on_behalf_of:
            return
        from services.agent_registry_service import (
            AUDIT_AGENT_BOOTSTRAP_ON_BEHALF,
            add_agent_audit_row,
        )

        add_agent_audit_row(
            self.db,
            actor_user_id=principal.user_id,
            actor_email=None,
            action=AUDIT_AGENT_BOOTSTRAP_ON_BEHALF,
            agent_id=agent.id,
            workspace_id=principal.workspace_id,
            metadata={
                "principal_type": principal.principal_type,
                "on_behalf_of": principal.on_behalf_of,
                "session_id": session_id,
            },
        )

    async def _context_and_instructions(self, context: Any) -> tuple[dict[str, Any], str]:
        return await context_and_instructions(self.db, context)

    async def _pinned(
        self, context: Any, principal: BootstrapPrincipal, pinned_cap: int | None = None
    ) -> dict[str, Any]:
        from services.memory_service import MemoryService

        result = await MemoryService(self.db).load_pinned(
            user_id=principal.user_id,
            current_context_id=context.id,
            current_workspace_id=principal.workspace_id,
            # #1281 item 6: honor the caller's pinned_cap override (was a silent
            # no-op); a set value is clamped to [1, _PINNED_LOAD_CAP_MAX] by
            # _clamp_pinned_cap. #1743: None → the bootstrap default (20), not
            # load_pinned's 100 — this lane shares one reply with four others.
            cap=pinned_cap if pinned_cap is not None else BOOTSTRAP_DEFAULT_PINNED_CAP,
            # #1293: pinned is behaviour-establishing — trusted-tier only, parity
            # with the recall lane's filters={"trust_tier": "trusted"}.
            trusted_only=True,
        )
        return {
            "memories": [pinned_item(m) for m in result.memories],
            "total_available": result.total_available,
            "truncated": result.truncated,
            "cap": result.cap,
        }

    async def _recall_component(
        self,
        context: Any,
        params: BootstrapParams,
        principal: BootstrapPrincipal,
        recall_metered: bool,
    ) -> dict[str, Any]:
        # Server never fabricates a query — absent query = skipped, even when
        # include explicitly names recall (F2 normative).
        if params.query is None:
            return {"status": STATUS_SKIPPED, "reason": "no_query"}
        if recall_metered:
            return {"status": STATUS_ERROR, "error": "rate_limited"}
        return await self._transaction_owning_component(
            "recall", lambda: self._recall(context, params, principal)
        )

    async def _recall(
        self, context: Any, params: BootstrapParams, principal: BootstrapPrincipal
    ) -> dict[str, Any]:
        from config.settings import get_settings
        from models.schemas import RecallRequest
        from services.memory_service import MemoryService
        from utils.hashing import hmac_sha256_hex

        # Trusted-tier-only recall — bootstrap output is behaviour-establishing
        # (OWASP LLM01/LLM03); not configurable in v1 (F2 invariant 3).
        request = RecallRequest(
            query=params.query,
            k=params.recall_k if params.recall_k is not None else 5,
            filters={"trust_tier": "trusted"},
            # #2124: summaries only — recall's content on the top results is a
            # recall-tool feature; this lane carries no Layer-3 text.
            full=0,
        )
        result = await MemoryService(self.db).recall(
            request,
            user_id=principal.user_id,
            current_context_id=context.id,
            current_workspace_id=principal.workspace_id,
            context_workspace_id=context.workspace_id,
            selection_config=params.recall_evaluation,
            # #2013: these rows leave supersede_candidate out, so its
            # acceptance (#2508) is not evaluated.
            supersede_acceptance=False,
        )
        # #2013: the recall tool's own projection, so a memory has one shape on
        # both paths — an empty annotation is absent, never null / []. Always
        # "full": these rows are behaviour-establishing and read once at session
        # start, with no follow-up reference() per hit; max_chars already
        # drops context_summary, then rows, when the envelope runs over.
        # #3288: a row someone or something else wrote says so.
        await attach_origins(self.db, result.results, user_id=principal.user_id)
        results_data = [_bootstrap_recall_row(r) for r in result.results]
        # query_hash never leaks the raw query — correlation only. Keyed by
        # AUDIT_HMAC_KEY like memory_access_events.query_hash, so a rotation of
        # API_KEY_SECRET (#2394) leaves it unchanged.
        query_hash = hmac_sha256_hex(params.query or "", get_settings().audit_hmac_key)
        body = {
            "query_hash": query_hash,
            "results": results_data,
            "k": request.k,
            "trust_filter": "trusted",
        }
        # #1515: bootstrap output is behaviour-establishing, so an agent must not
        # be handed a keyword-only result set as if the semantic arm had run.
        # This component is not in STATUS_ERROR — the recall succeeded — so the
        # envelope-level `degraded` flag above would not catch it.
        if result.degraded:
            body["degraded"] = True
            body["degraded_reason"] = result.degraded_reason
        evidence = getattr(result, "selection_evidence", None)
        if params.recall_evaluation is not None and isinstance(evidence, dict):
            # Identity-only metadata.  Candidate summaries/content never leave
            # MemoryService for unselected rows.
            probabilities = evidence.get("selection_probabilities")
            policy = evidence.get("selection_policy")
            if isinstance(probabilities, dict) and isinstance(policy, dict):
                body["selection_probabilities"] = probabilities
                body["selection_policy"] = policy
        return body

    async def _upcoming(self, context: Any, params: BootstrapParams) -> dict[str, Any]:
        from services.time_memory import query_upcoming_time_memories
        from utils.time_trigger import parse_query_bound

        q_from = parse_query_bound("now")
        q_until = parse_query_bound(params.upcoming_until) if params.upcoming_until else None
        results = await query_upcoming_time_memories(
            # #1293: the time-memory lane is behaviour-establishing too — apply
            # the same trusted-tier gate as pinned/recall.
            self.db,
            context.id,
            q_from=q_from,
            q_until=q_until,
            k=20,
            trusted_only=True,
        )
        return {"results": results, "from": q_from, "until": q_until}

    async def _state(self, context: Any, budget: int) -> dict[str, Any]:
        """The first get_state list page (#1743), within ``budget`` characters.

        Same shape as a keyless ``get_state``: ``has_more`` / ``next_cursor``
        continue with ``get_state(cursor=...)``.
        """
        from services.agent_state_service import (
            STATE_LIST_DEFAULT_LIMIT,
            AgentStateService,
            bound_state_page,
        )

        rows = await AgentStateService(self.db).list_state_page(
            context.id, after_key=None, limit=STATE_LIST_DEFAULT_LIMIT + 1
        )
        return bound_state_page(rows, limit=STATE_LIST_DEFAULT_LIMIT, budget=budget)


def _bootstrap_recall_row(r: Any) -> dict[str, Any]:
    """One recall result as the bootstrap recall component renders it (#2013).

    Recall's ``verbosity="full"`` item, with two documented exceptions. No
    ``supersede_candidate``: bootstrap is the behaviour-establishing
    session-start lane — an agent does not act on a suggestion there, the
    max_chars fit cannot drop the field, and it would put another memory's
    summary in the trusted lane. ``recall`` keeps it. No ``observed_weekday``
    (#2689) and no ``event_weekday``: REST ``/agents/{id}/bootstrap`` serves
    these rows too, and the REST responses carry the dates only (the scalar
    ``observed_at``, ``event_start`` and ``event_end``), as they did.
    """
    item = recall_result_item(r, BOOTSTRAP_RECALL_VERBOSITY)
    item.pop("supersede_candidate", None)
    # #3217: the rows are read without acceptance, so never marked; dropped
    # here too, like the suggestion it would go with.
    item.pop("also_current", None)
    item.pop("observed_weekday", None)
    item.pop("event_weekday", None)
    # #2124: the request asks for no content (full=0); dropping the keys here
    # too keeps Layer-3 text out of this lane whatever the service returns.
    for key in RECALL_CONTENT_KEYS:
        item.pop(key, None)
    return item


def _fit_envelope(envelope: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """Hold the composed bootstrap envelope to ``max_chars`` characters (#1743).

    Nothing changes when it fits. Otherwise the ok components' item lists —
    pinned memories, recall results, upcoming results, in that priority — are
    fitted into what the rest of the envelope leaves: ``context_summary`` is
    left out of every item first (top-level ``context_summary_omitted``), then
    each list keeps the prefix that fits, and a cut list's component gets
    ``truncated: true`` (pinned keeps its ``total_available``). Never silent.
    """
    if json_chars(envelope) <= max_chars:
        return envelope
    components = envelope["components"]
    present = [
        (name, key)
        for name, key in _BUDGETED_LISTS
        if isinstance(components.get(name), dict)
        and components[name].get("status") == STATUS_OK
        and isinstance(components[name].get(key), list)
    ]
    shell = {
        **envelope,
        "components": {
            **components,
            **{name: {**components[name], key: [], "truncated": True} for name, key in present},
        },
    }
    budget = max_chars - json_chars(shell) - len('"context_summary_omitted":true,')
    bounded, cut, dropped = fit_lanes(
        [components[name][key] for name, key in present], budget, droppable="context_summary"
    )
    new_components = dict(components)
    for (name, key), items, was_cut in zip(present, bounded, cut, strict=True):
        component = {**components[name], key: items}
        if was_cut:
            component["truncated"] = True
        new_components[name] = component
    out = {**envelope, "components": new_components}
    if dropped:
        out["context_summary_omitted"] = True
    return out


def _coerce_uuid(value: Any) -> UUID | None:
    if value is None:
        return None
    if isinstance(value, UUID):
        return value
    try:
        return UUID(str(value))
    except (ValueError, TypeError):
        return None
