"""The one rule every public data read is built from (#2675).

A memory is public on an endpoint when it is a published document: it lives
in the bound workspace and context, is not deleted, and is a row the resource
indexer wrote for the bound resource whose point is that document's resource
point (``services.resource_indexer.owns_resource_point``). That is the point
the public searches match (its ``resource_id`` payload key is the slug), so
every public read serves the same rows. A row that fails the rule does not
exist for the public surface: not in results, not as a graph neighbour, not
in an error.

The rule has two parts, because SQL cannot compute the uuid5 the resource
point id is:

- ``public_rows`` (and ``published_rows`` for a caller that has the columns
  but no endpoint) is the SQL part: the slug matches the computed
  ``memories.resource_id`` column, the row carries the full natural key (doc
  id and a numeric version), and its point is not its own id
  (``models.memory.resource_owned_predicate``). A note written with
  ``remember(external_id=<slug>)`` carries the slug but writes its point
  under its own id: it fails here.
- ``is_published_document`` is the rest, checked in Python on every row a
  read returns (select ``PUBLISHED_DOCUMENT_COLUMNS`` with it): the point the
  row names is the one derived from the key it carries now. An indexer row
  whose ``details`` key was edited after indexing names the old key's point
  and fails here.

``recall``, ``reference`` and ``explore`` (and the REST public search's row
check) apply both. The two searches (public MCP ``recall`` and the REST
public search) also resolve a hit to its row by one rule
(``rows_named_by_points`` in the read, then ``documents_by_point``): a hit
names a published document only through the row's id or the row's current
point (``summary_embedding_id``). Any other point names no row, whatever
``memory_id`` its payload carries: the previous version's point the indexer
keeps for the orphan sweep after re-pointing a row, or a superseded point
whose cleanup failed. A document's stored fields are read from its current
point only (``is_document_point``). ``list_tags`` and the dataset facts aggregate in SQL and
apply the SQL part (``list_tags`` passes the slug and the same key and point
test to the shared tag query): an indexer row whose details key was edited
still counts there until its point is rewritten.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from typing import Any, TypeVar
from uuid import UUID

from sqlalchemy import ColumnElement, and_, or_

from mcp_server.public.publication import ServingEndpoint
from models.memory import Memory, resource_owned_predicate
from services.resource_indexer import names_own_resource_point

# The columns ``is_published_document`` reads, for statements that do not load the row.
PUBLISHED_DOCUMENT_COLUMNS = (
    Memory.summary_embedding_id,
    Memory.resource_id,
    Memory.resource_doc_id,
    Memory.resource_version,
)

_Row = TypeVar("_Row")


def published_rows(workspace_id: UUID, context_id: UUID, resource_id: str) -> ColumnElement[bool]:
    """The SQL part of the rule for the resource ``resource_id`` published by ``context_id``.

    Args:
        workspace_id: The publishing context's workspace.
        context_id: The publishing context.
        resource_id: The slug the context publishes.

    Returns:
        The condition a ``memories`` row must meet; rows that meet it are
        then checked with ``is_published_document``.
    """
    return and_(
        Memory.workspace_id == workspace_id,
        Memory.context_id == context_id,
        Memory.resource_id == resource_id,
        Memory.deleted_at.is_(None),
        resource_owned_predicate(),
    )


def public_rows(endpoint: ServingEndpoint) -> ColumnElement[bool]:
    """The SQL condition a ``memories`` row must meet to be served by ``endpoint``."""
    return published_rows(endpoint.workspace_id, endpoint.context_id, endpoint.resource_id)


def is_published_document(row: Any) -> bool:
    """Whether a row read through ``public_rows`` names its document's resource point.

    Args:
        row: A loaded ``Memory``, or a result row that selected
            ``PUBLISHED_DOCUMENT_COLUMNS``.

    Returns:
        ``owns_resource_point`` on the row's values: its point is the uuid5 of
        the key (slug, doc id, version) it carries.
    """
    return names_own_resource_point(
        row.summary_embedding_id, row.resource_id, row.resource_doc_id, row.resource_version
    )


def rows_named_by_points(point_ids: Collection[UUID]) -> ColumnElement[bool]:
    """The SQL part of resolving search hits: rows whose id or current point is a hit id.

    A search hit's id is the vector store point id: ``memories.id`` for a
    point under the row's own id, the row's ``summary_embedding_id`` for a
    resource document's point (#2953). Combine with ``published_rows`` /
    ``public_rows``; the rows read are then indexed with ``documents_by_point``.

    Args:
        point_ids: The hit ids.

    Returns:
        The condition on ``memories``.
    """
    ids = list(point_ids)
    return or_(Memory.id.in_(ids), Memory.summary_embedding_id.in_(ids))


def documents_by_point(rows: Iterable[_Row]) -> dict[UUID, _Row]:
    """The published documents among ``rows``, under each point id a hit may name them by.

    A row that fails ``is_published_document`` is left out. Each kept row is
    keyed by its id and by its current point (``summary_embedding_id``); a
    hit whose point id is not a key names no row, even when its payload's
    ``memory_id`` is a kept row's id (a previous version's point, a
    superseded point not yet removed).

    Args:
        rows: Rows read through ``rows_named_by_points`` and the SQL part of
            the rule (loaded ``Memory`` objects, or result rows that selected
            ``Memory.id`` and ``PUBLISHED_DOCUMENT_COLUMNS``).

    Returns:
        Point id to row.
    """
    index: dict[UUID, _Row] = {}
    for row in rows:
        if not is_published_document(row):
            continue
        index[row.id] = row  # type: ignore[attr-defined]
        index[row.summary_embedding_id] = row  # type: ignore[attr-defined]
    return index


def is_document_point(row: Any, point_id: UUID | None) -> bool:
    """Whether ``point_id`` is the row's current point, the one its stored fields are read from.

    A hit under the row's own id ranks the row (as in ``documents_by_point``)
    but carries no document fields of the row's current version.
    """
    return point_id is not None and point_id == row.summary_embedding_id
