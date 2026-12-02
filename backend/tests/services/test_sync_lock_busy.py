"""#2904: which indexer event failures are a busy lock (retry) and which are not.

The DB behaviour (a second session holding the lock) is in
``tests/integration/test_sync_index_lock_busy_db.py``.
"""

import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError

from api.routes.sync_installations import SyncControlRoute
from services.sync_feed_provenance import sync_lock_busy
from utils.exceptions import (
    LOCK_BUSY_RETRY_AFTER_SECONDS,
    ConflictError,
    LockBusyError,
    QdrantError,
    SyncLockBusyError,
)


class _DriverError(Exception):
    def __init__(self, message: str, *, sqlstate: str) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


def _database_error(sqlstate: str) -> DBAPIError:
    return DBAPIError("SELECT", {}, _DriverError("driver", sqlstate=sqlstate))


def test_busy_error_keeps_the_conflict_status_code_and_message() -> None:
    busy = SyncLockBusyError()
    plain = ConflictError("Synchronization state is changing; retry")
    assert isinstance(busy, ConflictError)
    assert (busy.status_code, busy.error_code, busy.message, busy.details) == (
        plain.status_code,
        plain.error_code,
        plain.message,
        plain.details,
    )
    assert SyncLockBusyError("Feed management is changing; retry").status_code == 409


def test_busy_error_and_lock_not_available_are_retries() -> None:
    assert sync_lock_busy(SyncLockBusyError())
    assert sync_lock_busy(_database_error("55P03"))


def test_lock_not_available_under_a_wrapper_is_a_retry() -> None:
    wrapped = QdrantError("Failed to delete document")
    wrapped.__cause__ = _database_error("55P03")
    assert sync_lock_busy(wrapped)


def test_deterministic_conflicts_and_other_database_errors_are_not_retries() -> None:
    assert not sync_lock_busy(ConflictError("Synchronization document was independently edited"))
    assert not sync_lock_busy(_database_error("23505"))
    assert not sync_lock_busy(_database_error("40P01"))
    wrapped = QdrantError("Failed to delete document")
    wrapped.__cause__ = ConflictError("Synchronization memory ownership changed")
    assert not sync_lock_busy(wrapped)
    assert not sync_lock_busy(RuntimeError("55P03"))


def test_a_cause_cycle_ends() -> None:
    first, second = ConflictError("a"), ConflictError("b")
    first.__cause__, second.__cause__ = second, first
    assert not sync_lock_busy(first)


def test_busy_error_is_a_lock_busy_refusal_with_the_same_text_and_header() -> None:
    """#3075: every lock-wait 409 carries ``Retry-After: 1``; texts stay as they were."""
    busy = SyncLockBusyError()
    assert isinstance(busy, LockBusyError)
    assert busy.message == "Synchronization state is changing; retry"
    assert busy.response_headers == {"Retry-After": "1"}
    assert LOCK_BUSY_RETRY_AFTER_SECONDS == 1
    named = LockBusyError("Identity authority is changing; retry")
    assert (named.status_code, named.error_code, named.message, named.details) == (
        409,
        "RES-002",
        "Identity authority is changing; retry",
        {},
    )
    assert named.response_headers == {"Retry-After": "1"}
    # A plain conflict is not a lock wait: no header.
    assert getattr(ConflictError("Resource conflict"), "response_headers", None) is None


@pytest.mark.parametrize(
    ("raised", "retry_after"),
    [
        (lambda: LockBusyError("Workspace is being modified; retry the operation"), "1"),
        (lambda: SyncLockBusyError(), "1"),
        (lambda: ConflictError("Synchronization feed limit exceeded"), None),
    ],
)
async def test_the_sync_routes_send_the_lock_busy_header(raised, retry_after) -> None:
    router = APIRouter(route_class=SyncControlRoute)

    @router.get("/busy")
    async def busy() -> None:
        raise raised()

    application = FastAPI()
    application.include_router(router)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="https://test"
    ) as client:
        response = await client.get("/busy")
    assert (response.status_code, response.json()) == (409, {"error": "RES-002"})
    assert response.headers.get("retry-after") == retry_after
    assert response.headers["cache-control"] == "no-store"


async def test_the_standard_error_body_sends_the_lock_busy_header() -> None:
    import json

    from starlette.requests import Request

    from api.main import memory_cloud_exception_handler

    request = Request(
        {"type": "http", "method": "POST", "path": "/busy", "headers": [], "query_string": b""}
    )
    response = await memory_cloud_exception_handler(
        request, LockBusyError("Workspace is being modified; retry the operation")
    )
    assert response.status_code == 409
    assert json.loads(response.body) == {
        "error": "RES-002",
        "message": "Workspace is being modified; retry the operation",
        "details": {},
    }
    assert response.headers["retry-after"] == "1"
