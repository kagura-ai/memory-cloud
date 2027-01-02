"""What an additional host profile shows of a person's own data.

Each model is the whole answer: a field added to an answer of the default host
does not appear here until it is listed. Left out are the account id and name,
what a client stored beside the text of a memory, the names of its origin, and
the settings of a context. The answers are returned as they are, so the schema
of the routes stays the one of the default host.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from config.plan_tiers import UNLIMITED_CONTEXTS
from models.api_base import TZAwareBaseModel


class ProfileContext(TZAwareBaseModel):
    """One context."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    display_name: str | None
    description: str | None
    #: The one a connection of the profile works in when it names none.
    is_default: bool
    memory_count: int
    created_at: datetime
    last_activity_at: datetime | None


class ProfileContextList(BaseModel):
    contexts: list[ProfileContext]
    total: int


class ProfileMemory(TZAwareBaseModel):
    """One opened memory."""

    model_config = ConfigDict(from_attributes=True)

    memory_id: UUID
    summary: str
    context_summary: str | None
    content: str
    type: str
    tags: list[str]
    importance: float
    created_at: datetime
    updated_at: datetime
    observed_at: str | None
    source_ref: str
    version: int
    historical: bool
    #: Fields whose value at an earlier version was erased: missing, not empty.
    unavailable_fields: list[str] | None


class ProfileMeter(BaseModel):
    """``used`` None: not readable now. ``limit`` None: no limit; 0: none allowed."""

    id: Literal["memories", "memories_daily", "contexts"]
    used: int | None
    limit: int | None
    unit: Literal["count"] = "count"
    #: ``day`` is a UTC day.
    period: Literal["current", "day"] = "current"


class ProfileUsage(BaseModel):
    workspace_id: UUID
    quota_usage: list[ProfileMeter]


def _answer(body: BaseModel) -> JSONResponse:
    return JSONResponse(body.model_dump(mode="json"))


def profile_contexts(contexts: Iterable[Any], default_context_id: UUID | None) -> JSONResponse:
    """The list of contexts, newest first; the id breaks ties of equal times."""
    shown = [
        ProfileContext.model_validate(context).model_copy(
            update={"is_default": context.id == default_context_id}
        )
        for context in sorted(contexts, key=lambda c: (c.created_at, c.id), reverse=True)
    ]
    return _answer(ProfileContextList(contexts=shown, total=len(shown)))


def profile_memory(memory: Any) -> JSONResponse:
    """One memory, of the service's ``ReferenceResponse``."""
    return _answer(ProfileMemory.model_validate(memory))


def profile_usage(
    workspace_id: UUID,
    *,
    memories: tuple[int, int],
    memories_daily: tuple[int | None, int],
    contexts: tuple[int, int],
) -> JSONResponse:
    """The meters, each as ``(used, limit)``."""
    return _answer(
        ProfileUsage(
            workspace_id=workspace_id,
            quota_usage=[
                ProfileMeter(id="memories", used=memories[0], limit=memories[1]),
                ProfileMeter(
                    id="memories_daily",
                    used=memories_daily[0],
                    limit=memories_daily[1],
                    period="day",
                ),
                ProfileMeter(
                    id="contexts",
                    used=contexts[0],
                    limit=None if contexts[1] >= UNLIMITED_CONTEXTS else contexts[1],
                ),
            ],
        )
    )
