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
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any
from uuid import UUID

from sqlalchemy import Integer, and_, literal, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.memory import EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge

# Hops walked from a target before the head is reported unknown. A chain of
# real updates is a handful long; the bound only stops a pathological graph.
MAX_CHAIN_DEPTH = 100


async def _superseders(db: AsyncSession, targets: set[UUID]) -> dict[UUID, list[tuple[Any, UUID]]]:
    """Live superseders reachable from ``targets``, keyed by the memory they replace.

    One recursive query walking ``dst → src`` over ``supersedes`` edges up to
    one hop past :data:`MAX_CHAIN_DEPTH` (so the walk can tell a chain that
    ends there from one that goes on). Each list is sorted oldest first by
    ``(created_at, id)``, so its last entry is the newest superseder, the one
    ``superseded_by`` names.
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
    chain = seed.union(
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
