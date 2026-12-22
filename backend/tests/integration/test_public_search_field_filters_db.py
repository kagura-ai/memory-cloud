"""#3261: the public search's field filters read the real schema rows.

The route is driven directly with a PostgreSQL session; the schema lookup
(``get_latest_schema``: the resource by slug, then its highest version) is
real, the buckets, gates and the search itself are doubled. Covers an owner
schema with a ``facet`` field, a registered feed schema (``record_type``
filterable without a hint), and a newer schema version that turns the field
private (refused, although older points still carry the value).
"""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes import public_search as route
from api.routes.public_search import PublicSearchRequest, public_search
from auth.workspace_roles import WorkspaceRole
from models.auth import Context, WorkspaceMember
from models.resource import Resource, ResourceSchema
from models.sync_feed_schemas import SCHEMA_V2
from utils.exceptions import ValidationError

from ._admin_helpers import make_user, make_workspace

pytestmark = pytest.mark.asyncio


def _field(name: str, **overrides: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": name,
        "type": "text",
        "description": name,
        "classification": "public",
        "index_hint": "facet",
    }
    d.update(overrides)
    return d


async def _seed(db: AsyncSession, *versions: list[dict[str, Any]]) -> Context:
    """A public context holding a resource whose schema has ``versions`` in order."""
    user = make_user()
    db.add(user)
    await db.flush()
    workspace = make_workspace(owner_user_id=user.user_id)
    db.add(workspace)
    await db.flush()
    slug = f"catalog-{uuid4().hex[:8]}"
    resource = Resource(
        id=uuid4(), workspace_id=workspace.id, resource_id=slug, created_by=user.user_id
    )
    context = Context(
        id=uuid4(),
        workspace_id=workspace.id,
        name=f"pub-{uuid4().hex[:8]}",
        created_by=user.user_id,
        is_private=False,
        is_public=True,
        resource_id=slug,
    )
    db.add_all(
        [
            WorkspaceMember(
                workspace_id=workspace.id, user_id=user.user_id, role=WorkspaceRole.OWNER
            ),
            resource,
            context,
        ]
    )
    await db.flush()
    for number, definitions in enumerate(versions, start=1):
        db.add(
            ResourceSchema(
                resource_pk=resource.id,
                resource_id=slug,
                schema_version=number,
                field_definitions=definitions,
            )
        )
    await db.flush()
    return context


async def _run(db: AsyncSession, context: Context, filters: dict[str, Any]) -> tuple[Any, Any]:
    search = MagicMock()
    search.return_value.hybrid_search = AsyncMock(return_value=[])
    with (
        patch.object(route, "check_public_search_rate_limit", AsyncMock(return_value=True)),
        patch.object(route, "_charge_public_usage_budget", AsyncMock()),
        patch.object(route, "ensure_not_capacity_locked", AsyncMock()),
        patch.object(route, "ensure_slot_active", AsyncMock()),
        patch.object(route, "SearchService", search),
        patch.object(route, "get_active_store", lambda: None),
        patch.object(route, "log_usage", AsyncMock()),
    ):
        response = await public_search(
            context_id=context.id,
            request=PublicSearchRequest(query="q", filters=filters),
            api_key=None,
            db=db,
        )
    return response, search.return_value.hybrid_search


async def test_an_owner_facet_field_filters(db_session: AsyncSession) -> None:
    context = await _seed(db_session, [_field("lang"), _field("title", index_hint="fulltext")])
    response, searched = await _run(db_session, context, {"lang": ["ja", "en"]})
    assert response.schema_version == 1
    assert searched.await_args.kwargs["filters"] == {
        "_resource_scope": context.resource_id,
        "_resource_fields": {"lang": ["en", "ja"]},
    }


async def test_a_registered_feed_schema_filters_on_record_type(db_session: AsyncSession) -> None:
    context = await _seed(db_session, SCHEMA_V2.stored_definitions())
    # The registry identifies the schema by version and hash: store it as
    # the registered version.
    await db_session.execute(
        ResourceSchema.__table__.update()
        .where(ResourceSchema.resource_id == context.resource_id)
        .values(schema_version=SCHEMA_V2.version)
    )
    response, searched = await _run(db_session, context, {"record_type": "faq"})
    assert response.schema_version == SCHEMA_V2.version
    assert searched.await_args.kwargs["filters"] == {
        "_resource_scope": context.resource_id,
        "_resource_fields": {"record_type": ["faq"]},
    }
    with pytest.raises(ValidationError) as exc:
        await _run(db_session, context, {"title": "x"})
    assert exc.value.details["filterable_fields"] == ["record_type"]


async def test_a_newer_version_that_makes_the_field_private_refuses_it(
    db_session: AsyncSession,
) -> None:
    context = await _seed(
        db_session,
        [_field("lang"), _field("kind")],
        [_field("lang", classification="internal"), _field("kind")],
    )
    with pytest.raises(ValidationError) as exc:
        await _run(db_session, context, {"lang": "en"})
    assert exc.value.details == {
        "field": "filters.lang",
        "reason": "filter_field_not_filterable",
        "filterable_fields": ["kind"],
    }
    response, searched = await _run(db_session, context, {"kind": "faq"})
    assert response.schema_version == 2
    assert searched.await_args.kwargs["filters"] == {
        "_resource_scope": context.resource_id,
        "_resource_fields": {"kind": ["faq"]},
    }
