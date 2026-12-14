"""Audit rows of personal API keys and context exports (#3163).

Each helper adds one ``audit_logs`` row to the caller's session; the caller
commits it with the change it records. The rows hold ids, the operation and
the credential type only: never a key's name or secret, never memory content.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from auth.programmatic_workspace_auth import principal_via
from models.auth import APIKey, AuditLog
from services.audit_log_catalog import (
    API_KEY_CREATED_ACTION,
    API_KEY_REGENERATED_ACTION,
    CONTEXT_EXPORTED_ACTION,
)
from utils.datetime import to_utc_iso


def _actor_columns(user: dict, actor_id: str | None = None) -> tuple[str, str]:
    """The row's ``user_id`` and ``user_email``: the acting principal."""
    actor = actor_id or str(user["user_id"])
    return actor, user.get("email") or f"{actor}@api"


def add_personal_key_row(
    db: AsyncSession, user: dict, key: APIKey, *, replaced: APIKey | None = None
) -> None:
    """Add the row of a personal API key its owner created or rotated.

    Args:
        db: The session the key is written in.
        user: The acting principal dict (the key's owner).
        key: The new key (flushed: its public id is set).
        replaced: The key a rotation revoked; ``None`` for a new key.
    """
    # The owner acts on their own key: the key's ``user_id`` is the actor.
    actor_id, actor_email = _actor_columns(user, key.user_id)
    metadata: dict[str, Any] = {
        "workspace_id": str(key.workspace_id) if key.workspace_id else None,
        "agent_id": str(key.agent_id) if key.agent_id else None,
        "minted_key_prefix": key.key_prefix,
        "via": principal_via(user),
        "expires_at": to_utc_iso(key.expires_at) if key.expires_at else None,
    }
    action = API_KEY_CREATED_ACTION
    if replaced is not None:
        action = API_KEY_REGENERATED_ACTION
        metadata["replaced_key_id"] = replaced.public_id
    db.add(
        AuditLog(
            user_id=actor_id,
            user_email=actor_email,
            action=action,
            resource=f"api_key:{key.public_id}",
            user_metadata=metadata,
        )
    )


def add_context_export_row(
    db: AsyncSession,
    user: dict,
    *,
    actor_id: str,
    context_id: UUID,
    workspace_id: UUID | None,
    memory_count: int,
) -> None:
    """Add the row of a completed context export: ids and the count only."""
    actor_id, actor_email = _actor_columns(user, actor_id)
    metadata: dict[str, Any] = {
        "workspace_id": str(workspace_id) if workspace_id else None,
        "memory_count": memory_count,
        "via": principal_via(user),
    }
    if user.get("api_key_prefix"):
        metadata["key_prefix"] = user["api_key_prefix"]
    db.add(
        AuditLog(
            user_id=actor_id,
            user_email=actor_email,
            action=CONTEXT_EXPORTED_ACTION,
            resource=f"context:{context_id}",
            user_metadata=metadata,
        )
    )
