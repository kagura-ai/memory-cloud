"""Embedded LanceDB vector store — the "Kagura Lite" backend (PREVIEW).

Activated by ``vector_backend=lance`` (env ``KAGURA_VECTOR_BACKEND=lance``).
Targets single-process self-hosted / CLI / desktop / edge deployments where
running a separate Qdrant server is undesirable. The server (multi-process +
nightly Sleep writer) deployment should stay on Qdrant — LanceDB writes are
single-process and this backend is not built for concurrent multi-writer use.

Design (mirrors the Qdrant data path so no higher layer changes):

* **Japanese stays owned by Sudachi.** Documents are indexed on a single
  weighted ``search_text`` column built from the *already Sudachi-tokenized*
  payload fields (``summary_tokens`` ×2, ``context_summary_tokens`` ×2,
  ``content_tokens`` ×1, plus ``summary_reading`` for the hiragana fallback).
  Field weighting is expressed as token repetition (higher TF). Queries are
  tokenized through the exact same pipeline as ``search_memories_fulltext``
  (lemmas + readings + augmentation + synonym expansion; the previous form of
  a non-Japanese query's words in this store's own units, #3307), so Japanese recall
  behavior matches the Qdrant path without relying on LanceDB's native CJK
  tokenizer.
* **Hybrid fusion stays in services/search_service.py.** This store returns
  semantic-only and BM25-only results in the same shape as the Qdrant
  functions; the 60/40 fusion is unchanged at the call layer.
* **Isolation is a SQL ``WHERE`` string** (``build_lance_filter``) used as a
  LanceDB pre-filter. ``workspace_id`` / ``context_id`` are UUID-validated;
  ``user_id`` is an OAuth2 sub (not a UUID). Every embedded literal is
  single-quote escaped, so no value can break out of its string context.

PREVIEW limitations (documented, not silently dropped):

* ``copy_context_points`` / the admin BM25-drift scroll are not implemented
  for this backend and raise :class:`NotImplementedError`.
  (``delete_user_points`` — GDPR cross-collection erasure — IS implemented
  as of #1336.)
* Cosine ``_distance`` is converted to a similarity score via ``1 - distance``.
* End-to-end behavior requires ``lancedb`` installed (``uv sync --locked
  --extra lite``) and is pending live validation; the SQL filter
  builder is unit-tested independently of LanceDB.
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from uuid import UUID

from config.constants import is_valid_resource_id
from db.qdrant import _MAX_ANY_SPELLINGS, extract_score_threshold, widened_tag_groups
from utils.datetime import parse_datetime_filter, to_utc_iso
from utils.event_dates import event_payload_value, parse_event_bound
from utils.exceptions import QdrantError
from utils.geo_location import (
    extract_near_filter,
    extract_within_filter,
    haversine_m,
    point_in_polygon,
)
from utils.logger import get_logger
from utils.observed_at import parse_observed_bound
from utils.resource_field_filter import RESOURCE_FIELDS_FILTER_KEY, extract_resource_scope
from utils.tag_groups import tag_groups_of
from utils.tokenizer import build_fulltext_query, tokenize_for_search

if TYPE_CHECKING:  # pragma: no cover - typing only
    import lancedb

logger = get_logger(__name__)

DEFAULT_COLLECTION = "kagura_memories"

# Field weights for the combined FTS column, expressed as token repetition.
# Mirrors the field weights of utils/sparse_vector.build_document_sparse_vector
# (summary 2.0 / context_summary 2.0 / content 1.0, plus the reading fallback).
# The BM25 saturation and length normalisation that builder applies (#2984) are
# not repeated here: LanceDB's own FTS scores with BM25.
_FIELD_REPEATS: tuple[tuple[str, str, int], ...] = (
    ("summary_tokens", "summary", 2),
    ("context_summary_tokens", "context_summary", 2),
    ("content_tokens", "content", 1),
)
_MAX_TAGS = 50

# #1332: near post-filter overfetch — the spatial predicate is applied
# post-hoc, so fetch a wider similarity window before filtering (Qdrant
# prefilters server-side; this narrows the backend parity gap).
_NEAR_OVERFETCH = 10
_NEAR_FETCH_CAP = 1000


# ---------------------------------------------------------------------------
# SQL filter builder (pure Python, unit-tested without LanceDB)
# ---------------------------------------------------------------------------
def _validate_uuid(value: str, field_name: str) -> None:
    """Reject non-UUID isolation values before they reach a SQL string.

    Mirrors db.qdrant._validate_uuid_format. Defense-in-depth alongside quote
    escaping: isolation keys are always UUIDs, so anything else is rejected.
    """
    from config.constants import ERROR_MSG_INVALID_UUID

    if not value or not isinstance(value, str):
        raise ValueError(ERROR_MSG_INVALID_UUID.format(field=field_name, value=value or "(empty)"))
    try:
        UUID(value)
    except (ValueError, AttributeError) as e:
        raise ValueError(ERROR_MSG_INVALID_UUID.format(field=field_name, value=value)) from e


def _sql_str(value: str) -> str:
    """Quote a string literal for a LanceDB/DataFusion SQL filter.

    Single quotes are doubled per SQL string-literal rules. Isolation values
    are UUID-validated upstream, but every embedded literal is escaped here so
    metadata filter values (scope/type/tags/dates) cannot break out either.
    """
    return "'" + str(value).replace("'", "''") + "'"


def _distinct_any_groups(groups: list[list[str]]) -> list[list[str]]:
    """The groups an ``any`` clause ORs, each spelling once (#2096).

    Same spellings as ``db.qdrant.any_tag_spellings``: first occurrence order,
    at most ``_MAX_ANY_SPELLINGS`` in all; a group left empty is dropped.
    """
    seen: set[str] = set()
    out: list[list[str]] = []
    for group in groups:
        kept = []
        for tag in group:
            if tag not in seen and len(seen) < _MAX_ANY_SPELLINGS:
                seen.add(tag)
                kept.append(tag)
        if kept:
            out.append(kept)
    return out


def _any_tag_clause(group: list[str]) -> str:
    """The row holds at least one tag of ``group``; parenthesised when it is an OR."""
    any_of = " OR ".join(f"array_has(tags, {_sql_str(t)})" for t in group)
    return any_of if len(group) == 1 else f"({any_of})"


def _build_tag_clause(filters: dict[str, Any]) -> str:
    """Build a list-membership clause for tag filtering (Issue #67 / #79).

    #2058: when recall widened the filter, ``all`` ANDs one OR group per
    requested tag (the widening's own groups, #2071), mirroring
    ``db.qdrant._build_tag_filter_conditions``; ``any`` ORs the same groups
    (#2096), so the cap counts requested tags, not spellings. ``tag_groups``
    (``utils.tag_groups``) is one OR clause per group, ANDed.
    """
    tag_groups = tag_groups_of(filters)
    if tag_groups is not None:
        return "(" + " AND ".join(_any_tag_clause(group) for group in tag_groups) + ")"
    raw = filters.get("tags")
    if not isinstance(raw, list) or not raw:
        return ""
    strings = [t for t in raw if isinstance(t, str) and t]
    valid = strings[:_MAX_TAGS]
    if not valid:
        return ""
    mode = filters.get("tags_match", "any")
    if mode not in ("any", "all"):
        raise ValueError(f"Invalid tags_match value: {mode!r}. Must be 'any' or 'all'.")
    joiner = " AND " if mode == "all" else " OR "
    groups = widened_tag_groups(filters)
    if groups is not None:
        if mode == "any":
            groups = _distinct_any_groups(groups)
        # Each group parenthesised under 'any' too: the expression nests about
        # groups + spellings deep, not one OR chain of every spelling.
        return "(" + joiner.join(_any_tag_clause(group) for group in groups) + ")"
    clauses = [f"array_has(tags, {_sql_str(t)})" for t in valid]
    return "(" + joiner.join(clauses) + ")"


def _build_date_clauses(filters: dict[str, Any]) -> list[str]:
    """Build ISO-8601 string comparison clauses for date range filtering (#78)."""
    mapping = {
        "created_after": ("created_at", ">="),
        "created_before": ("created_at", "<="),
        "updated_after": ("updated_at", ">="),
        "updated_before": ("updated_at", "<="),
    }
    out: list[str] = []
    for key, (col, op) in mapping.items():
        value = filters.get(key)
        if value is None:
            continue
        # Normalize to canonical UTC '...Z' (validates the input, converts any
        # offset to UTC, and matches the to_utc_iso format stored in
        # created_at/updated_at) so the lexical string comparison orders
        # chronologically. The Qdrant path parses with the same helper.
        normalized = to_utc_iso(parse_datetime_filter(value, key).astimezone(UTC))
        out.append(f"{col} {op} {_sql_str(normalized)}")
    return out


ObservedBounds = tuple[str | None, str | None]


def extract_observed_bounds(filters: dict[str, Any] | None) -> ObservedBounds | None:
    """``filters.observed_after`` / ``observed_before`` for the LanceDB legs (#2330).

    Returns the two bounds in the column's 20-char UTC form (None for an
    absent one), or None when neither is given. A bad value raises (the
    ``extract_near_filter`` contract: fail closed, 4xx).
    """
    if not filters:
        return None
    after = filters.get("observed_after")
    before = filters.get("observed_before")
    if after is None and before is None:
        return None
    return (
        parse_observed_bound(after, "observed_after")[0] if after is not None else None,
        parse_observed_bound(before, "observed_before")[0] if before is not None else None,
    )


def filter_results_by_observed(
    results: list[dict[str, Any]], bounds: ObservedBounds
) -> list[dict[str, Any]]:
    """Post-hoc ``filters.observed_after/before`` for the LanceDB legs (#2330).

    LanceDB keeps the event time only in ``payload_json`` (no Arrow column),
    so the Qdrant ``observed_at`` range is enforced here: after inclusive,
    before exclusive, string comparison of the fixed-width UTC form. Rows
    without the payload never match (must semantics).
    """
    after, before = bounds
    kept: list[dict[str, Any]] = []
    for row in results:
        value = (row.get("payload") or {}).get("observed_at")
        if not isinstance(value, str):
            continue
        if after is not None and value < after:
            continue
        if before is not None and value >= before:
            continue
        kept.append(row)
    return kept


EventBounds = tuple[str | None, str | None]


def extract_event_bounds(filters: dict[str, Any] | None) -> EventBounds | None:
    """``filters.event_after`` / ``event_before`` for the LanceDB legs.

    Returns the two day bounds in the payload's 20-char UTC-midnight form
    (None for an absent one), or None when neither is given. A bad value
    raises (the ``extract_near_filter`` contract: fail closed, 4xx).
    """
    if not filters:
        return None
    after = filters.get("event_after")
    before = filters.get("event_before")
    if after is None and before is None:
        return None
    return (
        event_payload_value(parse_event_bound(after, "event_after")) if after is not None else None,
        event_payload_value(parse_event_bound(before, "event_before"))
        if before is not None
        else None,
    )


def filter_results_by_event(
    results: list[dict[str, Any]], bounds: EventBounds
) -> list[dict[str, Any]]:
    """Post-hoc ``filters.event_after/before`` for the LanceDB legs.

    The Qdrant overlap test (``event_end >= after AND event_start < before``)
    over the payload's day values, compared as the fixed-width UTC form. Rows
    without an event date never match (must semantics).
    """
    after, before = bounds
    kept: list[dict[str, Any]] = []
    for row in results:
        payload = row.get("payload") or {}
        start = payload.get("event_start")
        end = payload.get("event_end") or start
        if not isinstance(start, str) or not isinstance(end, str):
            continue
        if after is not None and end < after:
            continue
        if before is not None and start >= before:
            continue
        kept.append(row)
    return kept


def filter_results_by_near(
    results: list[dict[str, Any]], near: tuple[float, float, float]
) -> list[dict[str, Any]]:
    """Post-hoc ``filters.near`` for the LanceDB legs (#1332).

    LanceDB has no server-side geo filter, so — like the score_threshold
    parity contract (#1229) — the same circle Qdrant draws with
    ``geo_radius`` is enforced here over the payload's ``location`` field
    using the shared-sphere haversine. Rows without a complete location
    never match (must semantics).
    """
    lat, lon, radius_m = near
    kept: list[dict[str, Any]] = []
    for row in results:
        loc = (row.get("payload") or {}).get("location")
        if not isinstance(loc, dict):
            continue
        row_lat, row_lon = loc.get("lat"), loc.get("lon")
        if isinstance(row_lat, bool) or isinstance(row_lon, bool):
            # bool is an int — True/False must not read as (1.0, 0.0).
            continue
        if not isinstance(row_lat, int | float) or not isinstance(row_lon, int | float):
            continue
        if haversine_m(lat, lon, float(row_lat), float(row_lon)) <= radius_m:
            kept.append(row)
    return kept


def filter_results_by_within(
    results: list[dict[str, Any]], ring: list[tuple[float, float]]
) -> list[dict[str, Any]]:
    """Post-hoc ``filters.within`` for the LanceDB legs (#1335).

    Ray-casting point-in-polygon over the payload's ``location`` field —
    the same planar treatment as Qdrant's ``geo_polygon``. Rows without a
    complete numeric location never match (must semantics; bool rejected
    like filter_results_by_near).
    """
    kept: list[dict[str, Any]] = []
    for row in results:
        loc = (row.get("payload") or {}).get("location")
        if not isinstance(loc, dict):
            continue
        row_lat, row_lon = loc.get("lat"), loc.get("lon")
        if isinstance(row_lat, bool) or isinstance(row_lon, bool):
            continue
        if not isinstance(row_lat, int | float) or not isinstance(row_lon, int | float):
            continue
        if point_in_polygon(float(row_lat), float(row_lon), ring):
            kept.append(row)
    return kept


def filter_results_by_resource_scope(
    results: list[dict[str, Any]], resource_id: str
) -> list[dict[str, Any]]:
    """The public reads' resource scope, checked on the parsed payload.

    Keeps the rows whose payload's own ``resource_id`` key is ``resource_id``
    (the points ResourceIndexer writes for that resource), as Qdrant's
    ``resource_id`` condition does. The rule for the LanceDB legs: the SQL
    prefilter (:func:`_resource_scope_clause`) only narrows the search.
    """
    return [
        row
        for row in results
        if isinstance(row.get("payload"), dict) and row["payload"].get("resource_id") == resource_id
    ]


def _resource_scope_clause(filters: dict[str, Any]) -> str | None:
    """A ``payload_json`` prefilter for the public reads' resource scope, or ``None``.

    LanceDB keeps the payload as one JSON string. Every writer serializes it
    with ``json.dumps(payload, ensure_ascii=False)``, so a resource point's
    key reads ``"resource_id": "<slug>"`` in it. The ``LIKE`` keeps the
    search inside the store to rows holding that text: it never drops such a
    row, and what it lets through besides (``_`` matches any character, a
    nested key) the exact check on the parsed payload removes
    (:func:`filter_results_by_resource_scope`). Only a value of the slug
    pattern (``[a-z0-9_-]``) is prefiltered: it needs no escaping in JSON or
    in ``LIKE``. Any other value is checked on the parsed payload only, over
    a wider fetch.
    """
    resource_id = extract_resource_scope(filters)
    if resource_id is None or not is_valid_resource_id(resource_id):
        return None
    needle = f"%{json.dumps('resource_id')}: {json.dumps(resource_id)}%"
    return f"payload_json LIKE {_sql_str(needle)}"


def _scope_needs_overfetch(resource_id: str | None) -> bool:
    """Whether the resource scope is checked post-hoc only (no SQL prefilter)."""
    return resource_id is not None and not is_valid_resource_id(resource_id)


def build_lance_filter(
    workspace_id: str,
    context_id: str | list[str],
    user_id: str,
    is_shared_context: bool = False,
    filters: dict[str, Any] | None = None,
    owner_ids: Sequence[str] | None = None,
) -> str:
    """Build the LanceDB pre-filter SQL ``WHERE`` body (no ``WHERE`` keyword).

    Equivalent of db.qdrant._build_search_filter for the SQL-string backend.
    Always emits 3-level isolation (workspace + context + user, the last
    skipped for shared contexts), then optional scope/type/importance/tags/date.

    ``workspace_id`` and ``context_id`` are UUID-validated (they are always
    UUIDs). ``user_id`` is the OAuth2 ``sub`` (e.g. ``google-oauth2|123``) and
    is NOT a UUID — like the Qdrant path it is single-quote escaped via
    ``_sql_str``, not UUID-validated. Every embedded literal is escaped, so no
    value can break out of its string context.

    Args:
        workspace_id: Workspace UUID (isolation).
        context_id: Single context UUID or list of UUIDs (Issue #81).
        user_id: User OAuth2 sub (isolation; omitted for shared contexts).
        is_shared_context: If True, omit the user_id clause.
        filters: Optional scope/type/importance/tags/date metadata filters,
            and the public reads' resource scope (a ``payload_json`` prefilter).

    Returns:
        SQL ``WHERE`` body string (without the ``WHERE`` keyword).

    Raises:
        ValueError: If workspace_id/context_id is not a valid UUID, a
            metadata filter value is malformed (mirrors the Qdrant 4xx path),
            or ``filters`` carries the resource field filter (#3261).
    """
    # #3261: rows carry no ``metadata`` column here, so the public search's
    # field filter cannot be applied; refusing it keeps the search from
    # silently widening (the route answers filters_not_supported first).
    if isinstance(filters, dict) and RESOURCE_FIELDS_FILTER_KEY in filters:
        raise ValueError("Field filters are not supported by the LanceDB backend")
    _validate_uuid(workspace_id, "workspace_id")
    parts = [f"workspace_id = {_sql_str(workspace_id)}"]

    if isinstance(context_id, list):
        for cid in context_id:
            _validate_uuid(cid, "context_id")
        joined = ", ".join(_sql_str(c) for c in context_id)
        parts.append(f"context_id IN ({joined})")
    else:
        _validate_uuid(context_id, "context_id")
        parts.append(f"context_id = {_sql_str(context_id)}")

    if not is_shared_context:
        if owner_ids and set(owner_ids) != {user_id}:
            # #1784: the caller's own includes those of an account linked to it.
            joined = ", ".join(_sql_str(u) for u in sorted({user_id, *owner_ids}))
            parts.append(f"user_id IN ({joined})")
        else:
            parts.append(f"user_id = {_sql_str(user_id)}")

    if filters:
        if "scope" in filters:
            parts.append(f"scope = {_sql_str(filters['scope'])}")
        if "type" in filters:
            parts.append(f"type = {_sql_str(filters['type'])}")
        imp = filters.get("importance")
        if isinstance(imp, dict):
            # Mirror db.qdrant._build_importance_range_condition: reject an
            # inconsistent range up-front (4xx) instead of silently emitting an
            # unsatisfiable predicate that returns an empty set.
            if "gte" in imp and "lte" in imp and imp["gte"] > imp["lte"]:
                raise ValueError(f"gte ({imp['gte']}) cannot be greater than lte ({imp['lte']})")
            if "gt" in imp and "lt" in imp and imp["gt"] >= imp["lt"]:
                raise ValueError(f"gt ({imp['gt']}) must be less than lt ({imp['lt']})")
            for op, sql in (("gte", ">="), ("lte", "<="), ("gt", ">"), ("lt", "<")):
                if op in imp:
                    parts.append(f"importance {sql} {float(imp[op])}")
        tag_clause = _build_tag_clause(filters)
        if tag_clause:
            parts.append(tag_clause)
        parts.extend(_build_date_clauses(filters))
        scope_clause = _resource_scope_clause(filters)
        if scope_clause:
            parts.append(scope_clause)

    return " AND ".join(parts)


#: A word as this store's own full-text tokenizer cuts it: at punctuation too.
#: The previous form of a query's words (#3307) is added in these units, so
#: ``deploy_target`` adds nothing: whole, it would count ``deploy`` and
#: ``target`` twice.
_FTS_WORD = re.compile(r"[^\W_]+")


def _build_search_text(payload: dict[str, Any]) -> str:
    """Build the weighted, Sudachi-tokenized FTS text for a document."""
    chunks: list[str] = []
    for token_key, raw_key, repeat in _FIELD_REPEATS:
        tokens = payload.get(token_key) or tokenize_for_search(str(payload.get(raw_key, "") or ""))
        if not tokens:
            continue
        # Token fields are normally space-joined strings; coerce defensively so
        # a list-valued field can never raise TypeError in the join below.
        if not isinstance(tokens, str):
            tokens = " ".join(map(str, tokens)) if isinstance(tokens, list | tuple) else str(tokens)
        chunks.extend([tokens] * repeat)
    reading = payload.get("summary_reading") or ""
    if reading:
        chunks.append(str(reading))
    return " ".join(chunks)


# ---------------------------------------------------------------------------
# LanceDB-backed store
# ---------------------------------------------------------------------------
class LanceVectorStore:
    """In-process LanceDB implementation of the VectorStore Protocol (preview).

    LanceDB's Python client is synchronous; blocking calls are offloaded with
    :func:`asyncio.to_thread` so the async request path is never blocked (the
    accepted bridge for a sync third-party lib — distinct from the forbidden
    sync-SQLAlchemy-in-async pattern).
    """

    def __init__(self, db_path: str) -> None:
        self._db_path = db_path
        self._db: lancedb.DBConnection | None = None
        self._tables: dict[str, Any] = {}
        # Per-collection embedding dimension, used when a read/delete must open
        # a table that has to be created. Tracked per collection_name because
        # the default collection (512) and per-model variants (e.g.
        # _voyage_2_1024) have different dims. Set by ensure_collection() /
        # add_memory().
        self._dims: dict[str, int] = {}
        # Collections whose FTS + scalar indexes have been built this process.
        # Indexes are (re)built lazily after the first write, since an empty
        # table cannot be indexed on some LanceDB versions.
        self._indexed: set[str] = set()
        # Serializes lazy connect/table creation AND every write: _run closures
        # run in the asyncio.to_thread pool and LanceDB is not safe for
        # concurrent writers even in-process. RLock because the write path
        # re-enters via _open(). Reads (MVCC) do not take it.
        self._lock = threading.RLock()

    # -- connection / table helpers (run inside to_thread) ------------------
    def _connect(self) -> Any:
        with self._lock:
            if self._db is None:
                import lancedb

                self._db = lancedb.connect(self._db_path)
            return self._db

    @staticmethod
    def _schema(dim: int) -> Any:
        import pyarrow as pa

        return pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("vector", pa.list_(pa.float32(), dim)),
                pa.field("workspace_id", pa.string()),
                pa.field("context_id", pa.string()),
                pa.field("user_id", pa.string()),
                pa.field("scope", pa.string()),
                pa.field("type", pa.string()),
                pa.field("importance", pa.float32()),
                pa.field("tags", pa.list_(pa.string())),
                pa.field("created_at", pa.string()),
                pa.field("updated_at", pa.string()),
                pa.field("search_text", pa.string()),
                pa.field("payload_json", pa.string()),
            ]
        )

    def _open(self, collection_name: str, dim: int = 0) -> Any:
        """Open (creating if needed) a collection table, or return ``None``.

        ``dim`` is only consulted when the table must be created (write path —
        add_memory / ensure_collection pass a real dim). Read/delete callers
        pass ``0``: if the table does not exist yet they get ``None`` (an empty
        store ⇒ no rows / nothing to delete), never a zero-width vector column.
        Per-collection dims are tracked so a variant collection is created at
        its own dimension, not another collection's.
        """
        with self._lock:
            cached = self._tables.get(collection_name)
            if cached is not None:
                return cached
            db = self._connect()
            if collection_name in db.table_names():
                tbl = db.open_table(collection_name)
            else:
                effective_dim = dim or self._dims.get(collection_name, 0)
                if effective_dim <= 0:
                    # Read/delete on a not-yet-created collection → empty store.
                    return None
                tbl = db.create_table(collection_name, schema=self._schema(effective_dim))
            self._tables[collection_name] = tbl
            return tbl

    def _ensure_indexes(self, tbl: Any) -> None:
        """Best-effort (re)build of the scalar isolation + FTS indexes.

        Called from ensure_collection and lazily after the first write, because
        some LanceDB versions cannot build an index on an empty table. The table
        is fully queryable without them (full scan); once built, LanceDB folds
        later rows in, so building once per collection is sufficient.
        """
        for col in ("context_id", "workspace_id", "user_id"):
            try:
                tbl.create_scalar_index(col, replace=True)
            except Exception as e:  # noqa: BLE001 - best-effort preview index
                logger.debug("lance_scalar_index_deferred", column=col, error=str(e))
        try:
            tbl.create_fts_index("search_text", use_tantivy=False, replace=True)
        except Exception as e:  # noqa: BLE001 - FTS index needs rows on some versions
            logger.warning("lance_fts_index_deferred", error=str(e))

    # -- VectorStore Protocol ----------------------------------------------
    async def ensure_collection(
        self, embedding_dim: int = 512, collection_name: str = DEFAULT_COLLECTION
    ) -> None:
        if embedding_dim > 0:
            self._dims[collection_name] = embedding_dim

        def _run() -> None:
            with self._lock:
                tbl = self._open(collection_name, embedding_dim)
                self._ensure_indexes(tbl)
                self._indexed.add(collection_name)

        try:
            await asyncio.to_thread(_run)
            logger.info("lance_collection_ready", collection=collection_name, dim=embedding_dim)
        except Exception as e:
            raise QdrantError(f"Failed to ensure LanceDB collection: {e}") from e

    async def add_memory(
        self,
        user_id: str,
        memory_id: UUID,
        vector: list[float],
        payload: dict[str, Any],
        workspace_id: str,
        context_id: str,
        sparse_indices: list[int] | None = None,
        sparse_values: list[float] | None = None,
        collection_name: str = DEFAULT_COLLECTION,
    ) -> None:
        if not workspace_id or not context_id or not user_id:
            raise ValueError(
                "workspace_id, context_id, and user_id are required. "
                f"Got workspace_id={workspace_id}, context_id={context_id}, user_id={user_id}"
            )
        _validate_uuid(workspace_id, "workspace_id")
        _validate_uuid(context_id, "context_id")

        self._dims[collection_name] = len(vector)

        # Mirror the Qdrant writer: isolation keys live in the payload too.
        payload = {
            **payload,
            "workspace_id": workspace_id,
            "context_id": context_id,
            "user_id": user_id,
        }
        tags = payload.get("tags")
        importance = payload.get("importance")
        row = {
            "id": str(memory_id),
            "vector": [float(x) for x in vector],
            "workspace_id": workspace_id,
            "context_id": context_id,
            "user_id": user_id,
            "scope": str(payload.get("scope", "") or ""),
            "type": str(payload.get("type", "") or ""),
            "importance": float(importance) if importance is not None else 0.5,
            "tags": [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else [],
            "created_at": str(payload.get("created_at", "") or ""),
            "updated_at": str(payload.get("updated_at", "") or ""),
            "search_text": _build_search_text(payload),
            "payload_json": json.dumps(payload, ensure_ascii=False),
        }

        def _run() -> None:
            # Hold the lock across the write: LanceDB is not concurrent-writer
            # safe even in-process, and Sleep/embedding tasks issue overlapping
            # add_memory calls from separate to_thread workers.
            with self._lock:
                tbl = self._open(collection_name, len(vector))
                # Upsert by id so re-embeds (Sleep reindex) overwrite cleanly.
                (
                    tbl.merge_insert("id")
                    .when_matched_update_all()
                    .when_not_matched_insert_all()
                    .execute([row])
                )
                # Build indexes once the table has its first row (deferred from
                # ensure_collection on the empty table).
                if collection_name not in self._indexed:
                    self._ensure_indexes(tbl)
                    self._indexed.add(collection_name)

        try:
            await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to add memory to LanceDB: {e}") from e

    async def search_semantic(
        self,
        user_id: str,
        query_vector: list[float],
        workspace_id: str,
        context_id: str | list[str],
        limit: int = 10,
        filters: dict[str, Any] | None = None,
        is_shared_context: bool = False,
        collection_name: str = DEFAULT_COLLECTION,
        include_vectors: bool = False,
        owner_ids: Sequence[str] | None = None,
    ) -> list[dict]:
        if not workspace_id or not context_id or not user_id:
            raise ValueError(
                "Isolation requires workspace_id, context_id, and user_id. "
                f"Got workspace_id={workspace_id}, context_id={context_id}, user_id={user_id}"
            )
        where = build_lance_filter(
            workspace_id, context_id, user_id, is_shared_context, filters, owner_ids
        )
        # #1229: validated here (outside the QdrantError-wrapping try) so junk
        # user input maps to 4xx, not a bare TypeError at the comparison below.
        score_threshold = extract_score_threshold(filters)
        near = extract_near_filter(filters)
        within = extract_within_filter(filters)
        observed = extract_observed_bounds(filters)
        event = extract_event_bounds(filters)
        resource_scope = extract_resource_scope(filters)
        overfetch = bool(
            near or within or observed or event or _scope_needs_overfetch(resource_scope)
        )

        def _run() -> list[dict]:
            tbl = self._open(collection_name)
            if tbl is None:
                return []
            q = (
                tbl.search(query_vector, vector_column_name="vector")
                .metric("cosine")
                .where(where, prefilter=True)
            )
            # #1332: near is a hard spatial predicate applied post-hoc, so
            # draw from a wider similarity window than k — a plain top-k
            # fetch could contain only out-of-radius rows while in-radius
            # matches sit just below the cutoff (Qdrant prefilters
            # server-side and has no such gap). Overfetch narrows, but does
            # not close, that parity gap.
            fetch_limit = min(limit * _NEAR_OVERFETCH, _NEAR_FETCH_CAP) if overfetch else limit
            return q.limit(fetch_limit).to_list()

        try:
            rows = await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"LanceDB semantic search failed: {e}") from e

        results = [
            {
                "id": row["id"],
                # .metric("cosine") above makes _distance a cosine distance in
                # [0, 2], so 1 - _distance is cosine similarity (matches the
                # Qdrant Distance.COSINE scores). Missing _distance ranks last.
                "score": (
                    (1.0 - float(row["_distance"])) if row.get("_distance") is not None else 0.0
                ),
                "payload": json.loads(row["payload_json"]),
                "embedding": list(row.get("vector") or []) if include_vectors else [],
            }
            for row in rows
        ]
        # #1229: parity with the Qdrant path — LanceDB has no server-side
        # score_threshold, so enforce the same contract post-hoc.
        if score_threshold is not None:
            results = [r for r in results if r["score"] >= score_threshold]
        # #1332/#1335: parity with Qdrant's geo conditions — post-hoc over
        # the overfetched window, then truncate back to the caller's limit.
        if near is not None:
            results = filter_results_by_near(results, near)
        if within is not None:
            results = filter_results_by_within(results, within)
        # #2330: the event time, post-hoc like the geo conditions; the event's
        # own days the same way.
        if observed is not None:
            results = filter_results_by_observed(results, observed)
        if event is not None:
            results = filter_results_by_event(results, event)
        # The public reads' resource scope: exact, after the SQL prefilter.
        if resource_scope is not None:
            results = filter_results_by_resource_scope(results, resource_scope)
        if overfetch:
            results = results[:limit]
        return results

    async def search_fulltext(
        self,
        user_id: str,
        query: str,
        workspace_id: str,
        context_id: str | list[str],
        limit: int = 10,
        filters: dict[str, Any] | None = None,
        is_shared_context: bool = False,
        collection_name: str = DEFAULT_COLLECTION,
        owner_ids: Sequence[str] | None = None,
    ) -> list[dict]:
        if not workspace_id or not context_id or not user_id:
            raise ValueError(
                "Isolation requires workspace_id, context_id, and user_id. "
                f"Got workspace_id={workspace_id}, context_id={context_id}, user_id={user_id}"
            )
        where = build_lance_filter(
            workspace_id, context_id, user_id, is_shared_context, filters, owner_ids
        )
        near = extract_near_filter(filters)
        within = extract_within_filter(filters)
        observed = extract_observed_bounds(filters)
        event = extract_event_bounds(filters)
        resource_scope = extract_resource_scope(filters)
        overfetch = bool(
            near or within or observed or event or _scope_needs_overfetch(resource_scope)
        )

        # Shared expanded-query pipeline (the one db.qdrant.search_memories_fulltext
        # uses) so both backends tokenize the same.
        expanded = build_fulltext_query(query, surface_word=_FTS_WORD).strip()
        if not expanded:
            logger.debug("lance_bm25_query_empty_after_tokenization", query=query[:50])
            return []

        def _run() -> list[dict]:
            tbl = self._open(collection_name)
            if tbl is None:
                return []
            q = tbl.search(expanded, query_type="fts").where(where, prefilter=True)
            # #1332/#1335: widen the BM25 window when a hard geo predicate
            # will post-filter it (see search_semantic).
            fetch_limit = min(limit * _NEAR_OVERFETCH, _NEAR_FETCH_CAP) if overfetch else limit
            return q.limit(fetch_limit).to_list()

        try:
            rows = await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"LanceDB BM25 search failed: {e}") from e

        results = [
            {
                "id": row["id"],
                "score": float(row.get("_score", row.get("score", 0.0)) or 0.0),
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]
        # #1332/#1335: parity with Qdrant's geo conditions — post-hoc over
        # the overfetched window, then truncate back to the caller's limit.
        if near is not None:
            results = filter_results_by_near(results, near)
        if within is not None:
            results = filter_results_by_within(results, within)
        # #2330: the event time, post-hoc like the geo conditions; the event's
        # own days the same way.
        if observed is not None:
            results = filter_results_by_observed(results, observed)
        if event is not None:
            results = filter_results_by_event(results, event)
        # The public reads' resource scope: exact, after the SQL prefilter.
        if resource_scope is not None:
            results = filter_results_by_resource_scope(results, resource_scope)
        if overfetch:
            results = results[:limit]
        return results

    async def update_payload(
        self,
        memory_id: UUID,
        payload_updates: dict[str, Any],
        collection_name: str = DEFAULT_COLLECTION,
        delete_keys: list[str] | None = None,
    ) -> None:
        # Columns that build_lance_filter reads directly (not from payload_json):
        # a payload update that changes one must change the column too, or
        # recall keeps filtering on the stale value. #1783 added user_id —
        # transfer_context_creator re-points it when a context changes hands.
        mirror_cols = (
            "user_id",
            "scope",
            "type",
            "importance",
            "tags",
            "created_at",
            "updated_at",
        )
        where = f"id = {_sql_str(str(memory_id))}"

        def _run() -> None:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return
                # Read only the payload blob (NOT the vector), then write the
                # changed columns back in place with tbl.update(). update() (vs
                # a full-row merge_insert) guarantees the dense embedding is
                # never dropped even if the read projection omits the vector.
                existing = tbl.search().where(where).select(["payload_json"]).limit(1).to_list()
                if not existing:
                    return
                payload = json.loads(existing[0]["payload_json"])
                payload.update(payload_updates)
                # #1332: mirror Qdrant's delete_payload — a removed key (e.g.
                # ``location`` after a details write dropped it) must leave
                # the blob, not linger as a stale match for filters.near.
                for key in delete_keys or ():
                    payload.pop(key, None)
                values: dict[str, Any] = {
                    "payload_json": json.dumps(payload, ensure_ascii=False),
                    "search_text": _build_search_text(payload),
                }
                for col in mirror_cols:
                    if col in payload_updates:
                        values[col] = payload_updates[col]
                tbl.update(where=where, values=values)

        try:
            await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to update memory payload in LanceDB: {e}") from e

    async def delete_memory(
        self,
        user_id: str,
        memory_id: UUID,
        collection_name: str = DEFAULT_COLLECTION,
    ) -> None:
        def _run() -> None:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return
                tbl.delete(f"id = {_sql_str(str(memory_id))}")

        try:
            await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to delete memory from LanceDB: {e}") from e

    async def delete_points(self, point_ids: list[str], collection_name: str) -> None:
        """Delete many rows by id, a chunk per statement (#1798).

        One ``tbl.delete`` per id writes one table version per id; the orphan
        sweep can hand over thousands.
        """

        def _run() -> None:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return
                for start in range(0, len(point_ids), 500):
                    chunk = point_ids[start : start + 500]
                    tbl.delete(f"id IN ({', '.join(_sql_str(pid) for pid in chunk)})")

        try:
            await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to delete points from LanceDB: {e}") from e

    def _collection_names(self) -> list[str]:
        """All kagura_memories* tables in the store (per-model variants included)."""
        with self._lock:
            db = self._connect()
            return [name for name in db.table_names() if name.startswith(DEFAULT_COLLECTION)]

    async def list_collections(self) -> list[str]:
        """Every kagura_memories* table (#1798)."""
        try:
            return sorted(await asyncio.to_thread(self._collection_names))
        except Exception as e:
            raise QdrantError(f"Failed to list LanceDB collections: {e}") from e

    async def list_point_refs(self, collection_name: str) -> list[tuple[str, str | None]]:
        """``(point id, context_id)`` for every row of a collection (#1798).

        The orphan sweep's read: ids only, never the vector or the payload.
        A Lite store is small enough to list in one read.
        """

        def _run() -> list[tuple[str, str | None]]:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return []
                total = tbl.count_rows()
                if not total:
                    return []
                rows = tbl.search().select(["id", "context_id"]).limit(total).to_list()
            return [(row["id"], row.get("context_id")) for row in rows]

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to list LanceDB points: {e}") from e

    async def retrieve_dense_vectors(
        self, collection_name: str, point_ids: Sequence[str]
    ) -> dict[str, list[float]]:
        """The stored vector of each row, a chunk of ids per read (#2520).

        Same contract as ``db.qdrant.retrieve_dense_vectors``: a row that does
        not exist or has no vector is absent; no ids read nothing.
        """
        ids = [str(pid) for pid in point_ids]
        if not ids:
            return {}

        def _run() -> dict[str, list[float]]:
            out: dict[str, list[float]] = {}
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return out
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    rows = (
                        tbl.search()
                        .where(f"id IN ({', '.join(_sql_str(pid) for pid in chunk)})")
                        .select(["id", "vector"])
                        .limit(len(chunk))
                        .to_list()
                    )
                    for row in rows:
                        vector = row.get("vector")
                        if vector is not None and len(vector):
                            out[str(row["id"])] = [float(x) for x in vector]
            return out

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to read vectors from LanceDB: {e}") from e

    async def retrieve_payloads(
        self, collection_name: str, point_ids: Sequence[str]
    ) -> dict[str, dict[str, Any]]:
        """The stored payload of each row, a chunk of ids per read (#2986).

        The keyword rebuild compares a point's token fields before it rewrites
        them. A row that does not exist is absent; no ids read nothing.
        """
        ids = [str(pid) for pid in point_ids]
        if not ids:
            return {}

        def _run() -> dict[str, dict[str, Any]]:
            out: dict[str, dict[str, Any]] = {}
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return out
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    rows = (
                        tbl.search()
                        .where(f"id IN ({', '.join(_sql_str(pid) for pid in chunk)})")
                        .select(["id", "payload_json"])
                        .limit(len(chunk))
                        .to_list()
                    )
                    for row in rows:
                        out[str(row["id"])] = json.loads(row["payload_json"] or "{}")
            return out

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to read payloads from LanceDB: {e}") from e

    async def retrieve_point_contexts(
        self, collection_name: str, point_ids: Sequence[str]
    ) -> dict[str, str | None] | None:
        """``{id: context_id}`` of the rows that exist, a chunk of ids per read (#3317).

        ``None`` when the table does not exist (the read does not create it).

        The table handle is brought to the latest version first: an open handle
        keeps reading the version it was opened at, so a command running next
        to the API would take a point the API wrote meanwhile for a missing one.
        """
        ids = [str(pid) for pid in point_ids]
        if not ids:
            return {}

        def _run() -> dict[str, str | None] | None:
            out: dict[str, str | None] = {}
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return None
                tbl.checkout_latest()
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    rows = (
                        tbl.search()
                        .where(f"id IN ({', '.join(_sql_str(pid) for pid in chunk)})")
                        .select(["id", "context_id"])
                        .limit(len(chunk))
                        .to_list()
                    )
                    for row in rows:
                        out[str(row["id"])] = row.get("context_id") or None
            return out

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to look up LanceDB points: {e}") from e

    async def has_context_points(self, collection_name: str, context_id: str) -> bool:
        """Whether the collection holds a row of the context (#3317)."""

        def _run() -> bool:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return False
                tbl.checkout_latest()
                return bool(tbl.count_rows(f"context_id = {_sql_str(context_id)}"))

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to look up LanceDB context points: {e}") from e

    async def erasure_point_identities(
        self, collection: str
    ) -> list[tuple[str, str, str | None, datetime | None]]:
        def run() -> list[tuple[str, str, str | None, datetime | None]]:
            with self._lock:
                table = self._open(collection)
                if table is None:
                    return []
                count = table.count_rows()
                if not count:
                    return []
                rows = table.search().select(["id", "user_id", "created_at"]).limit(count).to_list()
                from db.qdrant import payload_datetime

                return [
                    (row["id"], row["user_id"], None, payload_datetime(row.get("created_at")))
                    for row in rows
                ]

        return await asyncio.to_thread(run)

    async def erasure_scope_points(
        self, collection: str, point_ids: list[str]
    ) -> list[tuple[str, str]]:
        def run() -> list[tuple[str, str]]:
            with self._lock:
                table = self._open(collection)
                if table is None:
                    return []
                where = f"id IN ({', '.join(_sql_str(pid) for pid in point_ids)})"
                rows = (
                    table.search()
                    .where(where)
                    .select(["id", "user_id"])
                    .limit(len(point_ids))
                    .to_list()
                )
                return [(row["id"], row["user_id"]) for row in rows]

        return await asyncio.to_thread(run)

    async def erase_point_author(
        self,
        collection: str,
        point_id: str,
        expected_author: str,
        *,
        replacement: str | None = None,
    ) -> None:
        def run() -> None:
            with self._lock:
                table = self._open(collection)
                if table is None:
                    return
                where = f"id = {_sql_str(point_id)} AND user_id = {_sql_str(expected_author)}"
                if replacement is None:
                    table.delete(where)
                else:
                    rows = table.search().where(where).select(["payload_json"]).limit(1).to_list()
                    if rows:
                        payload = json.loads(rows[0]["payload_json"])
                        payload["user_id"] = replacement
                        table.update(
                            where=where,
                            values={
                                "user_id": replacement,
                                "payload_json": json.dumps(payload, ensure_ascii=False),
                            },
                        )

        await asyncio.to_thread(run)

    async def delete_user_points(
        self, user_id: str, *, protected_point_ids: list[str] | None = None
    ) -> dict[str, int]:
        """Hard-delete every point authored by ``user_id`` across collections.

        GDPR erasure path (#1336): closes the documented preview gap where
        ``delete_user_points`` raised NotImplementedError on this backend and
        erased users' vectors stayed at rest. ``user_id`` is an OAuth2 sub
        (not a UUID) — quote-escaped like every literal in this module.
        """
        where = f"user_id = {_sql_str(user_id)}"
        if protected_point_ids:
            where += f" AND id NOT IN ({', '.join(_sql_str(pid) for pid in protected_point_ids)})"

        def _run() -> dict[str, int]:
            deleted: dict[str, int] = {}
            with self._lock:
                for name in self._collection_names():
                    tbl = self._open(name)
                    if tbl is None:
                        continue
                    count = tbl.count_rows(filter=where)
                    if count:
                        tbl.delete(where)
                    deleted[name] = int(count)
            return deleted

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to delete user points from LanceDB: {e}") from e

    async def delete_context_points(
        self,
        workspace_id: str,
        context_id: str,
        collection_name: str = DEFAULT_COLLECTION,
    ) -> int:
        _validate_uuid(workspace_id, "workspace_id")
        _validate_uuid(context_id, "context_id")
        where = f"workspace_id = {_sql_str(workspace_id)} AND context_id = {_sql_str(context_id)}"

        def _run() -> int:
            with self._lock:
                tbl = self._open(collection_name)
                if tbl is None:
                    return 0
                count = tbl.count_rows(filter=where)
                tbl.delete(where)
                return int(count)

        try:
            return await asyncio.to_thread(_run)
        except Exception as e:
            raise QdrantError(f"Failed to delete context points from LanceDB: {e}") from e
