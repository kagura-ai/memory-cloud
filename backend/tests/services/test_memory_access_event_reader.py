"""The access-event reader's pure parts (#3165): window, cursor, fields, metadata.

The queries against PostgreSQL are in
``tests/integration/test_access_events_reader_db.py``.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import memory_access_event_reader as reader
from services.memory_access_event_reader import (
    MAX_WINDOW,
    MemoryPlace,
    Viewer,
    decode_cursor,
    encode_cursor,
    item_of,
    listed_id_kept,
    metadata_of,
    resolve_window,
    user_filter_hash,
)
from utils.exceptions import ValidationError

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)


# --- window ----------------------------------------------------------------------------


def test_the_default_window_is_seven_days_up_to_now() -> None:
    assert resolve_window(None, None, now=NOW) == (NOW - timedelta(days=7), NOW)


def test_since_defaults_to_seven_days_before_until() -> None:
    until = datetime(2026, 11, 1, tzinfo=UTC)
    assert resolve_window(None, until, now=NOW) == (until - timedelta(days=7), until)


def test_times_in_another_zone_are_answered_in_utc() -> None:
    jst = timezone(timedelta(hours=9))
    since = datetime(2026, 12, 15, 9, 0, tzinfo=jst)
    start, end = resolve_window(since, None, now=NOW)
    assert start == datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    assert start.utcoffset() == timedelta(0)
    assert end == NOW


@pytest.mark.parametrize("field", ["since", "until"])
def test_a_time_without_a_zone_is_refused(field: str) -> None:
    naive = datetime(2026, 12, 14, 12, 0)
    with pytest.raises(ValidationError) as caught:
        resolve_window(**{"since": None, "until": None, field: naive}, now=NOW)
    assert caught.value.status_code == 422
    assert caught.value.details["field"] == field


def test_an_until_in_the_first_week_of_year_one_is_a_422_not_an_overflow() -> None:
    """The default ``since`` (``until`` minus seven days) would fall before year 1."""
    with pytest.raises(ValidationError) as caught:
        resolve_window(None, datetime(1, 1, 3, tzinfo=UTC), now=NOW)
    assert caught.value.status_code == 422
    assert caught.value.details["field"] == "until"


def test_a_since_whose_utc_is_before_year_one_is_a_422_not_an_overflow() -> None:
    since = datetime(1, 1, 1, 1, 0, tzinfo=timezone(timedelta(hours=9)))
    with pytest.raises(ValidationError) as caught:
        resolve_window(since, NOW, now=NOW)
    assert caught.value.details["field"] == "since"


def test_since_after_until_is_refused() -> None:
    with pytest.raises(ValidationError):
        resolve_window(NOW, NOW - timedelta(seconds=1), now=NOW)


def test_a_span_of_31_days_is_accepted_and_one_second_more_refused() -> None:
    assert resolve_window(NOW - MAX_WINDOW, NOW, now=NOW) == (NOW - MAX_WINDOW, NOW)
    with pytest.raises(ValidationError) as caught:
        resolve_window(NOW - MAX_WINDOW - timedelta(seconds=1), NOW, now=NOW)
    assert "31 days" in caught.value.message


def test_a_since_alone_older_than_31_days_is_refused() -> None:
    with pytest.raises(ValidationError):
        resolve_window(NOW - timedelta(days=40), None, now=NOW)


# --- cursor ----------------------------------------------------------------------------


def test_the_cursor_round_trips_to_naive_utc() -> None:
    at = datetime(2026, 12, 15, 3, 4, 5, 678901)
    value = encode_cursor(at, 42)
    assert decode_cursor(value) == (at, 42)
    # The time is carried as UTC with Z.
    payload = json.loads(base64.urlsafe_b64decode(value))
    assert payload == ["2026-12-15T03:04:05.678901Z", 42]


def _cursor(payload: object) -> str:
    return base64.urlsafe_b64encode(json.dumps(payload).encode()).decode()


@pytest.mark.parametrize(
    "value",
    [
        "not base64 !",
        _cursor({"at": "x"}),
        _cursor(["2026-12-15T00:00:00Z"]),
        _cursor(["2026-12-15T00:00:00Z", "42"]),
        _cursor(["2026-12-15T00:00:00Z", True]),
        _cursor(["2026-12-15T00:00:00Z", 0]),
        _cursor(["2026-12-15T00:00:00Z", 2**63]),
        _cursor(["2026-12-15T00:00:00", 42]),  # no zone
        _cursor(["yesterday", 42]),
        "A" * 513,
    ],
)
def test_a_cursor_this_module_did_not_write_is_a_422(value: str) -> None:
    with pytest.raises(ValidationError) as caught:
        decode_cursor(value)
    assert caught.value.details["field"] == "cursor"


def test_a_cursor_in_another_zone_is_converted_to_naive_utc() -> None:
    assert decode_cursor(_cursor(["2026-12-15T09:00:00+09:00", 7])) == (
        datetime(2026, 12, 15, 0, 0),
        7,
    )


# --- metadata --------------------------------------------------------------------------

MEMORY = str(uuid.uuid4())
CONTEXT = str(uuid.uuid4())


def test_a_workspace_reader_gets_no_requested_ids() -> None:
    stored = {"requested_context_id": CONTEXT, "requested_memory_id": MEMORY, "access": "read"}
    assert metadata_of(stored, viewer_kind="workspace_admin", has_context=False) == {
        "access": "read"
    }


def test_the_system_admin_gets_the_requested_context_when_no_memory_was_named() -> None:
    stored = {"requested_context_id": CONTEXT, "access": "write"}
    assert metadata_of(stored, viewer_kind="system_admin", has_context=False) == stored


def test_a_legacy_agent_row_drops_the_context_beside_the_memory() -> None:
    """Rows before #3165 stored the memory's real context: never answered."""
    stored = {"requested_context_id": CONTEXT, "requested_memory_id": MEMORY, "access": "read"}
    assert metadata_of(stored, viewer_kind="system_admin", has_context=False) == {
        "requested_memory_id": MEMORY,
        "access": "read",
    }


def test_unknown_keys_and_wrong_shapes_are_dropped() -> None:
    stored = {
        "access": "read",
        "lane": {"nested": 1},
        "content_count": 2,
        "content_memory_ids": [MEMORY, 3],
        "memory_ids": [MEMORY],
        "would_deny_count": 4,
        "query": "secret words",
        "redacted": "erased_subject",
    }
    # The export's kinds (``MAE_METADATA_KEYS``): a list keeps its strings.
    assert metadata_of(stored, viewer_kind="system_admin", has_context=True) == {
        "access": "read",
        "content_count": 2,
        "content_memory_ids": [MEMORY],
        "memory_ids": [MEMORY],
        "would_deny_count": 4,
        "redacted": "erased_subject",
    }


@pytest.mark.parametrize("kind", ["system_admin", "workspace_admin"])
@pytest.mark.parametrize("has_context", [True, False])
def test_the_erasure_marker_is_answered(kind: str, has_context: bool) -> None:
    """An erased subject's rows say so (``account_erasure_service``)."""
    stored = {"redacted": "erased_subject"}
    assert metadata_of(stored, viewer_kind=kind, has_context=has_context) == stored  # type: ignore[arg-type]


def test_a_value_of_the_wrong_kind_is_left_out() -> None:
    stored = {"content_count": True, "access": "Not An Enum!", "rollback_id": "a b"}
    assert metadata_of(stored, viewer_kind="system_admin", has_context=True) is None


def test_id_lists_of_a_row_without_a_context_are_not_answered_to_a_workspace() -> None:
    stored = {"memory_ids": [MEMORY], "content_memory_ids": [MEMORY], "filter_kind": "row"}
    assert metadata_of(
        stored, viewer_kind="workspace_admin", has_context=False, memory_id_kept=lambda _: True
    ) == {"filter_kind": "row"}
    assert (
        metadata_of(
            stored, viewer_kind="workspace_admin", has_context=True, memory_id_kept=lambda _: True
        )
        == stored
    )
    assert metadata_of(stored, viewer_kind="system_admin", has_context=False) == stored


def test_a_workspace_reader_gets_only_the_ids_the_rule_keeps() -> None:
    """Each listed id passes ``memory_id_kept``; a list left empty is left
    out. Without the rule the workspace route answers no list at all."""
    other = str(uuid.uuid4())
    stored = {"content_memory_ids": [MEMORY, other], "memory_ids": [other], "content_count": 2}
    assert metadata_of(
        stored,
        viewer_kind="workspace_admin",
        has_context=True,
        memory_id_kept=lambda memory_id: memory_id == MEMORY,
    ) == {"content_memory_ids": [MEMORY], "content_count": 2}
    assert metadata_of(stored, viewer_kind="workspace_admin", has_context=True) == {
        "content_count": 2
    }
    # The system admin: every id, whatever the rule.
    assert (
        metadata_of(
            stored,
            viewer_kind="system_admin",
            has_context=True,
            memory_id_kept=lambda _: False,
        )
        == stored
    )


ROW_CONTEXT = uuid.uuid4()
OTHER_CONTEXT = uuid.uuid4()


@pytest.mark.parametrize(
    ("place", "operation", "kept"),
    [
        # The memory is in the row's own context: the row is visible, so is the id.
        (MemoryPlace(context_id=ROW_CONTEXT, visible=False), "recall", True),
        # Another context the reader sees now (a cross-context recall's shared secondary).
        (MemoryPlace(context_id=OTHER_CONTEXT, visible=True), "recall", True),
        # Another context the reader does not see now (turned private, moved, another
        # workspace): left out, on any operation.
        (MemoryPlace(context_id=OTHER_CONTEXT, visible=False), "recall", False),
        (MemoryPlace(context_id=OTHER_CONTEXT, visible=False), "forget", False),
        (MemoryPlace(context_id=None, visible=False), "forget", False),
        # No memory row: a recall row may span contexts, so its context cannot
        # be established; every other writer lists ids of the row's context only.
        (None, "recall", False),
        (None, "forget", True),
        (None, "update", True),
    ],
)
def test_a_listed_id_is_kept_when_its_context_is_visible(
    place: MemoryPlace | None, operation: str, kept: bool
) -> None:
    places = {MEMORY: place} if place is not None else {}
    assert (
        listed_id_kept(MEMORY, event_context_id=ROW_CONTEXT, operation=operation, places=places)
        is kept
    )


def test_a_listed_id_is_matched_in_any_spelling() -> None:
    places = {MEMORY: MemoryPlace(context_id=OTHER_CONTEXT, visible=False)}
    assert not listed_id_kept(
        MEMORY.upper(), event_context_id=ROW_CONTEXT, operation="forget", places=places
    )
    # Not a UUID: no memory row can have it.
    assert not listed_id_kept(
        "not-a-uuid", event_context_id=ROW_CONTEXT, operation="recall", places=places
    )


@pytest.mark.parametrize("stored", [None, [], "text", 3])
def test_metadata_that_is_not_an_object_is_null(stored: object) -> None:
    assert metadata_of(stored, viewer_kind="system_admin", has_context=True) is None


def test_every_answered_key_is_listed_and_no_key_names_content() -> None:
    keys = reader.SYSTEM_ADMIN_METADATA_KEYS
    assert reader.METADATA_KEYS < keys
    assert keys - reader.METADATA_KEYS == {"requested_context_id", "requested_memory_id"}
    for forbidden in ("query", "query_hash", "content", "summary", "email", "name", "q"):
        assert forbidden not in keys


# --- item ------------------------------------------------------------------------------


def _event(**overrides: object) -> SimpleNamespace:
    values: dict[str, object] = {
        "id": 1,
        "occurred_at": datetime(2026, 12, 15, 1, 2, 3),
        "workspace_id": uuid.uuid4(),
        "context_id": uuid.uuid4(),
        "memory_id": None,
        "user_id": "user-1",
        "principal_type": "session",
        "credential_id": None,
        "client_id": None,
        "api_key_prefix": None,
        "agent_id": None,
        "auth_session_ref": "a" * 32,
        "session_id": None,
        "run_id": None,
        "trace_id": None,
        "surface": "rest",
        "operation": "recall",
        "outcome": "success",
        "policy_decision": None,
        "result_count": 3,
        "latency_ms": 12,
        "query_hash": "f" * 64,
        "event_metadata": {"lane": "x"},
    }
    values.update(overrides)
    return SimpleNamespace(**values)


@pytest.mark.parametrize("kind", ["system_admin", "workspace_admin"])
def test_an_item_never_answers_the_query_hash(kind: str) -> None:
    item = item_of(_event(), viewer_kind=kind)  # type: ignore[arg-type]
    assert "query_hash" not in item
    assert "f" * 64 not in json.dumps(item, default=str)
    assert item["has_query"] is True
    assert item_of(_event(query_hash=None), viewer_kind=kind)["has_query"] is False  # type: ignore[arg-type]


def test_the_item_fields_are_the_designed_ones() -> None:
    assert set(item_of(_event(), viewer_kind="system_admin")) == {
        "id",
        "occurred_at",
        "workspace_id",
        "context_id",
        "memory_id",
        "user_id",
        "principal_type",
        "credential_id",
        "client_id",
        "api_key_prefix",
        "agent_id",
        "trace_id",
        "surface",
        "operation",
        "outcome",
        "policy_decision",
        "result_count",
        "latency_ms",
        "has_query",
        "metadata",
    }


@pytest.mark.parametrize("kind", ["system_admin", "workspace_admin"])
def test_an_item_answers_no_session_link(kind: str) -> None:
    """As the export (``ACCESS_EVENT_COLUMNS_LEFT_OUT``): ``auth_session_ref``
    joins one person's rows and erasure cannot reach a copy; ``session_id`` and
    ``run_id`` are client-supplied tokens."""
    item = item_of(
        _event(auth_session_ref="a" * 32, session_id="sess-token", run_id="run-token"),
        viewer_kind=kind,  # type: ignore[arg-type]
    )
    for column in ("auth_session_ref", "session_id", "run_id"):
        assert column not in item
    text = json.dumps(item, default=str)
    for value in ("a" * 32, "sess-token", "run-token"):
        assert value not in text


def test_the_reader_answers_no_column_the_export_leaves_out() -> None:
    from services.audit_envelope import ACCESS_EVENT_COLUMNS_LEFT_OUT

    answered = set(item_of(_event(), viewer_kind="system_admin"))
    assert not answered & ACCESS_EVENT_COLUMNS_LEFT_OUT


def test_the_reader_and_the_export_answer_the_same_metadata_keys() -> None:
    """One list: ``MAE_METADATA_KEYS`` (the writers' keys, as the export
    carries them); the workspace route without the requested ids."""
    from models.memory_access_event import MAE_METADATA_KEYS

    assert reader.SYSTEM_ADMIN_METADATA_KEYS == frozenset(MAE_METADATA_KEYS)
    assert reader.METADATA_KEYS == frozenset(MAE_METADATA_KEYS) - reader.REQUESTED_KEYS
    assert reader.MEMORY_ID_LIST_KEYS == {
        key for key, kind in MAE_METADATA_KEYS.items() if kind == "id_list"
    }


def test_a_workspace_viewer_needs_its_workspace() -> None:
    with pytest.raises(ValueError):
        Viewer(kind="workspace_admin", user_id="u")
    Viewer(kind="system_admin", user_id="u")


# --- the audit row's user filter -------------------------------------------------------


def test_the_user_filter_hash_is_keyed_and_short(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(audit_hmac_key="k1")
    monkeypatch.setattr(reader, "get_settings", lambda: settings)
    first = user_filter_hash("email:abc")
    assert len(first) == 32
    assert "abc" not in first
    settings.audit_hmac_key = "k2"
    assert user_filter_hash("email:abc") != first


@pytest.mark.asyncio
async def test_a_limit_outside_1_to_100_is_refused_before_any_statement() -> None:
    class NoDb:
        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"db.{name} used")

    for limit in (0, 101):
        with pytest.raises(ValidationError):
            await reader.read_access_events(
                NoDb(),  # type: ignore[arg-type]
                viewer=Viewer(kind="system_admin", user_id="u"),
                filters=reader.AccessEventFilters(),
                limit=limit,
            )
