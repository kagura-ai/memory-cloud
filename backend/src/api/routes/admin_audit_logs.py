"""Admin read of the audit log (Issue #2835, #3163).

``GET /api/v1/admin/audit-logs`` — the ``audit_logs`` rows, newest first,
behind the system-admin gate in every ``SYSTEM_ADMIN_MODE`` (``AdminUser``: a
system admin in ``session`` mode, an operator principal in ``service`` mode;
``off`` is 404).

``services.audit_log_catalog`` decides what the route answers, per action:
its category, the ``user_metadata`` keys answered and whether the two value
columns are answered. Every action a writer stores is listed there (a test
walks the writers), so the route reads every action. Adding to the catalog
is a reviewed change. The names below are the catalog's, for the route and
its tests:

- ``AUDIT_LOG_ACTIONS``: the actions the route returns. Every query carries
  them (``_action_predicate``), narrowed by ``action`` and ``category``.
- ``PLAIN_VALUE_ACTIONS``: the actions whose writer stores plain values in
  the two value columns; only they answer ``old_value`` / ``new_value``.
- ``AUDIT_METADATA_KEYS``: per action, the ``user_metadata`` keys answered.

Each read writes one ``audit_log_read`` row (the filters used, never the
rows), committed before the answer is returned: a read whose row cannot be
stored is answered with an error, not with rows.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import AwareDatetime, BeforeValidator, ConfigDict
from sqlalchemy import ColumnElement, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.dependencies import AdminUser
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import AuditLog
from services.audit_log_catalog import (
    AUDIT_ACTIONS,
    AUDIT_CATEGORIES,
    AUDIT_LOG_READ_ACTION,
    STRING_LIST_KEYS,
    AuditCategory,
    actions_of,
)
from utils.datetime import to_utc_iso
from utils.exceptions import ValidationError
from utils.logger import get_logger
from utils.query_bounds import MAX_INT32, NO_NUL_PATTERN

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/audit-logs", tags=["admin"])

# The actions this route returns: every action a writer stores.
AUDIT_LOG_ACTIONS: frozenset[str] = frozenset(AUDIT_ACTIONS)

if TYPE_CHECKING:
    AuditLogAction = str
else:
    # A literal of every listed action: an unlisted value is a 422 and the
    # OpenAPI schema enumerates them.
    AuditLogAction = Literal[tuple(sorted(AUDIT_LOG_ACTIONS))]

# The actions whose writer stores plain values (roles, numbers, states) in
# ``old_value_hash`` / ``new_value_hash``.
PLAIN_VALUE_ACTIONS: frozenset[str] = frozenset(
    action for action, spec in AUDIT_ACTIONS.items() if spec.plain_values
)

# The ``user_metadata`` keys answered, per action: what its writer stores.
AUDIT_METADATA_KEYS: dict[str, frozenset[str]] = {
    action: spec.metadata_keys for action, spec in AUDIT_ACTIONS.items()
}

# ``user_agent`` is an unbounded column holding the raw header: the answer
# carries its first characters only.
USER_AGENT_MAX_CHARS = 512

# The listed key that holds a list of objects.
_INVITATIONS_KEY = "invitations"
_INVITATION_KEYS = ("id", "workspace_id", "invited_by")


class AuditLogEntry(TZAwareBaseModel):
    """One audit row."""

    model_config = ConfigDict(extra="forbid")

    id: int
    created_at: datetime
    action: str
    category: AuditCategory
    user_id: str
    user_email: str
    resource: str
    old_value: str | None
    new_value: str | None
    metadata: dict[str, Any] | None
    ip_address: str | None
    user_agent: str | None


class AuditLogListResponse(TZAwareBaseModel):
    """A page of audit rows and the cursor of the next page."""

    model_config = ConfigDict(extra="forbid")

    entries: list[AuditLogEntry]
    next_before_id: int | None


def _invitation(entry: dict[str, Any]) -> dict[str, str]:
    """An ``invitations`` entry reduced to its three string keys."""
    return {
        key: entry[key] for key in _INVITATION_KEYS if key in entry and isinstance(entry[key], str)
    }


def audit_metadata_of(action: str, stored: Any) -> dict[str, Any] | None:
    """The stored ``user_metadata`` through the action's key list.

    Args:
        action: The row's action.
        stored: The row's ``user_metadata`` (a dict, or None).

    Returns:
        None when nothing or no object is stored. Else the keys listed for
        the action in ``AUDIT_METADATA_KEYS`` whose value is a string, a
        number, a boolean or null; a key of ``STRING_LIST_KEYS`` also as a
        list of strings, and ``invitations`` as a list of objects reduced to ``id``,
        ``workspace_id`` and ``invited_by``. Every other key, object or list
        is left out.
    """
    if not isinstance(stored, dict):
        return None
    listed = AUDIT_METADATA_KEYS.get(action, frozenset())
    answered: dict[str, Any] = {}
    for key, value in stored.items():
        if key not in listed:
            continue
        if value is None or isinstance(value, str | int | float | bool):
            answered[key] = value
        elif key in STRING_LIST_KEYS and isinstance(value, list):
            if all(isinstance(item, str) for item in value):
                answered[key] = list(value)
        elif key == _INVITATIONS_KEY and isinstance(value, list):
            answered[key] = [_invitation(entry) for entry in value if isinstance(entry, dict)]
    return answered


def _action_predicate(
    asked: Collection[str] | None, categories: Collection[str] | None = None
) -> ColumnElement[bool]:
    """The one place the ``action`` condition is built: never absent.

    Without ``asked`` and ``categories`` it is every listed action; each
    narrows it to the listed actions asked for, or of the categories asked for.
    """
    actions = AUDIT_LOG_ACTIONS if asked is None else AUDIT_LOG_ACTIONS.intersection(asked)
    if categories is not None:
        actions = actions & actions_of(list(categories))
    return AuditLog.action.in_(sorted(actions))


def _iso_8601(value: Any) -> Any:
    """Read a query value as an ISO 8601 date and time (the zone is checked by the type).

    A time whose UTC value falls outside the calendar (year 1 with a positive
    offset, year 9999 with a negative one) is refused here: ``created_at`` is
    compared in UTC.
    """
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None:
                parsed.astimezone(UTC)
        except (ValueError, OverflowError):
            raise ValueError("an ISO 8601 date and time with a zone is required") from None
        return parsed
    return value


ZonedDatetime = Annotated[AwareDatetime, BeforeValidator(_iso_8601)]


def _naive_utc(value: datetime) -> datetime:
    """An aware datetime as the naive UTC value ``created_at`` stores."""
    return value.astimezone(UTC).replace(tzinfo=None)


class AuditLogRangeError(ValidationError):
    """``from`` is later than ``to`` (422)."""

    log_level = "warning"

    def __init__(self) -> None:
        super().__init__("'from' must not be later than 'to'", field="from")


# The columns the read selects. The two value columns are answered for
# ``PLAIN_VALUE_ACTIONS`` only, ``user_metadata`` through ``audit_metadata_of``,
# ``user_agent`` cut to ``USER_AGENT_MAX_CHARS``.
_COLUMNS = (
    AuditLog.id,
    AuditLog.created_at,
    AuditLog.action,
    AuditLog.user_id,
    AuditLog.user_email,
    AuditLog.resource,
    AuditLog.old_value_hash,
    AuditLog.new_value_hash,
    AuditLog.user_metadata,
    AuditLog.ip_address,
    AuditLog.user_agent,
)


def _entry(row: Any) -> AuditLogEntry:
    """Build one entry from a row of ``_COLUMNS``."""
    plain = row.action in PLAIN_VALUE_ACTIONS
    return AuditLogEntry(
        id=row.id,
        created_at=row.created_at,
        action=row.action,
        user_id=row.user_id,
        user_email=row.user_email,
        resource=row.resource,
        old_value=row.old_value_hash if plain else None,
        new_value=row.new_value_hash if plain else None,
        metadata=audit_metadata_of(row.action, row.user_metadata),
        ip_address=row.ip_address,
        user_agent=row.user_agent[:USER_AGENT_MAX_CHARS] if row.user_agent else row.user_agent,
        category=AUDIT_ACTIONS[row.action].category,
    )


def _description() -> str:
    """The route's description, with the catalog's actions per category."""
    # One list item per paragraph; a paragraph's parenthesized literals are
    # one string (implicit concatenation, intended).
    lines = [
        "The audit rows, newest first.",
        "",
        (
            "The filters combine with AND. Page with `before_id`: pass the "
            "`next_before_id` of the previous answer; it is null on the last page. "
            "`action` and `category` are repeatable; with both, an action must "
            "match each."
        ),
        "",
        (
            "Each entry answers `id`, `created_at` (UTC), `action`, its `category`, "
            "`user_id`, `user_email` and `resource` as stored, so a row shows what "
            "an account erasure left of it. `user_id` and `user_email` are the "
            "actor (the subject for sign-up rows and for `account_erasure`, a fixed "
            "actor string for system rows); `resource` names the object, e.g. "
            "`workspace:<id>`, `context:<id>`, `api_key:<public id>` or "
            "`user:<id>`. In `service` mode an actor is stored as "
            "`operator:<address>`. `ip_address` and `user_agent` are answered where "
            f"the writer stored them (`user_agent`: the first {USER_AGENT_MAX_CHARS} "
            "characters), else null."
        ),
        "",
        "`old_value` and `new_value` are answered for "
        + ", ".join(f"`{action}`" for action in sorted(PLAIN_VALUE_ACTIONS))
        + ", and are null for every other action (whose writers store nothing "
        "or a keyed hash there). `metadata` holds the keys listed for the "
        "row's action: ids, enum values, counts, booleans and times, never "
        "content, addresses or names.",
        "",
        (
            "Every read stores one `audit_log_read` row (category `audit_read`) "
            "with the filters used: the actions and categories asked for, the "
            "range, the page and the count answered; whether `user_id`, "
            "`user_email` or `resource` was given, never their values. To poll for "
            "new rows without reading your own reads, ask for the other categories."
        ),
        "",
        "| `category` | `action` |",
        "|---|---|",
    ]
    for category in AUDIT_CATEGORIES:
        actions = sorted(actions_of([category]))
        lines.append(f"| `{category}` | " + ", ".join(f"`{a}`" for a in actions) + " |")
    return "\n".join(lines)


def _iso(value: datetime | None) -> str | None:
    """An asked time as stored on the read's row: UTC, ``Z``-suffixed."""
    return to_utc_iso(_naive_utc(value)) if value is not None else None


@router.get(
    "",
    response_model=AuditLogListResponse,
    summary="Read the audit log",
    description=_description(),
)
async def list_audit_logs(
    admin: AdminUser,
    action: list[AuditLogAction] | None = Query(
        default=None, description="Repeatable. Only the listed actions; another value is a 422."
    ),
    category: list[AuditCategory] | None = Query(
        default=None,
        description="Repeatable. Only the actions of these categories; another value is a 422.",
    ),
    user_id: str | None = Query(
        default=None,
        min_length=1,
        max_length=255,
        pattern=NO_NUL_PATTERN,
        description="Exact match on the stored value.",
    ),
    user_email: str | None = Query(
        default=None,
        min_length=1,
        max_length=255,
        pattern=NO_NUL_PATTERN,
        description="Exact match on the stored value.",
    ),
    resource: str | None = Query(
        default=None,
        min_length=1,
        max_length=255,
        pattern=NO_NUL_PATTERN,
        description="Exact match on the stored value.",
    ),
    from_: ZonedDatetime | None = Query(
        default=None,
        alias="from",
        description="Rows created at or after this time. ISO 8601 with a zone.",
    ),
    to: ZonedDatetime | None = Query(
        default=None, description="Rows created before this time. ISO 8601 with a zone."
    ),
    limit: int = Query(default=50, ge=1, le=100),
    before_id: int | None = Query(
        default=None, ge=1, le=MAX_INT32, description="Cursor: rows with a smaller `id`."
    ),
    db: AsyncSession = Depends(get_db),
) -> AuditLogListResponse:
    if from_ is not None and to is not None and from_ > to:
        raise AuditLogRangeError()

    conditions: list[ColumnElement[bool]] = [_action_predicate(action, category)]
    if user_id is not None:
        conditions.append(AuditLog.user_id == user_id)
    if user_email is not None:
        conditions.append(AuditLog.user_email == user_email)
    if resource is not None:
        conditions.append(AuditLog.resource == resource)
    if from_ is not None:
        conditions.append(AuditLog.created_at >= _naive_utc(from_))
    if to is not None:
        conditions.append(AuditLog.created_at < _naive_utc(to))
    if before_id is not None:
        conditions.append(AuditLog.id < before_id)

    rows = (
        await db.execute(
            select(*_COLUMNS).where(*conditions).order_by(AuditLog.id.desc()).limit(limit + 1)
        )
    ).all()
    entries = [_entry(row) for row in rows[:limit]]
    next_before_id = entries[-1].id if len(rows) > limit else None

    actions = sorted(set(action)) if action is not None else None
    categories = sorted(set(category)) if category is not None else None
    # The read's own row, committed before the answer leaves (fail closed).
    # The three exact-match filters can hold another person's id or address:
    # only whether they were given is stored, as on the log line.
    actor_id = str(admin["user_id"])
    # The admin's user row is held to the commit (an operator has none): a
    # running erasure of the admin is waited for, a committed one is a 404
    # with no row (the row would bring back the erased id and address).
    from services.erasure_write_guard import hold_remember_author

    await hold_remember_author(db, actor_id)
    db.add(
        AuditLog(
            user_id=actor_id,
            user_email=admin.get("email") or actor_id,
            action=AUDIT_LOG_READ_ACTION,
            resource="audit_logs",
            user_metadata={
                "actions": actions,
                "categories": categories,
                "user_id_filter": user_id is not None,
                "user_email_filter": user_email is not None,
                "resource_filter": resource is not None,
                "from": _iso(from_),
                "to": _iso(to),
                "limit": limit,
                "before_id": before_id,
                "count": len(entries),
            },
        )
    )
    await db.commit()

    logger.info(
        "audit_logs_listed",
        admin_user=admin["user_id"],
        count=len(entries),
        limit=limit,
        actions=actions,
        categories=categories,
        user_id_filter=user_id is not None,
        user_email_filter=user_email is not None,
        resource_filter=resource is not None,
        from_set=from_ is not None,
        to_set=to is not None,
        before_id_set=before_id is not None,
    )
    return AuditLogListResponse(entries=entries, next_before_id=next_before_id)
