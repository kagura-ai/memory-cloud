"""SYSTEM_ADMIN_MODE=off leaves the admin operations out of the OpenAPI document (#2767).

``/openapi.json``, ``/docs``, ``/redoc`` and the ``/static/api/openapi.json``
fallback all call ``app.openapi()``. ``session`` and ``service`` serve the stock
document (the snapshot test runs in ``session``).
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.main import app
from auth.audit_reader import routes_behind_audit_export_gate
from auth.system_admin_mode import routes_behind_require_admin
from config.settings import get_settings


@pytest.fixture
def mode(monkeypatch):
    def _set(value: str, *, reader_token: str = "") -> None:
        monkeypatch.setattr(get_settings(), "system_admin_mode", value)
        monkeypatch.setattr(get_settings(), "audit_reader_token", reader_token)

    return _set


def _operations(schema: dict) -> set[tuple[str, str]]:
    return {
        (method.upper(), path)
        for path, item in schema["paths"].items()
        for method in item
        if method in {"get", "put", "post", "delete", "patch"}
    }


ADMIN_OPERATIONS = {
    (method, context.path)
    for context in routes_behind_require_admin(app)
    for method in context.methods - {"HEAD", "OPTIONS"}
}
# #3166: the audit export admits a system admin or the audit reader token.
READER_OPERATIONS = {
    (method, context.path)
    for context in routes_behind_audit_export_gate(app)
    for method in context.methods - {"HEAD", "OPTIONS"}
}


def test_off_document_has_no_admin_operation(mode):
    mode("off")
    schema = app.openapi()
    # #2762: + the three mcp-notices routes. v0.165.0: #2841 the one-workspace
    # read; #2842 the sleep report actions page; #2845 the calibration read;
    # #2838 the target-user Sleep run and merge undo; #2834, #2835, #2837 two
    # erasure-request reads, the audit log, the environment; #2833, #2832,
    # #2846 the deleted-contexts, failed-embeddings and
    # force-transfer-requests lists; #3114 the eligible-on-grant permission;
    # #3165 the access-event read; #3298 the four registration allowlist routes;
    # #3301 the two user activity reads
    assert len(ADMIN_OPERATIONS) == 78
    assert not ADMIN_OPERATIONS & _operations(schema)
    assert "/api/v1/admin/users" not in schema["paths"]
    # Everything else stays.
    mode("session")
    stock = app.openapi()
    assert _operations(schema) == _operations(stock) - ADMIN_OPERATIONS - READER_OPERATIONS


def test_off_document_hides_the_audit_export_unless_a_reader_token_is_set(mode):
    # D-E (#3166): with AUDIT_READER_TOKEN unset, off hides the export like the
    # admin routes; with it set, the export is served and documented.
    assert READER_OPERATIONS == {("GET", "/api/v1/audit/export")}
    mode("off")
    hidden = app.openapi()
    assert not READER_OPERATIONS & _operations(hidden)
    assert "audit-export" not in {tag["name"] for tag in hidden.get("tags", [])}
    mode("off", reader_token="r" * 64)
    shown = app.openapi()
    assert READER_OPERATIONS <= _operations(shown)
    assert not ADMIN_OPERATIONS & _operations(shown)
    assert "audit-export" in {tag["name"] for tag in shown.get("tags", [])}
    mode("off")
    assert not READER_OPERATIONS & _operations(app.openapi())


def test_off_document_drops_tags_left_without_an_operation(mode):
    mode("off")
    schema = app.openapi()
    used = {
        tag
        for item in schema["paths"].values()
        for op in item.values()
        for tag in op.get("tags", [])
    }
    declared = {tag["name"] for tag in schema.get("tags", [])}
    stock_declared = {tag["name"] for tag in FastAPI.openapi(app).get("tags", [])}
    emptied = stock_declared - declared
    assert emptied, "at least the admin-only tags are dropped"
    assert not emptied & used
    # A tag that still has an operation is kept.
    assert "system" in declared


@pytest.mark.parametrize("value", ["session", "service"])
def test_session_and_service_serve_the_stock_document(mode, value):
    mode(value)
    schema = app.openapi()
    assert schema == FastAPI.openapi(app)
    assert ADMIN_OPERATIONS <= _operations(schema)
    assert READER_OPERATIONS <= _operations(schema)


def test_every_served_copy_follows_the_mode(mode):
    mode("off")
    client = TestClient(app)
    for url in ("/openapi.json", "/static/api/openapi.json"):
        response = client.get(url)
        assert response.status_code == 200, url
        assert not ADMIN_OPERATIONS & _operations(response.json()), url
    mode("session")
    assert ADMIN_OPERATIONS <= _operations(client.get("/openapi.json").json())
