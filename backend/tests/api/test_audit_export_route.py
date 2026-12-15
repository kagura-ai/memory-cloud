"""``GET /api/v1/audit/export`` (#3166): who may export, and the stream's shape.

The export service is replaced by a stand-in (no database): this file pins the
auth matrix of ``require_audit_export_principal`` in every ``SYSTEM_ADMIN_MODE``
(decision D-E: the audit reader token works in ``off`` too; with no token set
``off`` answers 404 before any credential is read), the read row's actor and
``via``, the empty window, the fail-closed read row, the error line and the
concurrency limit. ``test_audit_export_route_db.py`` runs it against Postgres.
"""

from __future__ import annotations

import json
import secrets
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import OperationalError

from api.main import app
from api.routes import audit_export as route
from auth.audit_reader import verify_audit_reader_credential
from auth.dependencies import get_current_user_optional
from config.settings import get_settings
from db.base import get_db
from services import audit_export

URL = "/api/v1/audit/export"
FROM = "2026-11-01T00:00:00Z"
TO = "2026-11-02T00:00:00Z"
QUERY = {"trail": "audit_logs", "from": FROM, "to": TO}
ADMIN_SESSION = {"user_id": "1001", "email": "admin@example.com", "role": "admin"}
USER_SESSION = {"user_id": "1002", "email": "user@example.com", "role": "user"}
OPERATOR = "ops@example.com"
API_KEY = "kagura_" + "a" * 40
EVENT = {"type": "event", "cursor": "c1", "schema": "kagura-audit-event/1", "id": "1"}


class FakeService:
    """Stands in for ``services.audit_export``'s database calls."""

    def __init__(self) -> None:
        self.rows = True
        self.reads: list[dict[str, Any]] = []
        self.opened = 0
        self.store_error: Exception | None = None
        self.stream_error: Exception | None = None

    async def open_window(self, trail, start, end, *, workspace_id=None, categories=None):
        self.opened += 1
        audit_export.validate_request(
            trail, start, end, workspace_id=workspace_id, categories=categories
        )
        return audit_export.ExportWindow(
            trail=trail,
            start=start.astimezone(UTC),
            end=end.astimezone(UTC),
            workspace_id=workspace_id,
            categories=frozenset(categories) if categories is not None else None,
        )

    async def has_rows(self, window, *, after=None):
        return self.rows

    async def store_export_read(self, window, **values):
        if self.store_error is not None:
            raise self.store_error
        self.reads.append({"window": window, **values})

    async def export_batches(self, window, *, after=None, max_rows, include_query_hash):
        assert include_query_hash is True
        assert self.reads, "the read row is stored before the first line"
        yield [dict(EVENT)]
        if self.stream_error is not None:
            raise self.stream_error

    async def end_line(self, window, *, rows, last_cursor, max_rows):
        return {
            "type": "end",
            "window_end": window.end.isoformat().replace("+00:00", "Z"),
            "next_cursor": None,
            "complete": True,
            "rows": rows,
        }


@pytest.fixture
def service(monkeypatch) -> FakeService:
    fake = FakeService()
    for name in ("open_window", "has_rows", "store_export_read", "export_batches", "end_line"):
        monkeypatch.setattr(audit_export, name, getattr(fake, name))
    return fake


@pytest.fixture
def settings_for(monkeypatch):
    def _apply(mode: str, **values: str) -> None:
        settings = get_settings()
        monkeypatch.setattr(settings, "system_admin_mode", mode)
        defaults = {
            "system_admin_service_token": "",
            "system_admin_service_token_previous": "",
            "system_admin_service_allowed_cidrs": "",
            "audit_reader_token": "",
            "audit_reader_token_previous": "",
            "audit_reader_allowed_cidrs": "",
        }
        defaults.update(values)
        for field, value in defaults.items():
            monkeypatch.setattr(settings, field, value)

    return _apply


@pytest.fixture
def client():
    async def _no_db():
        raise AssertionError("the export opens its own short sessions, never get_db")
        yield  # pragma: no cover

    app.dependency_overrides[get_db] = _no_db
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()
    assert route._slots.used == 0, "every export gives its slot back"


def _as(principal: dict | None) -> None:
    if principal is None:
        app.dependency_overrides.pop(get_current_user_optional, None)
        return

    async def _session():
        return dict(principal)

    app.dependency_overrides[get_current_user_optional] = _session


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def _lines(text: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in text.splitlines() if line]


def _unknown_path_404(client: TestClient) -> dict:
    response = client.get("/api/v1/audit/__no_such_route__")
    assert response.status_code == 404
    return response.json()


# --- the answer ----------------------------------------------------------------------


def test_the_answer_is_ndjson_with_event_lines_then_the_end_line(client, settings_for, service):
    settings_for("session")
    _as(ADMIN_SESSION)
    response = client.get(URL, params=QUERY)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert response.headers["cache-control"] == "no-store"
    lines = _lines(response.text)
    assert lines[0] == EVENT
    assert lines[-1] == {
        "type": "end",
        "window_end": TO,
        "next_cursor": None,
        "complete": True,
        "rows": 1,
    }


def test_an_empty_window_answers_the_end_line_alone_and_stores_no_read(
    client, settings_for, service
):
    settings_for("session")
    _as(ADMIN_SESSION)
    service.rows = False
    response = client.get(URL, params=QUERY)
    assert response.status_code == 200
    assert _lines(response.text) == [
        {"type": "end", "window_end": TO, "next_cursor": None, "complete": True, "rows": 0}
    ]
    assert service.reads == []


def test_a_read_that_cannot_be_stored_answers_an_error_and_no_line(client, settings_for, service):
    settings_for("session")
    _as(ADMIN_SESSION)
    service.store_error = OperationalError("INSERT", {}, Exception("down"))
    response = client.get(URL, params=QUERY)
    assert response.status_code == 503, response.text
    assert response.json()["error"] == "DB-002"
    assert '"type":"event"' not in response.text


def test_an_error_after_the_first_byte_ends_the_stream_with_an_error_line(
    client, settings_for, service
):
    from structlog.testing import capture_logs

    settings_for("session")
    _as(ADMIN_SESSION)
    service.stream_error = OperationalError("SELECT", {}, Exception("lost"))
    with capture_logs() as logs:
        response = client.get(URL, params=QUERY)
    assert response.status_code == 200
    lines = _lines(response.text)
    assert lines == [EVENT, {"type": "error", "code": "DB-002"}]
    failed = [entry for entry in logs if entry["event"] == "audit_export_failed"]
    assert failed and failed[0]["error"] == "OperationalError"


@pytest.mark.parametrize(
    "query",
    [
        pytest.param({**QUERY, "workspace_id": "00000000-0000-4000-8000-000000000001"}, id="ws"),
        pytest.param({**QUERY, "trail": "operation_history", "category": "admin"}, id="category"),
        pytest.param({**QUERY, "cursor": "not-a-cursor"}, id="cursor"),
        pytest.param({**QUERY, "from": TO, "to": FROM}, id="order"),
        pytest.param({**QUERY, "from": "2026-11-01T00:00:00"}, id="no-zone"),
        pytest.param({**QUERY, "trail": "sessions"}, id="trail"),
        pytest.param({**QUERY, "max_rows": "0"}, id="max-rows-low"),
        pytest.param({**QUERY, "max_rows": "100001"}, id="max-rows-high"),
        pytest.param({**QUERY, "category": "nope"}, id="unknown-category"),
        pytest.param({"trail": "audit_logs", "from": FROM}, id="no-to"),
    ],
)
def test_a_request_the_export_cannot_answer_is_422_before_any_read(
    client, settings_for, service, query
):
    settings_for("session")
    _as(ADMIN_SESSION)
    response = client.get(URL, params=query)
    assert response.status_code == 422, response.text
    assert service.reads == []
    assert service.opened == 0


def test_a_cursor_of_another_trail_is_422(client, settings_for, service):
    settings_for("session")
    _as(ADMIN_SESSION)
    other = audit_export.encode_cursor("access_events", datetime(2026, 11, 1, 1, tzinfo=UTC), 5)
    response = client.get(URL, params={**QUERY, "cursor": other})
    assert response.status_code == 422
    assert response.json()["details"]["field"] == "cursor"


def test_a_third_concurrent_export_is_429(client, settings_for, service, monkeypatch):
    settings_for("session")
    _as(ADMIN_SESSION)
    monkeypatch.setattr(route._slots, "used", route.EXPORT_SLOTS)
    response = client.get(URL, params=QUERY)
    assert response.status_code == 429, response.text
    assert response.json()["error"] == "RATE-001"
    assert response.headers["Retry-After"] == str(route.RETRY_AFTER_SECONDS)
    assert service.opened == 0
    monkeypatch.setattr(route._slots, "used", 0)


def test_a_slot_is_given_back_when_the_window_cannot_be_opened(
    client, settings_for, service, monkeypatch
):
    settings_for("session")
    _as(ADMIN_SESSION)

    async def _broken(*args, **kwargs):
        raise OperationalError("SELECT", {}, Exception("down"))

    monkeypatch.setattr(audit_export, "open_window", _broken)
    assert client.get(URL, params=QUERY).status_code == 503
    assert route._slots.used == 0


# --- session mode --------------------------------------------------------------------


def test_session_mode_admin_session_and_refusals(client, settings_for, service):
    settings_for("session")
    _as(None)
    assert client.get(URL, params=QUERY).status_code == 401
    _as(USER_SESSION)
    refused = client.get(URL, params=QUERY)
    assert refused.status_code == 403
    assert refused.json()["message"] == "Admin role required"
    _as(ADMIN_SESSION)
    assert client.get(URL, params=QUERY).status_code == 200
    [read] = service.reads
    assert read["actor_id"] == "1001"
    assert read["actor_email"] == "admin@example.com"
    assert read["via"] == "session"
    assert read["cursor_given"] is False
    assert read["max_rows"] == audit_export.DEFAULT_MAX_ROWS


@pytest.mark.parametrize("slot", [0, 1, 2])
def test_session_mode_accepts_the_reader_token_current_and_previous(
    client, settings_for, service, slot
):
    tokens = [secrets.token_hex(32) for _ in range(3)]
    settings_for(
        "session",
        audit_reader_token=tokens[0],
        audit_reader_token_previous=f"{tokens[1]},{tokens[2]}",
    )
    _as(None)
    response = client.get(URL, params=QUERY, headers=_bearer(tokens[slot]))
    assert response.status_code == 200, response.text
    [read] = service.reads
    assert read["actor_id"] == f"audit_reader:{slot}"
    assert read["actor_email"] == f"audit_reader:{slot}"
    assert read["via"] == "audit_reader"


def test_the_reader_token_replaces_a_relayed_session(client, settings_for, service):
    token = secrets.token_hex(32)
    settings_for("session", audit_reader_token=token)
    _as(USER_SESSION)
    response = client.get(URL, params=QUERY, headers=_bearer(token))
    assert response.status_code == 200
    assert service.reads[0]["via"] == "audit_reader"


@pytest.mark.parametrize(
    "headers",
    [
        pytest.param({"Authorization": f"Bearer {API_KEY}", "X-API-Key": API_KEY}, id="api-key"),
        pytest.param(_bearer("b" * 64), id="wrong-token"),
        pytest.param({}, id="none"),
    ],
)
@pytest.mark.parametrize("principal", [None, USER_SESSION], ids=["anonymous", "user"])
def test_session_mode_other_credentials_answer_as_the_admin_audit_log_read(
    client, settings_for, service, headers, principal
):
    settings_for("session", audit_reader_token=secrets.token_hex(32))
    _as(principal)
    export = client.get(URL, params=QUERY, headers=headers)
    admin_read = client.get("/api/v1/admin/audit-logs", headers=headers)
    assert export.status_code == admin_read.status_code
    assert export.json() == admin_read.json()
    assert service.reads == []


# --- service mode --------------------------------------------------------------------


def test_service_mode_operator_and_reader_token(client, settings_for, service):
    operator_token, reader_token = secrets.token_hex(32), secrets.token_hex(32)
    settings_for(
        "service", system_admin_service_token=operator_token, audit_reader_token=reader_token
    )
    operator = client.get(
        URL,
        params=QUERY,
        headers={**_bearer(operator_token), "X-Operator-Email": OPERATOR},
    )
    assert operator.status_code == 200, operator.text
    reader = client.get(URL, params=QUERY, headers=_bearer(reader_token))
    assert reader.status_code == 200, reader.text
    first, second = service.reads
    assert first["actor_id"] == f"operator:{OPERATOR}"
    assert first["via"] == "operator"
    assert second["actor_id"] == "audit_reader:0"
    assert second["via"] == "audit_reader"


def test_service_mode_refusals_are_the_admin_gates(client, settings_for, service):
    settings_for(
        "service",
        system_admin_service_token=secrets.token_hex(32),
        audit_reader_token=secrets.token_hex(32),
    )
    _as(ADMIN_SESSION)
    response = client.get(URL, params=QUERY)
    assert response.status_code == 401
    assert response.json()["error"] == "SYSADMIN-002"
    response = client.get(URL, params=QUERY, headers=_bearer("b" * 64))
    assert response.status_code == 401
    assert service.reads == []


# --- off mode (D-E) ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("principal", "headers"),
    [
        pytest.param(ADMIN_SESSION, {}, id="admin-session"),
        pytest.param(None, _bearer("c" * 64), id="a-bearer"),
        pytest.param(None, {"Authorization": f"Bearer {API_KEY}"}, id="api-key"),
        pytest.param(None, {}, id="anonymous"),
    ],
)
def test_off_without_a_reader_token_answers_like_an_unknown_path(
    client, settings_for, service, principal, headers
):
    settings_for("off", system_admin_service_token=secrets.token_hex(32))
    _as(principal)
    expected = _unknown_path_404(client)
    response = client.get(URL, params=QUERY, headers=headers)
    assert response.status_code == 404
    assert response.json() == expected
    # Before validation too: a bad query is still the unknown-path 404.
    assert client.get(URL, headers=headers).status_code == 404
    assert service.opened == 0


def test_off_without_a_reader_token_reads_no_credential(client, settings_for, service, monkeypatch):
    import auth.audit_reader as reader

    settings_for("off")

    def _never(*args, **kwargs):
        raise AssertionError("no credential is read in off mode without a reader token")

    monkeypatch.setattr(reader, "sole_authorization", _never)
    monkeypatch.setattr(reader, "verify_audit_reader_credential", _never)
    assert client.get(URL, params=QUERY, headers=_bearer("c" * 64)).status_code == 404


def test_off_with_a_reader_token_admits_the_token_only(client, settings_for, service):
    token, operator_token = secrets.token_hex(32), secrets.token_hex(32)
    settings_for("off", audit_reader_token=token, system_admin_service_token=operator_token)
    _as(None)
    expected = _unknown_path_404(client)
    assert client.get(URL, params=QUERY, headers=_bearer(token)).status_code == 200
    assert service.reads[0]["via"] == "audit_reader"
    _as(ADMIN_SESSION)
    for headers in (
        {},
        _bearer("b" * 64),
        {**_bearer(operator_token), "X-Operator-Email": OPERATOR},
    ):
        response = client.get(URL, params=QUERY, headers=headers)
        assert response.status_code == 404
        assert response.json() == expected
    assert len(service.reads) == 1


# --- the token's edges ---------------------------------------------------------------


@pytest.mark.parametrize("second", ["same", "other"])
def test_two_authorization_headers_never_match_the_reader_token(
    client, settings_for, service, second
):
    token = secrets.token_hex(32)
    settings_for("session", audit_reader_token=token)
    _as(None)
    other = token if second == "same" else "b" * 64
    headers = [("Authorization", f"Bearer {token}"), ("Authorization", f"Bearer {other}")]
    assert client.get(URL, params=QUERY, headers=headers).status_code == 401
    settings_for("off", audit_reader_token=token)
    assert client.get(URL, params=QUERY, headers=headers).status_code == 404
    assert service.reads == []


@pytest.mark.parametrize(
    "authorization",
    [
        pytest.param("bearer {token}", id="lower-case-scheme"),
        pytest.param("Basic {token}", id="basic"),
        pytest.param("Bearer {token} ", id="trailing-blank"),
        pytest.param("Bearer ", id="empty"),
    ],
)
def test_other_shapes_of_the_header_never_match(client, settings_for, service, authorization):
    token = secrets.token_hex(32)
    settings_for("off", audit_reader_token=token)
    response = client.get(
        URL, params=QUERY, headers={"Authorization": authorization.format(token=token)}
    )
    assert response.status_code == 404
    assert service.reads == []


def test_an_empty_reader_token_never_matches(settings_for):
    settings_for("session")
    assert verify_audit_reader_credential("Bearer ", "127.0.0.1") is None
    assert verify_audit_reader_credential("Bearer x", "127.0.0.1") is None
    assert verify_audit_reader_credential(None, "127.0.0.1") is None


def test_outside_the_allowed_networks_a_matching_token_is_404(settings_for, service):
    token = secrets.token_hex(32)
    settings_for("session", audit_reader_token=token, audit_reader_allowed_cidrs="10.0.0.0/8")
    app.dependency_overrides.pop(get_current_user_optional, None)
    outside = TestClient(app, raise_server_exceptions=False, client=("192.0.2.1", 50000))
    expected = outside.get("/api/v1/audit/__no_such_route__").json()
    response = outside.get(URL, params=QUERY, headers=_bearer(token))
    assert response.status_code == 404
    assert response.json() == expected
    inside = TestClient(app, raise_server_exceptions=False, client=("10.1.2.3", 50000))
    assert inside.get(URL, params=QUERY, headers=_bearer(token)).status_code == 200
    mapped = TestClient(app, raise_server_exceptions=False, client=("::ffff:10.1.2.3", 50000))
    assert mapped.get(URL, params=QUERY, headers=_bearer(token)).status_code == 200
    assert route._slots.used == 0


def test_the_token_is_never_logged(client, settings_for, service):
    from structlog.testing import capture_logs

    current, previous = secrets.token_hex(32), secrets.token_hex(32)
    settings_for("session", audit_reader_token=current, audit_reader_token_previous=previous)
    with capture_logs() as logs:
        assert client.get(URL, params=QUERY, headers=_bearer(current)).status_code == 200
        assert client.get(URL, params=QUERY, headers=_bearer(previous)).status_code == 200
        client.get(URL, params=QUERY, headers=_bearer("guess-" + current[:10]))
    assert current not in repr(logs) and previous not in repr(logs)
    assert current[:10] not in repr(logs)
    used = [entry for entry in logs if entry["event"] == "audit_reader_token_previous_used"]
    assert used == [
        {"event": "audit_reader_token_previous_used", "token_slot": 1, "log_level": "warning"}
    ]


def test_the_window_end_is_reported_on_the_end_line(client, settings_for, service, monkeypatch):
    settings_for("session")
    _as(ADMIN_SESSION)
    settled = datetime(2026, 11, 1, 12, tzinfo=UTC)
    opened = service.open_window

    async def _settled(trail, start, end, **kwargs):
        window = await opened(trail, start, end, **kwargs)
        return audit_export.ExportWindow(
            trail=window.trail, start=window.start, end=settled, workspace_id=None
        )

    monkeypatch.setattr(audit_export, "open_window", _settled)
    response = client.get(URL, params=QUERY)
    assert _lines(response.text)[-1]["window_end"] == "2026-11-01T12:00:00Z"
    assert service.reads[0]["window"].end == settled
