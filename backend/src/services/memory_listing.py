"""Deterministic memory reads beside ``recall`` (#1852): ``list`` and ``changes_since``.

``recall`` ranks and caps; these two lanes do neither. ``list`` returns every
live memory of one context that matches exact filters, ordered and paged;
``changes_since`` returns the context's memory-level change log — created,
updated, superseded, forgotten, restored — in time order with a keyset cursor; every
event of a forgotten memory is listed without its summary (#1876). With a
session (#2044), or for the caller's own writes (``by_me``, #2121), it reads
those write events from ``memory_revisions`` instead (``changes_in_session``). Plain SQL: no
embedding, no Hebbian write, so both are cheap enough for a session start.

Scoping is the REST list's: the caller must read the context; in a private
context only the owner's rows (identity-link aware, ``owned_by``) are visible;
the agent-binding predicate applies as everywhere else. ``listing_scope`` is
that scope, shared by the MCP list, the REST list of one context and the
never-delivered count (#3022), whose filter (``never_delivered``) comes from
``services.never_delivered``.
"""

from __future__ import annotations

import base64
import json
import re
from collections import Counter
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from qdrant_client.models import Range
from sqlalchemy import String, and_, case, cast, func, literal, or_, select, tuple_, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql import ColumnElement

from db.qdrant import _MAX_FILTER_TAGS, any_tag_spellings, widened_tag_groups
from models.auth import CONTEXT_TRUST_TIER_TRUSTED, Context
from models.memory import (
    EDGE_TYPE_SUPERSEDES,
    MEMORY_TYPE_CONVERSATION,
    REVISION_KIND_RESTORED,
    SOURCE_TYPE_CONNECTOR,
    Memory,
    MemoryRevision,
    NeuralMemoryEdge,
    not_turn_row_predicate,
)
from services.agent_binding_service import binding_memory_sql_predicate
from services.identity_link_service import owned_by
from services.memory_source import source_ref_predicate
from services.never_delivered import never_delivered_predicates
from services.write_provenance import SessionPrincipal, principal_predicate
from utils.datetime import parse_datetime_filter, to_utc_iso
from utils.event_dates import parse_event_bound
from utils.observed_at import parse_observed_bound
from utils.tag_groups import TAG_GROUPS_KEY, tag_groups_of
from utils.tag_normalize import mechanical_variant_key
from utils.user_facts_arm import USER_FACTS_TYPE, arm_author_ids

ORDER_COLUMNS = {
    "updated_at": func.coalesce(Memory.updated_at, Memory.created_at),
    "created_at": Memory.created_at,
    "importance": Memory.importance,
    # #2330: the event time; rows without one go last in both directions.
    "observed_at": Memory.observed_at,
    # The day the event began (details.event_start); rows without one go last.
    "event_start": Memory.event_start,
}
# The sort keys that are NULL on some rows: NULLS LAST in both directions.
_NULLABLE_ORDER = frozenset({"observed_at", "event_start"})
DIRECTIONS = ("asc", "desc")
MAX_LIMIT = 100
DEFAULT_LIMIT = 50
# ``restored`` (#3216): an un-forget, read from ``memory_revisions``; the row
# columns keep no trace of it.
KINDS = ("created", "updated", "superseded", "forgotten", "restored")
# #2044: the kinds of a session's own write events (``memory_revisions``).
# ``superseded`` is an edge, not a write a session is recorded for;
# ``restored`` is an un-forget (rollback_session, or restore_memory, #3216).
SESSION_KINDS = ("created", "updated", "forgotten", "restored")
_CURSOR_KINDS = frozenset(KINDS) | frozenset(SESSION_KINDS)
# Widest continuation token the change log emits: base64 of "<iso>|<kind>|<uuid>"
# (~90 characters). Envelopes that append next_cursor after measuring reserve it.
CHANGE_CURSOR_RESERVE = 96

_DETAILS_KEY = re.compile(r"^[A-Za-z0-9_]{1,64}$")
_SEPARATORS_SQL = "[[:space:]_-]+"
_SEPARATORS_PY = r"[ \t\n\r\f\v_-]+"  # POSIX [[:space:]] spelled out, same class
# ASCII digit runs as written, the same on both sides of the #2086 number guard.
_DIGIT_RUN_SQL = "[^0-9]+"
_DIGIT_RUN_PY = re.compile(r"[0-9]+")
_IMPORTANCE_OPS = {"gte": ">=", "lte": "<=", "gt": ">", "lt": "<"}
_TIME_FILTERS = {
    "created_after": (Memory.created_at, ">="),
    "created_before": (Memory.created_at, "<"),
    "updated_after": (Memory.updated_at, ">="),
    "updated_before": (Memory.updated_at, "<"),
}
# #2330: the event time, compared in the column's 20-char UTC text form (a
# date bound means the start of that day).
_OBSERVED_FILTERS = {
    "observed_after": (Memory.observed_at, ">="),
    "observed_before": (Memory.observed_at, "<"),
}
# The event's own days (details.event_start / event_end, ``YYYY-MM-DD``): a
# row matches when its [event_start, event_end] overlaps [after, before) —
# event_end >= after AND event_start < before. A row without an event date
# never matches. ``event_end`` falls back to ``event_start`` (a row written
# with the start only, as the point payload and the row readers read it).
_EVENT_FILTERS = {
    "event_after": (func.coalesce(Memory.event_end, Memory.event_start), ">="),
    "event_before": (Memory.event_start, "<"),
}
_KNOWN_FILTERS = {
    "type",
    "scope",
    "source_type",
    "delivery_mode",
    "tags",
    "tags_match",
    "tags_normalize",
    TAG_GROUPS_KEY,
    "importance",
    "source_uri_prefix",
    "source_ref",
    "trust_tier",
    "never_delivered",
    *_TIME_FILTERS,
    *_OBSERVED_FILTERS,
    *_EVENT_FILTERS,
}
_RECALL_ONLY = {"near", "within"}


def _naive_utc(value: Any, name: str) -> datetime:
    """ISO 8601 (naive = UTC, or aware) → naive UTC, the storage convention."""
    return parse_datetime_filter(value, name).astimezone(UTC).replace(tzinfo=None)


def _one_or_many(value: Any, name: str) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list) and value and all(isinstance(v, str) for v in value):
        return value
    raise ValueError(f"{name} must be a string or a non-empty list of strings")


def _normalized_needle(tag: str) -> str:
    """Fold a tag the way ``_SEPARATORS_SQL`` + ``lower()`` fold the stored ones.

    The two sides must agree character for character: ``str.lower`` (not
    ``casefold``, which expands ``ß`` to ``ss`` while Postgres ``lower`` keeps
    it) and the same separator class as the SQL pattern.
    """
    return re.sub(_SEPARATORS_PY, "", tag.lower())


def _digit_key(tag: str) -> str:
    """The tag's ASCII digit runs as written, comma-joined, as the guard's SQL computes them."""
    return ",".join(_DIGIT_RUN_PY.findall(tag))


def _all_tag_groups_predicates(
    tags: list[str], tag: ColumnElement[Any], folded: ColumnElement[str]
) -> list[ColumnElement[bool]]:
    """``tags_match='all'`` + ``tags_normalize``: one requirement per tag, as recall (#2086).

    recall's rule (``utils.tag_normalize.tag_filter_groups``, #2071) on this
    lane's fold: requested tags that are one tag written twice
    (``is_mechanical_variant``: ``Deploy`` / ``deploy``) are one requirement,
    satisfied by any stored tag with that fold. Two requested tags whose folds
    collide but whose numbers differ (``pr-123`` / ``pr-1-23``) stay two
    requirements, and a stored spelling counts only for the one whose digit
    runs it shares, so no single stored tag satisfies both. The guard compares
    ASCII digits only (no NFKC: the database need not be UTF8); colliding tags
    it cannot tell apart (full-width or other non-ASCII digits) each match
    their exact spellings instead.

    Args:
        tags: The requested tags, in filter order.
        tag: The unnested stored tag column.
        folded: ``tag`` under the lane's fold (``lower`` + ``_SEPARATORS_SQL``).

    Returns:
        One ``EXISTS`` predicate per requirement, to be ANDed.
    """
    # One pass, no pairwise comparison: the filter's tag count is unbounded.
    by_needle: dict[str, dict[object, list[str]]] = {}
    for t in dict.fromkeys(tags):
        variant = mechanical_variant_key(t)
        clusters = by_needle.setdefault(_normalized_needle(t), {})
        clusters.setdefault(variant if variant is not None else ("", t), []).append(t)
    digits = func.btrim(func.regexp_replace(tag, _DIGIT_RUN_SQL, ",", "g"), ",")
    out: list[ColumnElement[bool]] = []
    for needle, by_variant in by_needle.items():
        clusters = list(by_variant.values())
        if len(clusters) == 1:
            out.append(select(literal(1)).where(folded == needle).exists())
            continue
        keys = Counter(_digit_key(c[0]) for c in clusters)
        for cluster in clusters:
            key = _digit_key(cluster[0])
            if keys[key] == 1:
                match = and_(folded == needle, digits == key)
            else:
                match = tag.in_(cluster)
            out.append(select(literal(1)).where(match).exists())
    return out


def _trusted_predicate() -> ColumnElement[bool]:
    return and_(
        Memory.context_id.in_(
            select(Context.id).where(Context.trust_tier == CONTEXT_TRUST_TIER_TRUSTED)
        ),
        Memory.source_type != SOURCE_TYPE_CONNECTOR,
    )


def _details_equals(sub: str, value: bool | int | float | str) -> ColumnElement[bool]:
    """``details.<sub>`` equals the scalar ``value``: same JSON type, same text.

    The stored value must have the filter value's JSON type, so the string
    ``"true"`` does not match the boolean ``true`` and the string ``"2"`` does
    not match the number ``2``. A string is compared unescaped. A number is
    compared as it is written in the stored JSON (``details`` is a ``json``
    column, which keeps the text): ``2`` matches ``2`` but not ``2.0``, and
    ``2.0`` matches ``2.0`` but not ``2``. A missing key, ``null``, an object
    or an array never matches.
    """
    stored = Memory.details[sub]
    if isinstance(value, bool):  # before int: bool is an int subclass
        json_type, text = "boolean", "true" if value else "false"
    elif isinstance(value, str):
        json_type, text = "string", value
    else:
        json_type, text = "number", json.dumps(value)  # the spelling the column was written with
    return and_(func.json_typeof(stored) == json_type, stored.as_string() == text)


def tag_groups_predicates(groups: list[list[str]]) -> list[ColumnElement[bool]]:
    """One array overlap per group on the memory's own tags, to be ANDed.

    Args:
        groups: Checked groups (``utils.tag_groups``).
    """
    return [Memory.tags.overlap(cast(group, Memory.tags.type)) for group in groups]


def compile_memory_filters(
    filters: dict[str, Any] | None, *, viewer_user_id: str | None = None
) -> list[ColumnElement[bool]]:
    """Translate recall's filter vocabulary into SQL predicates on ``Memory``.

    Supported: type, scope, source_type, delivery_mode (string or list → IN);
    tags with tags_match any|all and tags_normalize (case, hyphen / underscore /
    space insensitive — the plural tolerance recall has is not applied here;
    under ``all`` same-fold tags with other numbers stay apart, as in recall:
    ``_all_tag_groups_predicates``);
    tag_groups instead of those three (at least one tag of every group, exact
    spelling, ``utils.tag_groups``);
    importance {gte, lte, gt, lt}; created_/updated_/observed_ after/before (ISO
    8601, after inclusive, before exclusive; an observed_* date means the start
    of that day, UTC, and a memory without an event time never matches);
    event_after / event_before (the event's own days: a memory matches when its
    event_start..event_end overlaps the window, after inclusive, before
    exclusive; a datetime event_after is its UTC day, a datetime event_before
    past midnight the day after it; a memory without an event date never
    matches); source_uri_prefix; source_ref (#3346: one creation source, or
    'unknown'); trust_tier='trusted';
    never_delivered=true (#3022: the viewer's own memories past the age
    threshold that were never delivered, ``services.never_delivered``; it
    needs ``viewer_user_id``, so a caller that passes none, recall's related
    index among them, refuses the key);
    ``details.<key>`` equality for a scalar value (see ``_details_equals``: same
    JSON type, and for a number the same spelling). ``near`` / ``within`` are
    recall_nearby's job and are refused by name. ``updated_after`` / ``updated_before`` read the
    ``updated_at`` column and therefore never match a never-edited memory, while
    ``order_by="updated_at"`` falls back to ``created_at`` for those rows.

    Args:
        filters: The filter object, or None.
        viewer_user_id: The caller, for ``never_delivered``; None where the
            filter is not offered.

    Raises:
        ValueError: an unknown key, a wrong type or an unsupported filter —
            caller errors, surfaced as validation_error.
    """
    if filters is None:
        return []
    if not isinstance(filters, dict):
        raise ValueError("filters must be an object")
    groups = tag_groups_of(filters)
    out: list[ColumnElement[bool]] = [] if groups is None else tag_groups_predicates(groups)
    tags = None
    tags_match = "any"
    tags_match_given = False
    tags_normalize = False
    for key, value in filters.items():
        if key in _RECALL_ONLY:
            raise ValueError(f"{key} is not supported by list; use recall_nearby for places")
        if key.startswith("details."):
            sub = key[len("details.") :]
            if not _DETAILS_KEY.match(sub):
                raise ValueError("details.<key> must match ^[A-Za-z0-9_]{1,64}$")
            if not isinstance(value, (bool, int, float, str)):
                raise ValueError(f"{key} must be a string, number or boolean")
            out.append(_details_equals(sub, value))
            continue
        if key not in _KNOWN_FILTERS:
            raise ValueError(f"unknown filter {key!r}")
        if key in ("type", "scope", "source_type", "delivery_mode"):
            out.append(getattr(Memory, key).in_(_one_or_many(value, key)))
        elif key == "tags":
            tags = _one_or_many(value, "tags")
        elif key == "tags_match":
            if value not in ("any", "all"):
                raise ValueError("tags_match must be 'any' or 'all'")
            tags_match = value
            tags_match_given = True
        elif key == "tags_normalize":
            if not isinstance(value, bool):
                raise ValueError("tags_normalize must be a boolean")
            tags_normalize = value
        elif key == "importance":
            if not isinstance(value, dict) or not value:
                raise ValueError("importance must be an object with gte/lte/gt/lt")
            for op, bound in value.items():
                if (
                    op not in _IMPORTANCE_OPS
                    or isinstance(bound, bool)  # True would silently read as 1.0
                    or not isinstance(bound, (int, float))
                ):
                    raise ValueError("importance accepts gte/lte/gt/lt with numbers")
                out.append(Memory.importance.op(_IMPORTANCE_OPS[op])(float(bound)))
        elif key in _TIME_FILTERS:
            column, op = _TIME_FILTERS[key]
            out.append(column.op(op)(_naive_utc(value, key)))
        elif key in _OBSERVED_FILTERS:
            column, op = _OBSERVED_FILTERS[key]
            out.append(column.op(op)(parse_observed_bound(value, key)[0]))
        elif key in _EVENT_FILTERS:
            column, op = _EVENT_FILTERS[key]
            out.append(column.op(op)(parse_event_bound(value, key)))
        elif key == "source_uri_prefix":
            if not isinstance(value, str) or not value:
                raise ValueError("source_uri_prefix must be a non-empty string")
            out.append(Memory.source_uri.startswith(value, autoescape=True))
        elif key == "source_ref":
            out.append(source_ref_predicate(value))
        elif key == "trust_tier":
            if value != "trusted":
                raise ValueError("trust_tier accepts 'trusted' only")
            out.append(_trusted_predicate())
        elif key == "never_delivered":
            if viewer_user_id is None:
                raise ValueError("never_delivered is not supported here")
            if value is not True:
                raise ValueError("never_delivered accepts true only")
            out.extend(never_delivered_predicates(viewer_user_id))
    if (tags_match_given or tags_normalize) and not tags:
        raise ValueError("tags_match / tags_normalize need a tags filter to apply to")
    if tags:
        if tags_normalize:
            needles = [_normalized_needle(t) for t in tags]
            tag = func.unnest(Memory.tags).column_valued("t")
            folded = func.regexp_replace(func.lower(tag), _SEPARATORS_SQL, "", "g")

            def exists_for(needle: str) -> ColumnElement[bool]:
                return select(literal(1)).where(folded == needle).exists()

            if tags_match == "all":
                out.extend(_all_tag_groups_predicates(tags, tag, folded))
            else:
                out.append(or_(*(exists_for(n) for n in needles)))
        else:
            arr = cast(tags, Memory.tags.type)
            out.append(
                Memory.tags.contains(arr) if tags_match == "all" else Memory.tags.overlap(arr)
            )
    return out


# The single-value row filters recall's Qdrant builder matches exactly
# (``MatchValue``) and its hydration post-filter compares with ``==``.
_RECALL_SINGLE_VALUE_FILTERS = ("type", "scope", "source_type")


def recall_row_predicates(filters: Mapping[str, Any] | None) -> list[ColumnElement[bool]]:
    """SQL predicates for the row filters a recall applied, for a row read outside the search.

    #2027: a supersede suggestion names another memory and carries its
    summary, so it must not bring back a row the recall's filters kept out.
    This projects the recall's *effective* filters (after the ``tags_normalize``
    widening) onto what :func:`compile_memory_filters` understands and
    delegates to it, reading them the way recall's Qdrant builder and its
    hydration post-filter do:

    - ``type``, ``scope``, ``source_type``: a string (the builder matches one
      value; an empty ``source_type`` is unset, as hydration reads it);
      ``source_uri_prefix``: a non-empty string.
    - ``importance``: the ``gte``/``lte``/``gt``/``lt`` bounds of a dict, read
      as the builder's ``Range`` reads them; a non-dict or an empty one is
      ignored, as the builder ignores it.
    - ``tags``: the non-empty strings of a list, the first 50, with
      ``tags_match``. A widened filter (``TAG_GROUPS_FILTER_KEY``) under
      ``all`` needs one spelling per group; under ``any`` the union of the
      groups. ``tags_normalize`` is not applied again: the widening already
      happened.
    - ``tag_groups``: one overlap per group. Recall checked the value before it
      searched, so a malformed one is an error here, never "no filter".
    - ``_user_facts_arm`` (#3068, the user facts lane's filter in place of
      ``type``): ``type = 'fact'`` OR a marked row of one of the arm's
      authors whose mark belongs to the text it was last embedded with
      (``user_fact_digest = embedded_text_digest``, the column form of
      ``user_fact_mark.mark_is_valid``). A malformed value keeps the ``fact``
      arm only.

    Not applied: ``trust_tier`` (:func:`recall_trust_predicates` carries it,
    apart, because the resolver's pool exemption must never relax it),
    ``analysis_cluster`` (a pool membership, not a row property), ``near`` /
    ``within`` / ``score_threshold`` / ``client`` (query shape), and the time
    windows (``created_*``, ``updated_*``, ``observed_*``, ``event_*``) — a target is older
    than its source by construction, so ``created_after`` would drop almost
    every suggestion.

    Never raises on a filter recall tolerated: a value recall could not have
    applied is ignored here rather than refused.

    Args:
        filters: The filter dict recall searched with, or None.

    Returns:
        Predicates on ``Memory`` to AND together; empty when nothing applies.

    Raises:
        ValueError: a ``tag_groups`` recall would have refused.
    """
    if not filters:
        return []
    projected: dict[str, Any] = {}
    for key in _RECALL_SINGLE_VALUE_FILTERS:
        value = filters.get(key)
        # The hydration post-filter skips an empty source_type (``if stype``);
        # Qdrant matches an empty type / scope, and so does this.
        if isinstance(value, str) and (value or key != "source_type"):
            projected[key] = value
    prefix = filters.get("source_uri_prefix")
    if isinstance(prefix, str) and prefix:
        projected["source_uri_prefix"] = prefix
    importance = filters.get("importance")
    if isinstance(importance, dict):
        # Read the bounds as recall's ``Range`` does (lax floats: "0.7" and
        # True count, None is no bound); bounds it refused never got here.
        try:
            parsed = Range(**{op: v for op, v in importance.items() if op in _IMPORTANCE_OPS})
        except (ValueError, TypeError):
            parsed = None
        if parsed is not None:
            bounds = {
                op: bound for op in _IMPORTANCE_OPS if (bound := getattr(parsed, op)) is not None
            }
            if bounds:
                projected["importance"] = bounds
    tag_groups = tag_groups_of(filters)
    group_predicates: list[ColumnElement[bool]] = (
        [] if tag_groups is None else tag_groups_predicates(tag_groups)
    )
    tags = filters.get("tags")
    tags_match = filters.get("tags_match", "any")
    if isinstance(tags, list) and tags_match in ("any", "all"):
        valid = [t for t in tags if isinstance(t, str) and t][:_MAX_FILTER_TAGS]
        groups = widened_tag_groups(dict(filters)) if valid else None
        if groups is not None and tags_match == "all":
            group_predicates = [
                Memory.tags.overlap(cast(group, Memory.tags.type)) for group in groups
            ]
        elif groups is not None:
            projected["tags"] = any_tag_spellings(groups)
        elif valid:
            projected["tags"] = valid
            projected["tags_match"] = tags_match
    authors = arm_author_ids(dict(filters))
    if authors is not None:
        fact = Memory.type == USER_FACTS_TYPE
        group_predicates.append(
            or_(
                fact,
                and_(
                    Memory.user_fact.is_(True),
                    Memory.user_fact_digest == Memory.embedded_text_digest,
                    Memory.user_id.in_(authors),
                ),
            )
            if authors
            else fact
        )
    return compile_memory_filters(projected) + group_predicates


def recall_trust_predicates(filters: Mapping[str, Any] | None) -> list[ColumnElement[bool]]:
    """SQL predicate for a recall's trusted filter, for a row read outside the search.

    #2257: the supersede resolver's trust rule — the SQL twin of the trusted
    post-filter recall's hydration applies (a trusted context, not a
    connector-ingested row; #887, #908), and the same predicate
    :func:`compile_memory_filters` builds for ``trust_tier``. Read exactly as
    ``memory_service._is_trusted_recall`` reads it, so the two cannot
    disagree. Kept apart from :func:`recall_row_predicates` (the precision
    filters) because the resolver exempts a target already in the recall's
    pool from those, and never from this.

    Args:
        filters: The filter dict recall searched with, or None.

    Returns:
        ``[trusted predicate]`` under ``trust_tier="trusted"``, else ``[]``.
    """
    if (filters or {}).get("trust_tier") == "trusted":
        return [_trusted_predicate()]
    return []


def names_turn_type(value: Any) -> bool:
    """Whether a ``type`` filter names the stored-turn type (#3091): the string
    ``conversation`` or a list that contains it."""
    if isinstance(value, str):
        return value == MEMORY_TYPE_CONVERSATION
    if isinstance(value, (list, tuple)):
        return MEMORY_TYPE_CONVERSATION in value
    return False


def listing_scope(
    *,
    context_id: UUID,
    owner_user_id: str | None,
    binding: ColumnElement[bool] | None,
    include_turns: bool = False,
) -> list[ColumnElement[bool]]:
    """The rows a list of one context may show, before any filter (#3022).

    Live rows of ``context_id``; in a private context (``owner_user_id`` set)
    only the owner's, identity-link aware; and the agent-binding predicate
    when the caller is bound (the caller awaits
    ``binding_memory_sql_predicate`` and passes the result). The MCP list, the
    REST list of one context and the never-delivered count all scope with it.
    Stored conversation turns are left out unless ``include_turns`` (#3091).
    """
    where: list[ColumnElement[bool]] = [
        Memory.deleted_at.is_(None),
        Memory.context_id == context_id,
    ]
    if not include_turns:
        where.append(not_turn_row_predicate())
    if owner_user_id is not None:
        where.append(owned_by(Memory.user_id, owner_user_id))
    if binding is not None:
        where.append(binding)
    return where


async def count_never_delivered(
    db: AsyncSession,
    *,
    context_id: UUID,
    owner_user_id: str | None,
    viewer_user_id: str,
    now: datetime | None = None,
    exempt: Collection[str] | None = None,
) -> int:
    """How many memories of ``context_id`` are never delivered for ``viewer_user_id`` (#3022).

    One ``count(*)`` over :func:`listing_scope` and
    :func:`services.never_delivered.never_delivered_predicates`: the number
    equals the ``total`` of a list with ``never_delivered`` for the same
    viewer, context and instant. Live: nothing caches it.
    """
    binding = await binding_memory_sql_predicate(db)
    where = listing_scope(context_id=context_id, owner_user_id=owner_user_id, binding=binding)
    where.extend(never_delivered_predicates(viewer_user_id, now=now, exempt=exempt))
    total = (await db.execute(select(func.count()).select_from(Memory).where(*where))).scalar_one()
    return int(total)


@dataclass(frozen=True)
class ListPage:
    rows: list[Memory]
    total: int
    has_more: bool


def listing_order(column: Any, direction: str, *, nulls_last: bool) -> tuple[Any, Any]:
    """The ``ORDER BY`` of a list: ``column`` in ``direction``, then the id the same way.

    Shared by the MCP list and ``GET /memory/list`` (#3380). ``nulls_last`` is
    for a key that is NULL on some rows (#2330): they go last in both directions
    (Postgres puts NULLs first on DESC by default).
    """
    if direction == "asc":
        key, tie = column.asc(), Memory.id.asc()
    else:
        key, tie = column.desc(), Memory.id.desc()
    return (key.nulls_last() if nulls_last else key), tie


async def list_memories(
    db: AsyncSession,
    *,
    context_id: UUID,
    owner_user_id: str | None,
    filters: dict[str, Any] | None = None,
    predicates: list[ColumnElement[bool]] | None = None,
    order_by: str = "updated_at",
    direction: str = "desc",
    offset: int = 0,
    limit: int = DEFAULT_LIMIT,
    viewer_user_id: str | None = None,
    include_turns: bool = False,
) -> ListPage:
    """Every live memory of ``context_id`` matching ``filters``, ordered and paged.

    ``owner_user_id`` is the caller in a private context (identity-link aware)
    and ``None`` in a shared one. ``viewer_user_id`` is the caller, handed to
    :func:`compile_memory_filters` when ``filters`` is passed raw. Order is ``(order_by, id)`` so pages are
    stable; ``total`` is the full match count for the same predicates, read in
    its own statement — under concurrent writes an offset page can shift, which
    is inherent to offset paging (``changes_since`` has the keyset cursor).
    """
    if order_by not in ORDER_COLUMNS:
        raise ValueError(f"order_by must be one of {', '.join(ORDER_COLUMNS)}")
    if direction not in DIRECTIONS:
        raise ValueError("direction must be 'asc' or 'desc'")
    binding = await binding_memory_sql_predicate(db)
    where: list[Any] = listing_scope(
        context_id=context_id,
        owner_user_id=owner_user_id,
        binding=binding,
        include_turns=include_turns,
    )
    # The handler compiles before it opens a session, so a bad filter costs no
    # database round trip; other callers may still pass the raw dict.
    where.extend(
        predicates
        if predicates is not None
        else compile_memory_filters(filters, viewer_user_id=viewer_user_id)
    )
    order = listing_order(
        ORDER_COLUMNS[order_by], direction, nulls_last=order_by in _NULLABLE_ORDER
    )
    total = (await db.execute(select(func.count()).select_from(Memory).where(*where))).scalar_one()
    rows = (
        (
            await db.execute(
                select(Memory).where(*where).order_by(*order).offset(offset).limit(limit + 1)
            )
        )
        .scalars()
        .all()
    )
    return ListPage(rows=list(rows[:limit]), total=int(total), has_more=len(rows) > limit)


@dataclass(frozen=True)
class Change:
    memory_id: UUID
    kind: str
    at: datetime
    summary: str | None  # None: the memory is forgotten (soft-deleted)
    superseded_by: UUID | None


@dataclass(frozen=True)
class ChangePage:
    changes: list[Change]
    next_cursor: str | None


def change_item(c: Change) -> dict[str, Any]:
    """One change as every envelope renders it (``changes_since`` and ``bootstrap``).

    ``summary`` is omitted for an event of a forgotten memory, ``superseded_by``
    for every kind but ``superseded`` (the omit-empty response convention); a
    superseded event of a forgotten memory therefore keeps ``superseded_by``.
    """
    return {
        "memory_id": str(c.memory_id),
        "kind": c.kind,
        "at": to_utc_iso(c.at),
        **({"summary": c.summary} if c.summary is not None else {}),
        **({"superseded_by": str(c.superseded_by)} if c.superseded_by else {}),
    }


@dataclass(frozen=True)
class ChangeCursor:
    """A decoded ``changes_since`` continuation token.

    ``at`` / ``kind`` / ``memory_id`` are the keyset position. ``since`` /
    ``until`` are the window a duration argument resolved to on the first
    page (#3246), pinned so later pages keep it; ``None`` when that argument
    was not a duration (or the token predates the pin).
    """

    at: datetime
    kind: str
    memory_id: UUID
    since: datetime | None = None
    until: datetime | None = None


_INVALID_CURSOR = "cursor must be the next_cursor of a previous changes_since response"


def encode_change_cursor(
    change: Change, *, since: datetime | None = None, until: datetime | None = None
) -> str:
    """The continuation token after ``change``.

    Without ``since`` / ``until`` the token is ``base64("<at>|<kind>|<id>")``,
    as it always was. With either (a duration window, #3246) two fields
    follow — ``"|<since>|<until>"``, an unpinned one empty — so a follow-up
    page resolves the duration to the first page's instant.
    """
    raw = f"{change.at.isoformat()}|{change.kind}|{change.memory_id}"
    if since is not None or until is not None:
        pinned_since = since.isoformat() if since is not None else ""
        pinned_until = until.isoformat() if until is not None else ""
        raw += f"|{pinned_since}|{pinned_until}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def read_change_cursor(cursor: str) -> ChangeCursor:
    """Decode a continuation token, pinned window included (#3246).

    A token without the pinned fields (every token before #3246, and every one
    of an ISO-only window) decodes with ``since`` / ``until`` ``None``. Pinned
    values must be naive UTC and hold the position (``since <= at < until``);
    any other token raises the same ``ValueError`` a malformed one does.
    """
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        parts = base64.urlsafe_b64decode(padded.encode()).decode().split("|")
        if len(parts) not in (3, 5):
            raise ValueError
        at_s, kind, mid = parts[:3]
        if kind not in _CURSOR_KINDS:
            raise ValueError
        at = datetime.fromisoformat(at_s)
        since = until = None
        if len(parts) == 5:
            since_s, until_s = parts[3:]
            if not since_s and not until_s:
                raise ValueError
            since = datetime.fromisoformat(since_s) if since_s else None
            until = datetime.fromisoformat(until_s) if until_s else None
            if at.tzinfo is not None or any(
                v is not None and v.tzinfo is not None for v in (since, until)
            ):
                raise ValueError  # stored change times and windows are naive UTC
            if since is not None and since > at:
                raise ValueError
            if until is not None and at >= until:
                raise ValueError
        return ChangeCursor(at=at, kind=kind, memory_id=UUID(mid), since=since, until=until)
    except Exception as e:  # any malformed token is a caller error
        raise ValueError(_INVALID_CURSOR) from e


def decode_change_cursor(cursor: str) -> tuple[datetime, str, UUID]:
    """The keyset position of a continuation token (see :func:`read_change_cursor`)."""
    c = read_change_cursor(cursor)
    return c.at, c.kind, c.memory_id


def pin_change_cursor(cursor: str, *, since: datetime | None, until: datetime | None) -> str:
    """``cursor`` re-encoded with the pinned window (#3246); unchanged without one."""
    if since is None and until is None:
        return cursor
    c = read_change_cursor(cursor)
    change = Change(memory_id=c.memory_id, kind=c.kind, at=c.at, summary=None, superseded_by=None)
    return encode_change_cursor(change, since=since, until=until)


async def changes_since(
    db: AsyncSession,
    *,
    context_id: UUID,
    owner_user_id: str | None,
    since: datetime,
    until: datetime | None,
    kinds: tuple[str, ...] = KINDS,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    trusted_only: bool = False,
    include_turns: bool = False,
) -> ChangePage:
    """The context's memory-level change log in ``[since, until)``, oldest first.

    created: ``created_at`` in the window. updated: ``updated_at`` in the window
    and later than ``created_at`` — an edit, the tag union of a Sleep merge
    winner or the rollback of a promotion; never the initial write, an
    embedding retry, a promotion, or an importance re-evaluation or its
    rollback: the embedding pipeline keeps its own clock
    (``embedding_attempted_at``) and so does re-evaluation
    (``importance_reevaluated_at``, #3019); neither stamps ``updated_at``.
    Nor does ``forget``: a forgotten memory has an updated event only for an edit
    made before its ``deleted_at`` (#1924).
    superseded: a ``supersedes`` edge in the window whose live source is the
    newer memory — ``at`` is the edge's ``created_at``, which the upsert
    re-dates when an existing edge of another type becomes ``supersedes``, so
    a supersession declared over an older semantic link is dated when it was
    declared; ``superseded_by`` is the source id.
    forgotten: ``deleted_at`` in the window, listed while the tombstone exists;
    a forgotten row's earlier created / updated / superseded events stay in the
    log too. Every event of a forgotten memory, whatever its kind, carries
    ``memory_id`` / ``kind`` / ``at`` only, plus ``superseded_by`` (the live
    newer memory's id) on a superseded event: ``summary`` is ``None`` (#1876),
    so ``forget`` retracts the text from this lane as it does from the others
    while the log keeps its shape.
    restored (#3216): a ``restored`` revision in the window — ``restore_memory``
    or a ``rollback_session`` un-forget. A restore clears ``deleted_at`` and
    stamps neither ``created_at`` nor ``updated_at``, so without it a reader
    that saw ``forgotten`` would never learn the memory came back; the
    ``forgotten`` event it reversed leaves the log with the tombstone.
    Keyset cursor over ``(at, kind, id)``, so a page is never shifted by rows
    written after it was read.
    """
    for kind in kinds:
        if kind not in KINDS:
            raise ValueError(f"kinds must be a subset of {', '.join(KINDS)}")
    if until is not None and until <= since:
        raise ValueError("until must be later than since")
    common: list[Any] = [Memory.context_id == context_id]
    if not include_turns:
        # #3091: stored conversation turns are left out unless asked for.
        common.append(not_turn_row_predicate())
    if owner_user_id is not None:
        common.append(owned_by(Memory.user_id, owner_user_id))
    if trusted_only:
        common.append(_trusted_predicate())
    binding = await binding_memory_sql_predicate(db)
    if binding is not None:
        common.append(binding)

    def window(column: Any) -> list[Any]:
        preds = [column >= since]
        if until is not None:
            preds.append(column < until)
        return preds

    parts = []
    none_uuid = literal(None).cast(Memory.id.type)
    # NULL for a soft-deleted row, cast so every part of the union has one type.
    live_summary = case(
        (Memory.deleted_at.is_not(None), literal(None).cast(Memory.summary.type)),
        else_=Memory.summary,
    )

    def event(kind: str, at: Any, superseded_by: Any) -> Any:
        # Every part labels its columns: the union takes its names from the
        # first part, and any kind may be the first when ``kinds`` is narrowed.
        return select(
            Memory.id.label("memory_id"),
            literal(kind).label("kind"),
            at.label("at"),
            live_summary.label("summary"),
            superseded_by.label("superseded_by"),
        )

    if "created" in kinds:
        parts.append(
            event("created", Memory.created_at, none_uuid).where(
                *common, *window(Memory.created_at)
            )
        )
    if "updated" in kinds:
        parts.append(
            event("updated", Memory.updated_at, none_uuid).where(
                *common,
                Memory.updated_at.is_not(None),
                Memory.updated_at > Memory.created_at,
                # A tombstone written before #1924 has forget's own stamp in
                # updated_at, just after deleted_at: only an edit made before
                # the delete is one.
                or_(Memory.deleted_at.is_(None), Memory.updated_at < Memory.deleted_at),
                *window(Memory.updated_at),
            )
        )
    if "superseded" in kinds:
        newer = aliased(Memory)
        parts.append(
            event("superseded", NeuralMemoryEdge.created_at, NeuralMemoryEdge.src_id)
            .select_from(NeuralMemoryEdge)
            .join(Memory, Memory.id == NeuralMemoryEdge.dst_id)
            .join(newer, newer.id == NeuralMemoryEdge.src_id)
            .where(
                *common,
                NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
                newer.deleted_at.is_(None),
                newer.context_id == context_id,  # edges are intra-context; never leak a foreign id
                *window(NeuralMemoryEdge.created_at),
            )
        )
    if "forgotten" in kinds:
        parts.append(
            event("forgotten", Memory.deleted_at, none_uuid).where(
                *common, Memory.deleted_at.is_not(None), *window(Memory.deleted_at)
            )
        )
    if "restored" in kinds:
        parts.append(
            event("restored", MemoryRevision.at, none_uuid)
            .select_from(MemoryRevision)
            .join(Memory, Memory.id == MemoryRevision.memory_id)
            .where(
                *common,
                # The revision's own context leads idx_memory_revisions_actor_at.
                MemoryRevision.context_id == context_id,
                MemoryRevision.kind == REVISION_KIND_RESTORED,
                *window(MemoryRevision.at),
            )
        )
    if not parts:
        return ChangePage(changes=[], next_cursor=None)
    u = union_all(*parts).subquery("changes") if len(parts) > 1 else parts[0].subquery("changes")
    key = tuple_(u.c.at, cast(u.c.kind, String), u.c.memory_id)
    query = select(u.c.memory_id, u.c.kind, u.c.at, u.c.summary, u.c.superseded_by)
    if cursor:
        at, kind, mid = decode_change_cursor(cursor)
        query = query.where(key > tuple_(literal(at), literal(kind), literal(mid)))
    query = query.order_by(u.c.at.asc(), u.c.kind.asc(), u.c.memory_id.asc()).limit(limit + 1)
    rows = (await db.execute(query)).all()
    changes = [
        Change(
            memory_id=r.memory_id,
            kind=r.kind,
            at=r.at,
            summary=r.summary,
            superseded_by=r.superseded_by,
        )
        for r in rows[:limit]
    ]
    next_cursor = encode_change_cursor(changes[-1]) if len(rows) > limit and changes else None
    return ChangePage(changes=changes, next_cursor=next_cursor)


async def changes_in_session(
    db: AsyncSession,
    *,
    context_id: UUID,
    session_id: str | None,
    principal: SessionPrincipal | None,
    owner_user_id: str | None,
    since: datetime,
    until: datetime | None,
    kinds: tuple[str, ...] = SESSION_KINDS,
    cursor: str | None = None,
    limit: int = DEFAULT_LIMIT,
    include_turns: bool = False,
) -> ChangePage:
    """One session's write events in the context in ``[since, until)``, oldest first (#2044).

    Read from ``memory_revisions``: every ``created`` / ``updated`` /
    ``forgotten`` / ``restored`` event the session wrote, ``at`` being the
    event's own time, so two edits of one memory are two events. The session
    is addressed with its principal (``principal``: the caller sub and the
    credential's agent) — another principal's session under the same id
    selects nothing, exactly like an id never used. ``principal=None`` is the
    context owner's view: every principal's events under that id.

    ``session_id=None`` (#2121, ``changes_since(by_me=true)``): every event of
    ``principal`` in the window, any session or none — what
    ``rollback_session(since, until)`` addresses. A principal is required
    then (``idx_memory_revisions_actor_at``).

    ``summary`` is the memory's live one, omitted when the memory is
    forgotten (the #1876 rule). The private-context owner filter and the
    agent-binding predicate apply as in ``changes_since``; the cursor is its
    ``(at, kind, memory_id)`` keyset.
    """
    for kind in kinds:
        if kind not in SESSION_KINDS:
            raise ValueError(f"kinds must be a subset of {', '.join(SESSION_KINDS)}")
    if until is not None and until <= since:
        raise ValueError("until must be later than since")
    if session_id is None and principal is None:
        raise ValueError("changes_in_session needs a session_id or a principal")
    where: list[Any] = [
        MemoryRevision.context_id == context_id,
        MemoryRevision.kind.in_(kinds),
        MemoryRevision.at >= since,
        # The revision's context is copied from the row; never list a row
        # that is not in the context the caller was authorized for.
        Memory.context_id == context_id,
    ]
    if until is not None:
        where.append(MemoryRevision.at < until)
    if session_id is not None:
        where.append(MemoryRevision.session_id == session_id)
    if principal is not None:
        where.append(
            principal_predicate(MemoryRevision.actor_user_id, MemoryRevision.agent_id, principal)
        )
    if not include_turns:
        where.append(not_turn_row_predicate())  # #3091
    if owner_user_id is not None:
        where.append(owned_by(Memory.user_id, owner_user_id))
    binding = await binding_memory_sql_predicate(db)
    if binding is not None:
        where.append(binding)
    live_summary = case(
        (Memory.deleted_at.is_not(None), literal(None).cast(Memory.summary.type)),
        else_=Memory.summary,
    )
    query = (
        select(
            MemoryRevision.memory_id,
            MemoryRevision.kind,
            MemoryRevision.at,
            live_summary.label("summary"),
        )
        .join(Memory, Memory.id == MemoryRevision.memory_id)
        .where(*where)
    )
    if cursor:
        at, kind, mid = decode_change_cursor(cursor)
        query = query.where(
            tuple_(MemoryRevision.at, cast(MemoryRevision.kind, String), MemoryRevision.memory_id)
            > tuple_(literal(at), literal(kind), literal(mid))
        )
    query = query.order_by(
        MemoryRevision.at.asc(), MemoryRevision.kind.asc(), MemoryRevision.memory_id.asc()
    ).limit(limit + 1)
    rows = (await db.execute(query)).all()
    changes = [
        Change(memory_id=r.memory_id, kind=r.kind, at=r.at, summary=r.summary, superseded_by=None)
        for r in rows[:limit]
    ]
    next_cursor = encode_change_cursor(changes[-1]) if len(rows) > limit and changes else None
    return ChangePage(changes=changes, next_cursor=next_cursor)
