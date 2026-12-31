"""Pytest conftest for the integration test suite.

Steers ``DATABASE_URL`` at ``TEST_DATABASE_URL`` deterministically before
any test module imports ``config.database`` or ``api.main``, so the route
handler's ``get_sync_session()`` connects to the test DB regardless of
which module is collected first.

The mutation happens at **conftest import time** (module top, below the
imports) because ``config.database.DATABASE_URL`` and
``api.main`` read the env at their own import time. A session-scoped
autouse fixture restores the prior value at session end so a leaked
override doesn't follow the user out of pytest.

Mirrors the env-steering pattern in
``tests/integration/test_alembic_migrations.py:_alembic_at_test_db`` —
that one is per-call (context manager) for the migration tests; this
conftest applies the same idea suite-wide.
"""

from __future__ import annotations

import os
from collections.abc import Generator

import pytest
import pytest_asyncio

_DEFAULT_TEST_DB_URL = "postgresql+asyncpg://kagura:kagura_dev_password@localhost:5432/kagura_test"

# CRITICAL: this assignment runs at conftest *import* time, which pytest
# does before collecting test modules in this directory. ``api.main`` and
# ``config.database`` read ``DATABASE_URL`` at their own import time, so the
# override must happen before they are imported. ``_PREV_DATABASE_URL``
# captures the original value (if any) so the session-scoped fixture below
# can restore it on exit.
_PREV_DATABASE_URL = os.environ.get("DATABASE_URL")
os.environ["DATABASE_URL"] = os.environ.get("TEST_DATABASE_URL", _DEFAULT_TEST_DB_URL)

# The #1988 test-process defaults (``DB_NULL_POOL=true``,
# ``SCHEDULER_LEADER_ENABLED=false``) are set by the root ``tests/conftest.py``
# for every test directory (#2180), before anything under ``src`` is imported,
# and restored there at session end.

# Test-only fallbacks for OAuth/encryption secrets so the integration suite
# runs hermetically when ``.env.local`` was not sourced. ``setdefault`` is
# intentional — when the operator already exports real values (e.g. they
# sourced ``.env.local``), preserve those. ``get_encryptor`` reads the key from
# the cached settings (#2239), so this value applies only when the settings are
# first built after this conftest runs (``make test-integration``); in a mixed
# run an earlier directory may already have cached another key.
os.environ.setdefault("API_KEY_SECRET", "integration-test-api-key-secret-not-for-prod")

# If a sibling test directory (e.g. ``tests/api/``) was collected before
# ``tests/integration/`` and already imported ``config.database``, the
# module-level ``DATABASE_URL`` constant in that module is frozen at the
# pre-override value. Reload only the configuration module so it re-reads
# the env we just set. For ``db.base``, do NOT reload the module because
# that would recreate ``Base = declarative_base()`` and split the
# declarative metadata registry from the model modules that already
# imported the original ``Base`` (alembic ``target_metadata`` and any
# ``Base.metadata.create_all`` would then see only an empty registry).
# Instead, reset the lazy-init globals (``engine``, ``async_session_factory``,
# ``sync_engine``, ``sync_session_factory``) in place so the next call
# to ``_get_engine()`` / ``_get_sync_engine()`` rebuilds them against the
# freshly reloaded ``config.database.DATABASE_URL`` (those getters do
# ``from config.database import DATABASE_URL`` at call time, so the
# new value is picked up automatically).
#
# This is defensive — when integration tests are run via
# ``make test-integration`` (which does NOT mix with unit tests), no
# reload/reset is needed; the guard only fires in mixed-suite invocations
# (``pytest tests/``).
import importlib  # noqa: E402
import sys  # noqa: E402


def _reset_db_base_state() -> None:
    """Clear cached engines/session factories on ``db.base`` without reloading.

    ``db.base`` lazily creates engines on first access via the
    ``from config.database import DATABASE_URL`` pattern inside its getter
    functions. Setting the cached globals to ``None`` (and disposing the
    engines first to release pooled connections) makes the next access
    rebuild them with the freshly reloaded config — without touching the
    declarative ``Base`` that model modules already hold a reference to.
    """
    db_base = sys.modules.get("db.base")
    if db_base is None:
        return

    for engine_name in ("engine", "sync_engine"):
        existing = getattr(db_base, engine_name, None)
        if existing is not None:
            # ``db.base.engine`` is an ``AsyncEngine`` whose ``.dispose()``
            # returns a coroutine — calling it without ``await`` here would
            # leak an un-awaited coroutine and never actually release the
            # pool. Dispose via the underlying ``sync_engine`` attribute
            # for async engines (``AsyncEngine.sync_engine.dispose()`` is
            # synchronous and releases the same pool); fall back to plain
            # ``.dispose()`` for the sync engine in ``db.base.sync_engine``.
            try:
                if hasattr(existing, "sync_engine") and hasattr(existing.sync_engine, "dispose"):
                    existing.sync_engine.dispose()
                elif hasattr(existing, "dispose"):
                    existing.dispose()
            except Exception:  # noqa: BLE001 — best-effort cleanup
                pass
        if hasattr(db_base, engine_name):
            setattr(db_base, engine_name, None)

    for factory_name in ("async_session_factory", "sync_session_factory"):
        if hasattr(db_base, factory_name):
            setattr(db_base, factory_name, None)


if "config.database" in sys.modules:
    importlib.reload(sys.modules["config.database"])

_reset_db_base_state()


@pytest.fixture(scope="session", autouse=True)
def _restore_database_url_after_session() -> Generator[None, None, None]:
    """Restore ``DATABASE_URL`` to its prior value at session end.

    The env mutation that paired this fixture happens at conftest *import*
    time (above) because that's when it must take effect; the restoration
    is best-effort cleanup so subsequent invocations / processes that
    inherit the env do not see a leaked override.
    """
    yield
    if _PREV_DATABASE_URL is None:
        os.environ.pop("DATABASE_URL", None)
    else:
        os.environ["DATABASE_URL"] = _PREV_DATABASE_URL


@pytest_asyncio.fixture
async def connector_world(db_session, acting_accounts):
    """Workspaces, members and connectors for the connector-key tests
    (#2305, #2352); everything it seeded is deleted afterwards."""
    from unittest.mock import AsyncMock, patch

    from ._connector_world import _ConnectorWorld

    # ``erase`` force-erases as this admin: a real account (#3198).
    await acting_accounts("admin-runner")

    # The auto-created write-target context would create a Qdrant collection.
    with patch(
        "services.context_service.ContextService._ensure_context_collection",
        new=AsyncMock(return_value=None),
    ):
        world = _ConnectorWorld(db_session)
        yield world
        await world.cleanup()


@pytest_asyncio.fixture
async def referral_world(db_session, connector_world):
    """``connector_world``; the referral grants of its users are deleted
    afterwards (their foreign keys only SET NULL). Shared by the referral
    tests of ``test_erasure_lock_order_db`` (#2443) and
    ``test_referral_pending_grants_db`` (#2563)."""
    from sqlalchemy import delete

    from models.referral import ReferralGrant

    yield connector_world
    await db_session.rollback()
    users = connector_world.targets
    await db_session.execute(
        delete(ReferralGrant).where(
            ReferralGrant.referrer_user_id.in_(users) | ReferralGrant.referred_user_id.in_(users)
        )
    )
    await db_session.commit()


# The #2406 / #2640 purge tests (``test_soft_deleted_workspace_purge_db``,
# ``test_admin_delete_only_member_workspace_db``). Imports stay inside the
# fixtures: this module must not import ``src`` before the env steering above.
@pytest_asyncio.fixture
async def purge_audits(db_session):
    """Workspace ids whose purge audit rows are deleted afterwards."""
    from sqlalchemy import delete

    from models.auth import AuditLog
    from services.user_deletion_service import WORKSPACE_PURGED_ACTION

    workspace_ids: list = []
    yield workspace_ids
    await db_session.rollback()
    await db_session.execute(
        delete(AuditLog).where(
            AuditLog.action == WORKSPACE_PURGED_ACTION,
            AuditLog.resource.in_([f"workspace:{ws_id}" for ws_id in workspace_ids]),
        )
    )
    await db_session.commit()


@pytest_asyncio.fixture
async def storage_keys(db_session):
    """Storage keys whose deletion-queue rows (#2395, queued by the
    ``file_objects`` delete trigger where it is installed) are removed
    afterwards, so the queue other tests drain starts empty."""
    from sqlalchemy import delete

    from models.file_objects import StorageObjectDeletion

    keys: list[str] = []
    yield keys
    await db_session.rollback()
    await db_session.execute(
        delete(StorageObjectDeletion).where(StorageObjectDeletion.storage_key.in_(keys))
    )
    await db_session.commit()


@pytest.fixture
def request_limits_reported(monkeypatch):
    """``REQUEST_LIMITS_MODE=report``: for tests of another rule whose API key or
    access token sends more requests than the limits of a Free workspace."""
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "request_limits_mode", "report")


@pytest.fixture
def vectors():
    """The vector store calls made after the commit."""
    from unittest.mock import AsyncMock, patch

    with (
        patch("db.qdrant.list_memory_collections", AsyncMock(return_value=["kagura_memories"])),
        patch("db.qdrant.delete_context_points_everywhere", AsyncMock(return_value={})) as points,
    ):
        yield points


@pytest_asyncio.fixture(loop_scope="session")
async def slot_world(async_engine):
    """Committed users, owned workspaces and slot rows for the #2918 tests."""
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from ._slot_world import SlotWorld

    world = SlotWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield world
    finally:
        try:
            await world.cleanup()
        except Exception:  # noqa: BLE001 — a failed cleanup must not hide the result
            pass
