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
check) apply both. ``list_tags`` and the dataset facts aggregate in SQL and
apply the SQL part (``list_tags`` passes the slug and the same key and point
test to the shared tag query): an indexer row whose details key was edited
still counts there until its point is rewritten.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, and_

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
