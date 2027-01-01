"""Per-context memory-health report (#1211 Phase 1, #1225 Phase 2).

The eval program's most transferable lesson: memory failures manifest as
plausible successes (``sleep_summary.ok=true`` while every judge call failed,
#1177). The system already emits the needed signals — ``llm_call_failures``
(#1183), ``winner_overrides`` (#1198), merge counts and cluster stats, graph
stats, soft-delete rows — but they are fragmented across the Sleep report,
graph stats, memory stats and logs. This service assembles them into
thresholded documents so a silent-judge-death class of failure surfaces as
WARN/FAIL within one sleep cycle instead of via an external eval program.

Scope rules (gate1/COO, #1211; per-context leaf scoping added by #1225):

- **Label-free only**: rates that need gold labels (``stale_only``, P@k)
  belong to the eval harness / #1210 CI gates, not here.
- **No log-derived metrics**: signals that exist only in structlog output
  (e.g. ``reinforce_rerank_applied``) are excluded until they are persisted —
  not rendered as "pending".
- **Conservative thresholds**: FAIL only on deterministic facts (latest run
  failed, invariant violated); WARN on degradation signals. A false FAIL
  erodes dashboard trust (the eval-infra lesson).
- **Self-scoped**: reports cover the caller's own data partition, broken
  down per owned context (#1225) — a context the caller created in a live
  workspace it can still open (#2764). Signals that do not belong to an
  owned, live context — recorded without a ``context_id`` (account-wide
  sleep runs, legacy rows), or under a soft-deleted context, or under a
  shared context created by another member — fold into one explicit
  *unattributed* entry rather than being silently dropped. Dropping them
  would hide Phase-1 WARN/FAILs behind the new grouping — the same
  plausible-success shape this report exists to prevent.
- Workspace-level rollup across members is deliberately Phase 3
  (needs ``PermissionService.check_workspace_access()`` semantics).

Notes are structured ``{code, params}`` records (#1225); the frontend maps
codes to localized strings. Issue references stay in code comments and
``docs/ops/memory-health-report.md`` — never in the payload.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, false, func, literal_column, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import reachable_context_ids
from models.auth import (
    Context,
    ContextReadAttribution,
    UsageStats,
    Workspace,
    WorkspaceMember,
)
from models.config import ContextSearchConfig
from models.memory import DELETED_BY_SLEEP_MERGE, Memory, NeuralMemoryEdge
from models.sleep import SLEEP_REPORT_SOURCES, SleepReport
from repositories.neural_edge import one_row_per_pair
from services.identity_link_service import linked_user_ids
from services.workspace_side import in_scope_clause
from services.workspace_slot_gate import active_workspace_predicate
from utils.datetime import to_utc_iso, utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

STATUS_OK = "ok"
STATUS_WARN = "warn"
STATUS_FAIL = "fail"

_STATUS_RANK = {STATUS_OK: 0, STATUS_WARN: 1, STATUS_FAIL: 2}

# Sleep reports considered "the recent window" for consolidation grading.
_REPORT_WINDOW = 20
# Hard recency bound on the window: reports older than this never grade.
# Keeps the window scan bounded as history grows, and stops ancient failures
# in sparse contexts from resurfacing as eternal WARNs under per-context
# scoping (the Phase-1 account-wide window had already aged them out).
_WINDOW_LOOKBACK_DAYS = 180
# Only Sleep runs grade consolidation health. ``sleep_reports`` also holds the
# ``source='analysis'`` cost rows of Memory Analysis runs (#495), which since
# #2088 include failed / cancelled runs — a provider outage that fails one
# analysis must not flip the context's Sleep health to FAIL.
_SOURCE_SLEEP = "sleep"
assert _SOURCE_SLEEP in SLEEP_REPORT_SOURCES
# Soft-deleted merge losers older than this warn (retention likely wanted).
_BACKLOG_WARN_DAYS = 90
# A graph with this many active memories and zero edges is suspiciously cold.
_COLD_GRAPH_MIN_MEMORIES = 25
# Retrieval activity window.
_USAGE_WINDOW_DAYS = 7
# #1822: only successful calls count when telling a write-only store (WARN)
# from an idle one (OK + note) — a failed read read nothing, a failed write
# wrote nothing.
_READ_TOOLS = frozenset({"recall", "recall_upcoming", "recall_nearby"})
# remember_batch (#1853) logs ONE usage row per call, whatever the item count.
_WRITE_TOOLS = frozenset({"remember", "remember_batch", "update_memory"})
# The usage rows the retrieval section reads: every read and write tool, plus
# explore (counted, but neither a read nor a write for the grading). Derived
# from the tool sets so a tool cannot be classified above yet filtered out in
# SQL (#1874).
_WATCHED_ENDPOINTS = tuple(
    sorted(f"mcp:{tool}" for tool in _READ_TOOLS | _WRITE_TOOLS | {"explore"})
)

_EDGE_WEIGHT_MIN = 0.0
_EDGE_WEIGHT_MAX = 3.0

# Scope key for the unattributed bucket: signals recorded without a
# context_id, plus signals folded in from non-owned scopes (see
# _fold_orphan_scopes). NeuralMemoryEdge rows always carry a context
# (NOT NULL CHECK), but SleepReport, Memory and UsageStats are nullable.
_UNATTRIBUTED: uuid.UUID | None = None

# Fetcher scope sentinel: no per-context WHERE filter (breakdown path).
_ALL: Any = object()

_EMPTY_BACKLOG: dict[str, Any] = {"count": 0, "oldest_days": None}
_EMPTY_POSTURE: dict[str, bool] = {
    "has_config": False,
    "reinforce_enabled": False,
    "use_rerank": False,
}

_SIGNAL_KEYS = ("windows", "backlogs", "graphs", "usage")


def _worst(statuses: list[str]) -> str:
    return max(statuses, key=lambda s: _STATUS_RANK[s]) if statuses else STATUS_OK


def _note(code: str, **params: Any) -> dict[str, Any]:
    """One structured section note. Codes are a stable contract with the
    frontend message catalogs and docs/ops/memory-health-report.md."""
    return {"code": code, "params": params}


@dataclass(frozen=True)
class _CallerScope:
    """What one report needs to know about the caller, resolved once (#1874).

    ``owners`` is the identity-link set (the caller included). The other two
    fields describe which contexts the caller can open as itself (#2764: for
    every caller, not only a linked one): ``open_workspaces`` are the live
    workspaces where its membership admits every context, plus the live
    workspaces it owns without a member row (legacy), ``whitelists`` the
    per-workspace ``allowed_context_ids`` of the others.
    """

    owners: frozenset[str]
    open_workspaces: frozenset[uuid.UUID] = frozenset()
    whitelists: tuple[tuple[uuid.UUID, frozenset[uuid.UUID]], ...] = ()


def _empty_graph_stats() -> dict[str, Any]:
    return {
        "edges_by_origin": {},
        "total_edges": 0,
        "weight_violations": 0,
        "active_memories": 0,
        "edges_per_memory": 0.0,
    }


class MemoryHealthService:
    """Builds per-context memory-health documents for one user partition."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ------------------------------------------------------------- builders

    async def build_breakdown(self, user_id: str) -> dict[str, Any]:
        """One graded entry per owned context, plus an unattributed entry
        when signals exist outside the owned scopes.

        Returns ``{generated_at, overall_status, contexts: [{context_id,
        name, overall_status, sections: {name: status}}]}``. No metric is
        summed across contexts; the page-level overall is the worst entry.
        A user with zero contexts and no unattributed signals gets an ok
        overall with an empty list.
        """
        caller = await self._resolve_caller_scope(user_id)
        contexts = await self._fetch_owned_contexts(user_id, caller)
        owned_ids = {context_id for context_id, _ in contexts}
        signals = self._fold_orphan_scopes(
            await self._fetch_signals(user_id, owned_ids=frozenset(owned_ids), caller=caller),
            owned_ids,
        )

        scopes: list[tuple[uuid.UUID | None, str | None]] = list(contexts)
        if any(_UNATTRIBUTED in signals[key] for key in _SIGNAL_KEYS):
            scopes.append((_UNATTRIBUTED, None))

        entries: list[dict[str, Any]] = []
        for context_id, name in scopes:
            sections = self._grade_scope(signals, context_id)
            entries.append(
                {
                    "context_id": str(context_id) if context_id else None,
                    "name": name,
                    "overall_status": _worst([s["status"] for s in sections.values()]),
                    "sections": {k: v["status"] for k, v in sections.items()},
                }
            )

        return {
            "generated_at": to_utc_iso(utcnow()),
            "overall_status": _worst([e["overall_status"] for e in entries]),
            "contexts": entries,
        }

    async def build_context_report(
        self, user_id: str, context_scope: uuid.UUID | None
    ) -> dict[str, Any] | None:
        """The 3-section detailed document for a single scope.

        ``context_scope=None`` targets the unattributed bucket. A UUID scope
        is validated against the caller's owned, non-deleted contexts;
        returns ``None`` when not owned (the route maps that to a uniform
        404 — no existence disclosure).
        """
        caller = await self._resolve_caller_scope(user_id)
        if context_scope is not None:
            context_name = await self._resolve_owned_context(user_id, context_scope, caller)
            if context_name is None:
                return None
            # Scoped fetch: single-partition WHERE instead of grouping the
            # caller's entire partition to read one key.
            signals = await self._fetch_signals(
                user_id, scope=context_scope, owned_ids=frozenset({context_scope}), caller=caller
            )
        else:
            context_name = None
            owned_ids = {cid for cid, _ in await self._fetch_owned_contexts(user_id, caller)}
            signals = self._fold_orphan_scopes(
                await self._fetch_signals(user_id, owned_ids=frozenset(owned_ids), caller=caller),
                owned_ids,
            )

        sections = self._grade_scope(signals, context_scope)
        return {
            "generated_at": to_utc_iso(utcnow()),
            "context_id": str(context_scope) if context_scope else None,
            "context_name": context_name,
            "overall_status": _worst([s["status"] for s in sections.values()]),
            "sections": sections,
        }

    # -------------------------------------------------------------- scoping

    async def _resolve_caller_scope(self, user_id: str) -> _CallerScope:
        """The link set and the caller's live workspace memberships: one
        lookup each per report (#1874), plus the live workspaces it owns
        (#2764)."""
        owners = await linked_user_ids(self.db, user_id)
        predicate = active_workspace_predicate()
        slot_active = [predicate] if predicate is not None else []
        in_scope = in_scope_clause()  # #3423: the workspaces the request reaches
        rows = await self.db.execute(
            select(
                WorkspaceMember.workspace_id,
                WorkspaceMember.role,
                WorkspaceMember.allowed_context_ids,
            )
            .join(Workspace, Workspace.id == WorkspaceMember.workspace_id)
            .where(
                WorkspaceMember.user_id == user_id,
                Workspace.deleted_at.is_(None),
                # #2918: a slot-suspended workspace shows nothing (nothing is
                # added unless the mode is enforce).
                *slot_active,
                *in_scope,
            )
        )
        open_workspaces: set[uuid.UUID] = set()
        whitelists: list[tuple[uuid.UUID, frozenset[uuid.UUID]]] = []
        for workspace_id, role, allowed in rows.all():
            # The read rule of PermissionService.resolve_context_for_workspace_read
            # (Migration 042): owner/admin ignore the whitelist; a viewer with
            # none reads every context; a member with none is suspended; a
            # whitelist ([] included) admits exactly what it names.
            reachable = reachable_context_ids(role, allowed)
            if reachable is None:
                open_workspaces.add(workspace_id)
            elif reachable:
                whitelists.append((workspace_id, reachable))
        # #2764: a legacy workspace can carry ``owner_user_id`` without a
        # member row for its owner; the owner still opens all of it.
        member_of = {workspace_id for workspace_id, _ in whitelists} | open_workspaces
        owned_rows = await self.db.execute(
            select(Workspace.id).where(
                Workspace.owner_user_id == user_id,
                Workspace.deleted_at.is_(None),
                *slot_active,
                *in_scope,
            )
        )
        for (workspace_id,) in owned_rows.all():
            if workspace_id not in member_of:
                open_workspaces.add(workspace_id)
        return _CallerScope(
            owners=owners,
            open_workspaces=frozenset(open_workspaces),
            whitelists=tuple(whitelists),
        )

    @staticmethod
    def _owned_context_filter(user_id: str, caller: _CallerScope) -> tuple[Any, ...]:
        """The Phase-1 self-scope predicate, defined once. Phase 3 replaces
        this with workspace semantics — every consumer updates together.

        A context counts only where the caller can open it as itself — the
        rule PermissionService applies on the context read path: a live
        workspace the caller is a member of, as owner/admin, as a viewer with
        no whitelist, or with a whitelist naming the context (#1874 for the
        linked branch, #2764 for the caller's own contexts, since the report
        is no longer admin-only). A legacy workspace owner without a member
        row opens its whole workspace. ``caller`` holds materialised sets, so
        the predicate is indexable equalities, not a correlated subquery.
        """
        openable: list[Any] = []
        if caller.open_workspaces:
            openable.append(Context.workspace_id.in_(caller.open_workspaces))
        for workspace_id, context_ids in caller.whitelists:
            openable.append(and_(Context.workspace_id == workspace_id, Context.id.in_(context_ids)))
        if not openable:
            # No workspace the caller can open: no context counts.
            return (false(), Context.deleted_at.is_(None))
        owned: Any = Context.created_by == user_id
        # #1834: the identity-link set owns PRIVATE contexts together, so the
        # report also covers the private contexts a linked account created.
        # Its shared contexts stay out: a link grants ownership, not
        # membership.
        linked = caller.owners - {user_id}
        if linked:
            owned = or_(
                owned,
                and_(Context.created_by.in_(linked), Context.is_private.is_(True)),
            )
        return (owned, or_(*openable), Context.deleted_at.is_(None))

    @staticmethod
    def _rows_of(
        user_col: Any,
        context_col: Any,
        user_id: str,
        owners: frozenset[str] | None,
        owned_ids: frozenset,
    ) -> Any:
        """Rows the report counts: the caller's own anywhere (they may sit in
        a context the caller does not own, or in none — the unattributed
        bucket), plus the rows a LINKED account wrote inside a context the
        report covers (#1834). Other members of the caller's shared contexts
        stay out, as before. The same predicate scopes windows, backlogs,
        graphs and usage, so a covered context is graded on signals that
        belong together."""
        if not owned_ids or not owners or owners <= {user_id}:
            return user_col == user_id
        return or_(
            user_col == user_id,
            and_(context_col.in_(owned_ids), user_col.in_(owners)),
        )

    async def _fetch_signals(
        self,
        user_id: str,
        scope: Any = _ALL,
        owned_ids: frozenset = frozenset(),
        caller: _CallerScope | None = None,
    ) -> dict[str, Any]:
        """All grouped signal maps, one query per signal (no per-context
        fan-out — the gate1 N+1 concern). ``scope`` (a context UUID) narrows
        every query to one partition for the detail path. ``caller`` is the
        scope the report already resolved; omitted, it is resolved here."""
        owners = None
        if owned_ids:
            owners = (caller or await self._resolve_caller_scope(user_id)).owners
        return {
            "windows": await self._fetch_sleep_windows(user_id, scope, owned_ids, owners),
            "backlogs": await self._fetch_merge_backlogs(user_id, scope, owned_ids, owners),
            "graphs": await self._fetch_graph_stats(user_id, scope, owned_ids, owners),
            "usage": await self._fetch_usage_counts(user_id, scope, owned_ids, owners),
            "postures": await self._fetch_config_postures(user_id, scope, owned_ids),
        }

    @staticmethod
    def _fold_orphan_scopes(signals: dict[str, Any], owned_ids: set[uuid.UUID]) -> dict[str, Any]:
        """Re-key signals whose scope is not an owned, live context into the
        unattributed bucket.

        Orphan scopes are real: SleepReport / Memory / UsageStats rows
        survive a context soft-delete, and a user's rows in a shared context
        created by another member group under that context's UUID. Without
        the fold those signals would appear in NO entry (not owned, not
        NULL) — a failed sleep run or an edge-weight violation would vanish
        from the report entirely.
        """

        def bucket(key: uuid.UUID | None) -> uuid.UUID | None:
            return key if key in owned_ids else _UNATTRIBUTED

        windows: dict[uuid.UUID | None, list[dict[str, Any]]] = {}
        for key, window in signals["windows"].items():
            windows.setdefault(bucket(key), []).extend(window)
        if _UNATTRIBUTED in windows:
            windows[_UNATTRIBUTED] = sorted(
                windows[_UNATTRIBUTED], key=lambda r: r["started_at"] or "", reverse=True
            )[:_REPORT_WINDOW]

        backlogs: dict[uuid.UUID | None, dict[str, Any]] = {}
        for key, backlog in signals["backlogs"].items():
            target = backlogs.get(bucket(key))
            if target is None:
                backlogs[bucket(key)] = dict(backlog)
                continue
            target["count"] += backlog["count"]
            ages = [d for d in (target["oldest_days"], backlog["oldest_days"]) if d is not None]
            target["oldest_days"] = max(ages) if ages else None

        graphs: dict[uuid.UUID | None, dict[str, Any]] = {}
        for key, stats in signals["graphs"].items():
            target = graphs.get(bucket(key))
            if target is None:
                graphs[bucket(key)] = {**stats, "edges_by_origin": dict(stats["edges_by_origin"])}
                continue
            for origin, count in stats["edges_by_origin"].items():
                target["edges_by_origin"][origin] = target["edges_by_origin"].get(origin, 0) + count
            target["weight_violations"] += stats["weight_violations"]
            target["active_memories"] += stats["active_memories"]
        for stats in graphs.values():
            total_edges = sum(stats["edges_by_origin"].values())
            active = stats["active_memories"]
            stats["total_edges"] = total_edges
            stats["edges_per_memory"] = round(total_edges / active, 4) if active else 0.0

        usage: dict[uuid.UUID | None, dict[str, int]] = {}
        for key, counts in signals["usage"].items():
            target = usage.setdefault(bucket(key), {})
            for tool, count in counts.items():
                target[tool] = target.get(tool, 0) + count

        # Postures come from a join on owned contexts — no orphans possible.
        return {
            "windows": windows,
            "backlogs": backlogs,
            "graphs": graphs,
            "usage": usage,
            "postures": signals["postures"],
        }

    def _grade_scope(self, signals: dict[str, Any], context_id: uuid.UUID | None) -> dict[str, Any]:
        """Grade the 3 sections from one scope's slice of the signal maps.

        The isolation contract (#1225): only rows recorded under this
        ``context_id`` contribute — a WARN-producing signal in context A
        cannot change context B's grade.
        """
        graph_stats = signals["graphs"].get(context_id) or _empty_graph_stats()
        # The unattributed bucket skips the heuristic checks that assume a
        # real context partition: edges always carry a context (NOT NULL),
        # so folded context-less memories would always look "cold", and the
        # bucket mixes scopes so read/write ratios are noise. False WARNs
        # erode dashboard trust more than a missing heuristic. Deterministic
        # facts (failed runs, weight violations) still grade.
        heuristics = context_id is not None
        return {
            "consolidation": self._grade_consolidation(
                signals["windows"].get(context_id, []),
                signals["backlogs"].get(context_id, _EMPTY_BACKLOG),
            ),
            "graph": self._grade_graph(graph_stats, heuristics=heuristics),
            "retrieval": self._grade_retrieval(
                signals["usage"].get(context_id, {}),
                signals["postures"].get(context_id, _EMPTY_POSTURE),
                active_memories=graph_stats["active_memories"],
                heuristics=heuristics,
            ),
        }

    # ------------------------------------------------------------- fetchers

    async def _fetch_owned_contexts(
        self, user_id: str, caller: _CallerScope | None = None
    ) -> list[tuple[uuid.UUID, str]]:
        """Owned, non-deleted contexts — the Phase-1 self-scope."""
        caller = caller or await self._resolve_caller_scope(user_id)
        rows = await self.db.execute(
            select(Context.id, Context.name, Context.display_name)
            .where(*self._owned_context_filter(user_id, caller))
            .order_by(Context.name)
        )
        return [(cid, display_name or name) for cid, name, display_name in rows.all()]

    async def _resolve_owned_context(
        self, user_id: str, context_id: uuid.UUID, caller: _CallerScope | None = None
    ) -> str | None:
        """Display name of one owned context, or None (single indexed row)."""
        caller = caller or await self._resolve_caller_scope(user_id)
        rows = await self.db.execute(
            select(Context.name, Context.display_name).where(
                Context.id == context_id, *self._owned_context_filter(user_id, caller)
            )
        )
        row = rows.one_or_none()
        return (row.display_name or row.name) if row else None

    async def _fetch_sleep_windows(
        self,
        user_id: str,
        scope: Any = _ALL,
        owned_ids: frozenset = frozenset(),
        owners: frozenset[str] | None = None,
    ) -> dict[uuid.UUID | None, list[dict[str, Any]]]:
        """Most recent sleep reports per context (newest first), flattened.

        One query: row_number() partitioned by context_id caps every scope
        at the same window the Phase-1 report used, bounded to the lookback
        horizon so the scan does not grow with total history.
        """
        rn = (
            func.row_number()
            .over(
                partition_by=SleepReport.context_id,
                order_by=SleepReport.started_at.desc(),
            )
            .label("rn")
        )
        conditions = [
            self._rows_of(SleepReport.user_id, SleepReport.context_id, user_id, owners, owned_ids),
            SleepReport.started_at >= utcnow() - timedelta(days=_WINDOW_LOOKBACK_DAYS),
            SleepReport.source == _SOURCE_SLEEP,
        ]
        if scope is not _ALL:
            conditions.append(SleepReport.context_id == scope)
        subq = (
            select(
                SleepReport.context_id,
                SleepReport.status,
                SleepReport.llm_call_failures,
                SleepReport.memories_merged,
                SleepReport.dedup_result,
                SleepReport.started_at,
                rn,
            )
            .where(*conditions)
            .subquery()
        )
        result = await self.db.execute(
            select(subq)
            .where(subq.c.rn <= _REPORT_WINDOW)
            .order_by(subq.c.context_id, subq.c.started_at.desc())
        )
        windows: dict[uuid.UUID | None, list[dict[str, Any]]] = defaultdict(list)
        for row in result.all():
            dedup = row.dedup_result or {}
            details = dedup.get("details") or {}
            windows[row.context_id].append(
                {
                    "status": row.status,
                    "llm_call_failures": row.llm_call_failures or 0,
                    "memories_merged": row.memories_merged or 0,
                    "winner_overrides": details.get("winner_overrides", 0),
                    "deferred_pairs": details.get("deferred_pairs", 0),
                    "oversize_clusters": details.get("oversize_clusters", 0),
                    "started_at": to_utc_iso(row.started_at) if row.started_at else None,
                }
            )
        return dict(windows)

    async def _fetch_merge_backlogs(
        self,
        user_id: str,
        scope: Any = _ALL,
        owned_ids: frozenset = frozenset(),
        owners: frozenset[str] | None = None,
    ) -> dict[uuid.UUID | None, dict[str, Any]]:
        """Soft-deleted merge losers per context: count + oldest age (days)."""
        conditions = [
            self._rows_of(Memory.user_id, Memory.context_id, user_id, owners, owned_ids),
            Memory.deleted_by == DELETED_BY_SLEEP_MERGE,
            Memory.deleted_at.is_not(None),
        ]
        if scope is not _ALL:
            conditions.append(Memory.context_id == scope)
        rows = await self.db.execute(
            select(
                Memory.context_id,
                func.count(Memory.id),
                func.min(Memory.deleted_at),
            )
            .where(*conditions)
            .group_by(Memory.context_id)
        )
        now = utcnow()
        backlogs: dict[uuid.UUID | None, dict[str, Any]] = {}
        for context_id, count, oldest in rows.all():
            oldest_days = max(0, (now - oldest).days) if oldest is not None else None
            backlogs[context_id] = {"count": int(count or 0), "oldest_days": oldest_days}
        return backlogs

    async def _fetch_graph_stats(
        self,
        user_id: str,
        scope: Any = _ALL,
        owned_ids: frozenset = frozenset(),
        owners: frozenset[str] | None = None,
    ) -> dict[uuid.UUID | None, dict[str, Any]]:
        """Edge composition, weight-invariant violations and density, per
        context. Edges always carry a context; active memories may not.

        #1895: when ``owners`` holds more than one account, each of them may
        own a row for the same (src, dst) inside a covered context. The edge
        counts then stand on pairs, not rows: a pair counts once, under the
        origin of the row a link-set graph read stands for (the strongest,
        then the most recently updated — ``one_row_per_pair``), so the totals
        agree with the graph stats and the edge list. ``weight_violations``
        stays a count of rows: a violation is a fact about a stored row, and
        the weaker row of a pair must not hide behind the stronger one.
        """
        edge_conditions = [
            self._rows_of(
                NeuralMemoryEdge.user_id, NeuralMemoryEdge.context_id, user_id, owners, owned_ids
            )
        ]
        memory_conditions = [
            self._rows_of(Memory.user_id, Memory.context_id, user_id, owners, owned_ids),
            Memory.deleted_at.is_(None),
        ]
        if scope is not _ALL:
            edge_conditions.append(NeuralMemoryEdge.context_id == scope)
            memory_conditions.append(Memory.context_id == scope)

        origin_rows = await self.db.execute(
            select(
                NeuralMemoryEdge.context_id,
                NeuralMemoryEdge.origin,
                func.count(NeuralMemoryEdge.id),
            )
            .where(one_row_per_pair(owners, edge_conditions))
            .group_by(NeuralMemoryEdge.context_id, NeuralMemoryEdge.origin)
        )
        edges_by_scope: dict[uuid.UUID | None, dict[str, int]] = defaultdict(dict)
        for context_id, origin, count in origin_rows.all():
            edges_by_scope[context_id][origin] = int(count)

        violation_rows = await self.db.execute(
            select(NeuralMemoryEdge.context_id, func.count(NeuralMemoryEdge.id))
            .where(
                *edge_conditions,
                (NeuralMemoryEdge.weight < _EDGE_WEIGHT_MIN)
                | (NeuralMemoryEdge.weight > _EDGE_WEIGHT_MAX),
            )
            .group_by(NeuralMemoryEdge.context_id)
        )
        # Same key space as ``edges_by_scope`` / ``memories`` (``None`` = unscoped).
        violations: dict[uuid.UUID | None, int] = {
            cid: int(count or 0) for cid, count in violation_rows.all()
        }

        memory_rows = await self.db.execute(
            select(Memory.context_id, func.count(Memory.id))
            .where(*memory_conditions)
            .group_by(Memory.context_id)
        )
        memories = {cid: int(count or 0) for cid, count in memory_rows.all()}

        stats: dict[uuid.UUID | None, dict[str, Any]] = {}
        for key in set(edges_by_scope) | set(violations) | set(memories):
            edges_by_origin = edges_by_scope.get(key, {})
            total_edges = sum(edges_by_origin.values())
            active = memories.get(key, 0)
            stats[key] = {
                "edges_by_origin": edges_by_origin,
                "total_edges": total_edges,
                "weight_violations": violations.get(key, 0),
                "active_memories": active,
                "edges_per_memory": round(total_edges / active, 4) if active else 0.0,
            }
        return stats

    async def _fetch_usage_counts(
        self,
        user_id: str,
        scope: Any = _ALL,
        owned_ids: frozenset = frozenset(),
        owners: frozenset[str] | None = None,
    ) -> dict[uuid.UUID | None, dict[str, int]]:
        """MCP tool call counts per context over the usage window.

        #1228: a cross-context recall(context_ids=[...]) bills one unit
        (the UsageStats row under the FIRST listed context); reads on the
        other listed contexts arrive as context_read_attributions rows and
        are merged in here — a context read only via cross-context recall
        no longer false-WARNs write_only_store.
        """
        since = utcnow() - timedelta(days=_USAGE_WINDOW_DAYS)
        conditions = [
            self._rows_of(UsageStats.user_id, UsageStats.context_id, user_id, owners, owned_ids),
            UsageStats.created_at >= since,
            UsageStats.endpoint.in_(_WATCHED_ENDPOINTS),
        ]
        if scope is not _ALL:
            conditions.append(UsageStats.context_id == scope)
        # #1822: split each endpoint's count by success so a failed write
        # (quota 429, permission 403, validation 422, crash 500) is not
        # mistaken for one. Per-endpoint totals still include failures.
        # A literal, not a bind parameter: the same expression must appear in
        # SELECT and GROUP BY, and two binds would be two distinct expressions.
        succeeded = UsageStats.status_code < literal_column("400")
        rows = await self.db.execute(
            select(
                UsageStats.context_id,
                UsageStats.endpoint,
                succeeded,
                func.count(UsageStats.id),
            )
            .where(*conditions)
            .group_by(UsageStats.context_id, UsageStats.endpoint, succeeded)
        )
        usage: dict[uuid.UUID | None, dict[str, int]] = defaultdict(dict)
        for context_id, endpoint, ok, count in rows.all():
            key = endpoint.removeprefix("mcp:")
            counts = usage[context_id]
            counts[key] = counts.get(key, 0) + int(count)
            if ok and key in _READ_TOOLS:
                counts["successful_reads"] = counts.get("successful_reads", 0) + int(count)
            elif ok and key in _WRITE_TOOLS:
                counts["successful_writes"] = counts.get("successful_writes", 0) + int(count)

        attr_conditions = [
            self._rows_of(
                ContextReadAttribution.user_id,
                ContextReadAttribution.context_id,
                user_id,
                owners,
                owned_ids,
            ),
            ContextReadAttribution.created_at >= since,
            ContextReadAttribution.endpoint.in_(_WATCHED_ENDPOINTS),
        ]
        if scope is not _ALL:
            attr_conditions.append(ContextReadAttribution.context_id == scope)
        attr_rows = await self.db.execute(
            select(
                ContextReadAttribution.context_id,
                ContextReadAttribution.endpoint,
                func.count(ContextReadAttribution.id),
            )
            .where(*attr_conditions)
            .group_by(ContextReadAttribution.context_id, ContextReadAttribution.endpoint)
        )
        for context_id, endpoint, count in attr_rows.all():
            key = endpoint.removeprefix("mcp:")
            counts = usage[context_id]
            counts[key] = counts.get(key, 0) + int(count)
            # Attribution rows are only written for a successful recall.
            if key in _READ_TOOLS:
                counts["successful_reads"] = counts.get("successful_reads", 0) + int(count)
        return dict(usage)

    async def _fetch_config_postures(
        self, user_id: str, scope: Any = _ALL, owned_ids: frozenset = frozenset()
    ) -> dict[uuid.UUID | None, dict[str, bool]]:
        """Search-config posture per covered context."""
        if not owned_ids:
            return {}
        conditions: list[Any] = [
            ContextSearchConfig.context_id.in_(owned_ids),
            Context.deleted_at.is_(None),
        ]
        if scope is not _ALL:
            conditions.append(ContextSearchConfig.context_id == scope)
        rows = await self.db.execute(
            select(
                ContextSearchConfig.context_id,
                ContextSearchConfig.reinforce_enabled,
                ContextSearchConfig.use_rerank,
            )
            .join(Context, Context.id == ContextSearchConfig.context_id)
            .where(*conditions)
        )
        postures: dict[uuid.UUID | None, dict[str, bool]] = {}
        for context_id, reinforce_on, rerank_on in rows.all():
            postures[context_id] = {
                "has_config": True,
                "reinforce_enabled": bool(reinforce_on),
                "use_rerank": bool(rerank_on),
            }
        return postures

    # -------------------------------------------------------------- grading

    @staticmethod
    def _grade_consolidation(
        window: list[dict[str, Any]], backlog: dict[str, Any]
    ) -> dict[str, Any]:
        """FAIL: latest run failed. WARN: degradation signals in the window."""
        notes: list[dict[str, Any]] = []
        status = STATUS_OK

        latest = window[0] if window else None
        total_failures = sum(r["llm_call_failures"] for r in window)
        degraded = sum(1 for r in window if r["status"] == "degraded")
        failed = sum(1 for r in window if r["status"] == "failed")
        overrides = sum(r["winner_overrides"] for r in window)
        deferred = sum(r["deferred_pairs"] for r in window)

        if latest and latest["status"] == "failed":
            # Total judge failure — the #1177 class; check the sleep LLM config.
            status = STATUS_FAIL
            notes.append(_note("latest_sleep_failed"))
        else:
            # #1229: 'degraded' has independent causes — a partially dead
            # judge (#1183), and with a healthy judge a phase that failed or a
            # phase that finished with failed items (a partial reindex,
            # #3036). One window can hold both kinds, so the notes are
            # independent (an elif hid the phase failure behind the judge
            # note) and each counts only its own runs.
            judge_degraded = sum(
                1 for r in window if r["status"] == "degraded" and r["llm_call_failures"] > 0
            )
            if total_failures > 0:
                # A partially dead judge grades 'degraded', never silently
                # 'completed' (#1183).
                status = STATUS_WARN
                notes.append(
                    _note("judge_failures", count=total_failures, degraded_runs=judge_degraded)
                )
            if degraded - judge_degraded > 0:
                # Runs degraded by a failed phase or a phase with failed items
                # (the run's error message names which) — blaming the judge
                # here sent operators to the wrong config. Distinct note code.
                status = STATUS_WARN
                notes.append(_note("degraded_runs", count=degraded - judge_degraded))
            if failed > 0:
                # The latest run recovered, but recent instability is worth a look.
                status = STATUS_WARN
                notes.append(_note("failed_runs_recovered", count=failed))
        if deferred > 0:
            # Cluster caps deferring pairs unjudged — dedup may be
            # structurally behind (the #1184 class).
            status = _worst([status, STATUS_WARN])
            notes.append(_note("deferred_pairs", count=deferred))
        if (
            backlog["oldest_days"] is not None
            and backlog["oldest_days"] > _BACKLOG_WARN_DAYS
            and status != STATUS_FAIL
        ):
            # A retention window is likely wanted (sleep_merge_retention_days, #1209).
            status = _worst([status, STATUS_WARN])
            notes.append(
                _note(
                    "merge_backlog_old",
                    oldest_days=backlog["oldest_days"],
                    threshold_days=_BACKLOG_WARN_DAYS,
                )
            )

        return {
            "status": status,
            "metrics": {
                "reports_in_window": len(window),
                "latest_status": latest["status"] if latest else None,
                "llm_call_failures": total_failures,
                "degraded_runs": degraded,
                "failed_runs": failed,
                "winner_overrides": overrides,
                "deferred_pairs": deferred,
                "merge_backlog_count": backlog["count"],
                "merge_backlog_oldest_days": backlog["oldest_days"],
            },
            "notes": notes,
        }

    @staticmethod
    def _grade_graph(stats: dict[str, Any], *, heuristics: bool = True) -> dict[str, Any]:
        """FAIL: weight invariant violated. WARN: suspiciously cold graph.

        ``heuristics=False`` (the unattributed bucket) skips the cold-graph
        check but never the deterministic invariant.
        """
        notes: list[dict[str, Any]] = []
        status = STATUS_OK

        if stats["weight_violations"] > 0:
            # The #1197 class of unclamped-accumulation bug.
            status = STATUS_FAIL
            notes.append(
                _note(
                    "edge_weight_violations",
                    count=stats["weight_violations"],
                    min=_EDGE_WEIGHT_MIN,
                    max=_EDGE_WEIGHT_MAX,
                )
            )
        elif (
            heuristics
            and stats["total_edges"] == 0
            and stats["active_memories"] >= _COLD_GRAPH_MIN_MEMORIES
        ):
            # The graph never warmed — check edge-formation gates / sleep_mode.
            status = STATUS_WARN
            notes.append(_note("cold_graph", active_memories=stats["active_memories"]))

        return {"status": status, "metrics": stats, "notes": notes}

    @staticmethod
    def _grade_retrieval(
        usage: dict[str, int],
        posture: dict[str, bool],
        *,
        active_memories: int,
        heuristics: bool = True,
    ) -> dict[str, Any]:
        """Informational; WARN only when memory is written but nothing reads it.

        A context with neither reads nor writes in the window is idle, not
        write-only (#1822): it stays OK with an informational ``idle_store``
        note. ``heuristics=False`` (the unattributed bucket) skips both
        checks — the bucket mixes scopes, so read/write ratios are noise.
        """
        notes: list[dict[str, Any]] = []
        status = STATUS_OK
        recalls = usage.get("recall", 0)
        recall_upcoming = usage.get("recall_upcoming", 0)
        # #1331: a context read exclusively via the spatial lane (field/mobile
        # agents) must not false-WARN write_only_store.
        recall_nearby = usage.get("recall_nearby", 0)
        # #1822: successful calls only — a failed read read nothing, a failed
        # write wrote nothing. The per-endpoint metrics keep every call.
        reads = usage.get("successful_reads", 0)
        writes = usage.get("successful_writes", 0)

        if heuristics and reads == 0 and active_memories > 0:
            if writes > 0:
                status = STATUS_WARN
                code = "write_only_store"
            else:
                code = "idle_store"
            notes.append(
                _note(
                    code,
                    window_days=_USAGE_WINDOW_DAYS,
                    active_memories=active_memories,
                )
            )

        return {
            "status": status,
            "metrics": {
                "window_days": _USAGE_WINDOW_DAYS,
                "recall_calls": recalls,
                "recall_upcoming_calls": recall_upcoming,
                "recall_nearby_calls": recall_nearby,
                "remember_calls": usage.get("remember", 0),
                # #1874: its own metric — one batch call writes several
                # memories, so it is not folded into remember_calls.
                "remember_batch_calls": usage.get("remember_batch", 0),
                "successful_read_calls": reads,
                "successful_write_calls": writes,
                "explore_calls": usage.get("explore", 0),
                **posture,
            },
            "notes": notes,
        }
