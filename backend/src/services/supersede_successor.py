"""Whether a supersede suggestion's target is already replaced, and by what (#3210).

A memory saved twice (A and a paraphrase A' carrying ``supersede_candidate``
→ A) and then replaced once (B with ``supersedes=A``) left A' current next to
B. Accepting A''s suggestion then added a second superseder of A, so two
"current" versions of one fact stood side by side. This module answers the
question the read path, the accept path and Sleep's apply ask about such a
pair: does the target already have a live superseder other than the carrier,
and which memory heads that chain now.

The edges are read as recall's shadowing reads them (``supersedes`` rows of
any author and any scope, held to a live superseder), Sleep's non-hiding
links (#3020) included: they already mean "replaced" (``superseded_by``).
A deleted superseder breaks the chain there, as it stops shadowing.

#3217 asks the read path the converse question for pairs written before
#3210: which recall rows are one of two or more current heads of chains from
one fact (:func:`current_siblings`).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import CTE, Integer, Select, String, and_, func, literal, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_RELATED_TO,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    NeuralMemoryEdge,
)
from services.supersede_dismissal import WILDCARD_TARGET, dismissed_entry
from utils.datetime import to_utc_iso
from utils.observed_at import observed_at_from_details

# Hops walked from a target before the head is reported unknown. A chain of
# real updates is a handful long; the bound only stops a pathological graph.
MAX_CHAIN_DEPTH = 100

# #3217: the most other current versions one recall row names.
ALSO_CURRENT_LIMIT = 5


def _chain_select(targets: Collection[UUID] | Select[Any]) -> CTE:
    """The recursive CTE of live superseders reachable from ``targets``.

    Walks ``dst → src`` over ``supersedes`` edges up to one hop past
    :data:`MAX_CHAIN_DEPTH` (so the walk can tell a chain that ends there from
    one that goes on). Columns: ``dst_id``, ``src_id``, the superseder's
    ``created_at`` and ``depth``. ``targets`` is a set of ids or a selectable of
    one id column (#3217 seeds it from another CTE in the same statement).
    """
    superseder = Memory.__table__.alias("superseder")
    edge = NeuralMemoryEdge.__table__.alias("edge")
    seed = (
        select(
            edge.c.dst_id.label("dst_id"),
            edge.c.src_id.label("src_id"),
            superseder.c.created_at.label("created_at"),
            literal(1, Integer).label("depth"),
        )
        .join(
            superseder,
            and_(superseder.c.id == edge.c.src_id, superseder.c.deleted_at.is_(None)),
        )
        .where(edge.c.edge_type == EDGE_TYPE_SUPERSEDES, edge.c.dst_id.in_(targets))
        .cte("supersede_chain", recursive=True)
    )
    step_edge = NeuralMemoryEdge.__table__.alias("step_edge")
    step_superseder = Memory.__table__.alias("step_superseder")
    return seed.union(
        select(
            step_edge.c.dst_id,
            step_edge.c.src_id,
            step_superseder.c.created_at,
            (seed.c.depth + 1).label("depth"),
        )
        .select_from(seed)
        .join(
            step_edge,
            and_(
                step_edge.c.dst_id == seed.c.src_id,
                step_edge.c.edge_type == EDGE_TYPE_SUPERSEDES,
            ),
        )
        .join(
            step_superseder,
            and_(
                step_superseder.c.id == step_edge.c.src_id,
                step_superseder.c.deleted_at.is_(None),
            ),
        )
        .where(seed.c.depth <= MAX_CHAIN_DEPTH)
    )


async def _superseders(db: AsyncSession, targets: set[UUID]) -> dict[UUID, list[tuple[Any, UUID]]]:
    """Live superseders reachable from ``targets``, keyed by the memory they replace.

    One recursive query (:func:`_chain_select`). Each list is sorted oldest
    first by ``(created_at, id)``, so its last entry is the newest superseder,
    the one ``superseded_by`` names.
    """
    chain = _chain_select(targets)
    rows = await db.execute(select(chain.c.dst_id, chain.c.src_id, chain.c.created_at).distinct())
    by_dst: dict[UUID, list[tuple[Any, UUID]]] = {}
    for dst_id, src_id, created_at in rows.all():
        entries = by_dst.setdefault(dst_id, [])
        if all(src != src_id for _, src in entries):
            entries.append((created_at, src_id))
    for entries in by_dst.values():
        entries.sort(key=lambda entry: (entry[0], entry[1]))
    return by_dst


def _head(
    superseders: Mapping[UUID, list[tuple[Any, UUID]]], target_id: UUID, carrier_id: UUID
) -> tuple[bool, UUID | None]:
    """Walk from ``target_id`` along newest superseders.

    Returns ``(replaced, head)``: ``replaced`` when the target has a live
    superseder other than the carrier and the carrier is not one of them;
    ``head`` the last memory of the chain (it may be the carrier itself), or
    None when the chain runs past :data:`MAX_CHAIN_DEPTH`.
    """
    first = superseders.get(target_id, [])
    if any(src == carrier_id for _, src in first):
        # The carrier already supersedes the target: an accept adds nothing.
        return False, None
    others = [src for _, src in first if src != carrier_id]
    if not others:
        return False, None
    return True, _walk(superseders, target_id, others[-1])


def _walk(
    superseders: Mapping[UUID, list[tuple[Any, UUID]]], target_id: UUID, first: UUID
) -> UUID | None:
    """The head of the chain from ``first`` (a superseder of ``target_id``),
    following the newest superseder at every hop; None past the depth bound."""
    current = first
    visited = {target_id, current}
    hops = 1
    while True:
        later = superseders.get(current)
        if not later:
            return current
        following = later[-1][1]
        if following in visited:
            # A cycle: the last memory not yet seen heads it.
            return current
        if hops >= MAX_CHAIN_DEPTH:
            return None
        visited.add(following)
        current = following
        hops += 1


async def target_successors(
    db: AsyncSession, pairs: Mapping[UUID, UUID]
) -> dict[UUID, UUID | None]:
    """The carriers whose target another live memory already supersedes.

    ``pairs`` maps a carrier id to its suggestion's target id. A carrier has
    an entry only when the target has a live superseder other than the
    carrier and the carrier does not supersede it already; the value is the
    head of the chain (the current memory), or None past the depth bound.
    One query for every pair; nothing is read for no pairs.
    """
    if not pairs:
        return {}
    superseders = await _superseders(db, set(pairs.values()))
    result: dict[UUID, UUID | None] = {}
    for carrier_id, target_id in pairs.items():
        replaced, head = _head(superseders, target_id, carrier_id)
        if replaced:
            result[carrier_id] = head
    return result


async def superseder_heads(
    db: AsyncSession, targets: Collection[UUID], *, excluding: UUID
) -> dict[UUID, list[UUID]]:
    """Per target, the head of the chain through each of its live superseders.

    The memories that read as current for a target's fact: a superseder no
    one replaced is its own head; one replaced since is followed to the head
    as :func:`target_successors` follows it. ``excluding`` is the memory
    just written: its edges are left out, so it neither counts as a
    superseder nor ends a chain. Heads are deduplicated per target, oldest
    first superseder first; a chain past the depth bound has none. Nothing
    is checked for visibility: the caller holds the heads to its own rules.
    """
    if not targets:
        return {}
    superseders = {
        dst: kept
        for dst, entries in (await _superseders(db, set(targets))).items()
        if (kept := [entry for entry in entries if entry[1] != excluding])
    }
    result: dict[UUID, list[UUID]] = {}
    for target_id in targets:
        heads: list[UUID] = []
        for _, first in superseders.get(target_id, []):
            head = _walk(superseders, target_id, first)
            if head is not None and head not in heads:
                heads.append(head)
        if heads:
            result[target_id] = heads
    return result


async def visible_heads(
    db: AsyncSession,
    heads: Mapping[UUID, UUID | None],
    memories: Mapping[UUID, Any],
    *,
    filters: Mapping[str, Any] | None,
    user_id: str,
) -> dict[UUID, UUID]:
    """The heads of :func:`target_successors` the caller may be shown, per carrier.

    A head is named only when it is live, in the carrier's (workspace,
    context), passes the recall's trusted filter and survives the agent
    binding's row filter: an id is all that is shown, so the type, tag and
    importance filters do not apply. The binding filter runs without an
    operation, so a shadow-mode binding writes no second audit row for a page
    the recall already audits. An invisible head is not replaced by a memory
    further down the chain; its carrier simply has no entry.
    """
    from services.agent_binding_service import filter_memory_rows_by_binding
    from services.memory_listing import recall_trust_predicates

    wanted = {head for head in heads.values() if head is not None}
    if not wanted:
        return {}
    rows = await db.execute(
        select(
            Memory.id,
            Memory.workspace_id,
            Memory.context_id,
            Memory.type,
            Memory.source_type,
        ).where(
            Memory.id.in_(wanted),
            Memory.deleted_at.is_(None),
            *recall_trust_predicates(filters),
        )
    )
    kept, _denied = await filter_memory_rows_by_binding(
        db, list(rows.all()), operation=None, user_id=user_id
    )
    scope_of = {row.id: (row.workspace_id, row.context_id) for row in kept}
    visible: dict[UUID, UUID] = {}
    for carrier_id, head in heads.items():
        carrier = memories.get(carrier_id)
        if head is None or carrier is None:
            continue
        if scope_of.get(head) == (carrier.workspace_id, carrier.context_id):
            visible[carrier_id] = head
    return visible


def _replaced_by(down: Mapping[UUID, set[UUID]], start: UUID) -> set[UUID]:
    """The memories ``start`` replaces, directly or through its chain, within
    :data:`MAX_CHAIN_DEPTH` hops (``start`` itself not included)."""
    seen: set[UUID] = set()
    frontier = {start}
    for _ in range(MAX_CHAIN_DEPTH):
        frontier = {older for node in frontier for older in down.get(node, ())} - seen - {start}
        if not frontier:
            break
        seen |= frontier
    return seen


def _links(row: Any) -> set[UUID]:
    """What a memory says it stands next to: its declared ``related_to``
    edges (either direction) and the memory its dismissal names."""
    linked = {*(row.related_out or ()), *(row.related_in or ())}
    entry = dismissed_entry(row.supersede_candidate)
    if entry is not None and entry.get("memory_id") != WILDCARD_TARGET:
        try:
            linked.add(UUID(str(entry.get("memory_id"))))
        except ValueError:
            pass
    return linked


async def current_siblings(
    db: AsyncSession,
    rows: Mapping[UUID, Any],
    *,
    filters: Mapping[str, Any] | None,
    user_id: str,
    known: Mapping[UUID, Collection[UUID]] | None = None,
    dates: dict[UUID, str] | None = None,
) -> dict[UUID, list[UUID]]:
    """Per recall row, the other memories that also read as current (#3217).

    A row is marked when it heads its chain (no live superseder) and a live
    memory it replaces, directly or through its chain, also leads up to
    another head. Every head counts, not only the newest superseder's, so the
    two rows always name each other; a memory in a cycle is superseded and so
    never a head, and a memory past :data:`MAX_CHAIN_DEPTH` has superseders
    not read, so it is never named. Sleep's non-hiding links (#3020) count.

    A pair is settled, and not marked, when a memory left on one side (the
    head and what only it replaces) is joined to one on the other by a
    declared ``related_to`` edge of any author, either way, or names it in its
    dismissal (not the ``"*"`` one): "both are right". Only memories that
    supersede something carry their links in the read, which covers both
    heads and every chain between them.

    A head is named only when the caller may see it, as in
    :func:`visible_heads` (live, the row's workspace and context, the
    recall's trusted filter, the binding without an operation); an invisible
    one is dropped with no substitute. ``known`` holds, per row, ids the row
    names already (its suggestion, ``contradicts``, ``folded``); they are
    dropped before the cap of :data:`ALSO_CURRENT_LIMIT`, newest first.

    ``dates``, when given, receives each named memory's date (#3228): its
    ``observed_at`` as stored, else its ``created_at`` (UTC, ``Z``), read in
    the same statement, so the client can tell which version holds now.

    One statement for the page, plus the binding's own read for an
    agent-bound key when there is a head to name. Nothing is written.
    """
    from services.agent_binding_service import filter_memory_rows_by_binding
    from services.memory_listing import recall_trust_predicates

    if not rows:
        return {}
    roots = set(rows)

    older_edge = NeuralMemoryEdge.__table__.alias("older_edge")
    older_memory = Memory.__table__.alias("older_memory")
    older = (
        select(older_edge.c.dst_id.label("id"), literal(1, Integer).label("depth"))
        .join(
            older_memory,
            and_(older_memory.c.id == older_edge.c.dst_id, older_memory.c.deleted_at.is_(None)),
        )
        .where(older_edge.c.edge_type == EDGE_TYPE_SUPERSEDES, older_edge.c.src_id.in_(roots))
        .cte("replaced", recursive=True)
    )
    step_edge = NeuralMemoryEdge.__table__.alias("replaced_edge")
    step_memory = Memory.__table__.alias("replaced_memory")
    older = older.union(
        select(step_edge.c.dst_id, (older.c.depth + 1).label("depth"))
        .select_from(older)
        .join(
            step_edge,
            and_(
                step_edge.c.src_id == older.c.id,
                step_edge.c.edge_type == EDGE_TYPE_SUPERSEDES,
            ),
        )
        .join(
            step_memory,
            and_(step_memory.c.id == step_edge.c.dst_id, step_memory.c.deleted_at.is_(None)),
        )
        .where(older.c.depth < MAX_CHAIN_DEPTH)
    )
    chain = _chain_select(select(older.c.id))
    edges = (
        select(chain.c.dst_id, chain.c.src_id, func.min(chain.c.depth).label("depth"))
        .group_by(chain.c.dst_id, chain.c.src_id)
        .subquery("chain_edges")
    )
    related = NeuralMemoryEdge.__table__.alias("related")
    declared = and_(
        related.c.edge_type == EDGE_TYPE_RELATED_TO, related.c.origin == EDGE_ORIGIN_DECLARED
    )
    statement = (
        select(
            edges.c.dst_id,
            edges.c.src_id,
            edges.c.depth,
            Memory.id,
            Memory.created_at,
            Memory.details.op("->>", return_type=String)("observed_at").label("observed_at"),
            Memory.workspace_id,
            Memory.context_id,
            Memory.type,
            Memory.source_type,
            Memory.supersede_candidate,
            # Written on ``Memory`` itself, so this join is not aliased.
            and_(true(), *recall_trust_predicates(filters)).label("trusted"),
            select(func.array_agg(related.c.dst_id))
            .where(related.c.src_id == Memory.id, declared)
            .scalar_subquery()
            .label("related_out"),
            select(func.array_agg(related.c.src_id))
            .where(related.c.dst_id == Memory.id, declared)
            .scalar_subquery()
            .label("related_in"),
        )
        .select_from(edges)
        .join(Memory, Memory.id == edges.c.src_id)
    )
    result = (await db.execute(statement)).all()

    up: dict[UUID, set[UUID]] = {}
    down: dict[UUID, set[UUID]] = {}
    node: dict[UUID, Any] = {}
    depth: dict[UUID, int] = {}
    for row in result:
        up.setdefault(row.dst_id, set()).add(row.src_id)
        down.setdefault(row.src_id, set()).add(row.dst_id)
        node[row.src_id] = row
        depth[row.src_id] = min(depth.get(row.src_id, row.depth), row.depth)

    def is_head(memory_id: UUID) -> bool:
        # Superseded (a cycle's members too), or past the bound: not a head.
        return memory_id in node and memory_id not in up and depth[memory_id] <= MAX_CHAIN_DEPTH

    replaced: dict[UUID, set[UUID]] = {}

    def replaced_by(memory_id: UUID) -> set[UUID]:
        if memory_id not in replaced:
            replaced[memory_id] = _replaced_by(down, memory_id)
        return replaced[memory_id]

    links = {memory_id: _links(row) for memory_id, row in node.items()}

    def settled(root: UUID, head: UUID) -> bool:
        root_older, head_older = replaced_by(root), replaced_by(head)
        root_side = ({root} | root_older) - head_older
        head_side = ({head} | head_older) - root_older
        return any(
            links[member] & other
            for side, other in ((root_side, head_side), (head_side, root_side))
            for member in side
            if member in links
        )

    candidates: dict[UUID, list[UUID]] = {}
    for root in roots:
        if not is_head(root):
            continue
        scope = (rows[root].workspace_id, rows[root].context_id)
        skip = set(known.get(root, ())) if known else set()
        seen: set[UUID] = set()
        frontier = set(replaced_by(root))
        while frontier:
            seen |= frontier
            frontier = {s for m in frontier for s in up.get(m, ())} - seen
        heads = [
            m
            for m in seen
            if m != root
            and m not in skip
            and is_head(m)
            and node[m].trusted
            and (node[m].workspace_id, node[m].context_id) == scope
            and not settled(root, m)
        ]
        if heads:
            candidates[root] = heads
    if not candidates:
        return {}

    wanted = {m for heads in candidates.values() for m in heads}
    kept, _denied = await filter_memory_rows_by_binding(
        db, [node[m] for m in wanted], operation=None, user_id=user_id
    )
    allowed = {row.id for row in kept}
    siblings: dict[UUID, list[UUID]] = {}
    for root, heads in candidates.items():
        visible = sorted(
            (m for m in heads if m in allowed),
            key=lambda m: (node[m].created_at, m),
            reverse=True,
        )[:ALSO_CURRENT_LIMIT]
        if visible:
            siblings[root] = visible
            if dates is not None:
                for m in visible:
                    dates[m] = (
                        observed_at_from_details({"observed_at": node[m].observed_at})
                        or to_utc_iso(node[m].created_at)
                        or ""
                    )
    return siblings
