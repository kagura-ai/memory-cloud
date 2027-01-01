"""Pytest configuration and fixtures for Kagura Memory Cloud tests."""

import os
import sys
from collections.abc import AsyncGenerator, Generator
from pathlib import Path
from typing import NoReturn

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

# #1988 / #2180: a pytest process runs several event loops against the
# process-global ``db.base`` engines: pytest-asyncio's session loop for the
# async tests, one anyio portal loop per ``with TestClient(app)`` lifespan, and
# a short-lived portal loop per request on a ``TestClient(app)`` used without
# ``with``. asyncpg connections are bound to the loop that opened them, so a
# pooled connection checked in on one loop and checked out (``pool_pre_ping``)
# or disposed on another is terminated from the wrong loop
# (``Exception terminating connection``), which has stalled a lifespan shutdown
# for the whole ``--timeout``. ``DB_NULL_POOL`` gives the engines a ``NullPool``
# so no connection outlives its checkout; ``SCHEDULER_LEADER_ENABLED=false``
# keeps each lifespan from holding the leader's dedicated connection for its
# whole life and from running cron jobs inside pytest. Set here, before any
# ``src`` import, so every test directory gets them (they used to apply only
# under ``tests/integration``). ``setdefault`` lets an operator override either
# for a targeted run; the session fixture below restores the previous values.
_PREV_DB_NULL_POOL = os.environ.get("DB_NULL_POOL")
_PREV_SCHEDULER_LEADER_ENABLED = os.environ.get("SCHEDULER_LEADER_ENABLED")
os.environ.setdefault("DB_NULL_POOL", "true")
os.environ.setdefault("SCHEDULER_LEADER_ENABLED", "false")

# The two values above only take effect if this conftest runs before
# ``get_settings()`` caches its ``Settings`` and before ``db.base`` builds an
# engine. That holds today (this is the first module to import anything under
# ``src``). If a future plugin or import breaks it, fail loudly: patching the
# cached settings would still leave an already-built pooled engine in place.
if getattr(sys.modules.get("config.settings"), "_settings", None) is not None or any(
    getattr(sys.modules.get("db.base"), name, None) is not None
    for name in ("engine", "sync_engine")
):
    raise RuntimeError(
        "tests/conftest.py must run before config.settings is cached or a db.base "
        "engine is built; otherwise DB_NULL_POOL / SCHEDULER_LEADER_ENABLED do not "
        "apply (#1988, #2180)"
    )

from models.auth import Base as AuthBase  # noqa: E402
from models.memory import Base as MemoryBase  # noqa: E402

# Issue #471: import the cost-grade pricing model so its table is
# registered with the shared declarative ``Base.metadata`` and gets
# created by ``create_all`` below. Sleep models are picked up
# transitively via service imports today; importing explicitly here
# keeps the test setup robust to future import-graph changes.
import models.llm_pricing  # noqa: E402, F401  isort: skip
import models.llm_call_log  # noqa: E402, F401  isort: skip  # Issue #474: comprehensive LLM call ledger
import models.sleep  # noqa: E402, F401  isort: skip
import models.analysis  # noqa: E402, F401  isort: skip  # Issue #494: Memory Broadlistening tables

# Configure structlog the same way api/main.py does at app startup so
# logger.info("event", key=value) calls inside route modules work in
# pytest too. Without this, structlog's BoundLoggerLazyProxy falls back
# to wrapping stdlib logging.Logger, which rejects kwargs with
# ``TypeError: Logger._log() got an unexpected keyword argument 'X'``
# the first time any structured-kwargs logger.info/.warning is hit.
# Production configures logging when api/main.py is imported; pytest imports
# route modules directly, so we configure it here first, and a later api.main
# import keeps this configuration instead of running setup_logger() again
# (``ensure_logger_configured``, #2241). The project's structlog kwargs
# convention then works uniformly across both contexts (#522).
from utils.logger import setup_logger as _setup_logger  # noqa: E402

_setup_logger()


@pytest.fixture(scope="session", autouse=True)
def _restore_test_process_env_after_session() -> Generator[None, None, None]:
    """Restore ``DB_NULL_POOL`` / ``SCHEDULER_LEADER_ENABLED`` at session end.

    The defaults above are set at conftest *import* time because that is when
    they must take effect. This puts back only the environment variables, so a
    child process started after the session does not inherit the override.
    The cached ``Settings`` and the ``db.base`` engines built during the
    session keep the test values.
    """
    yield
    for name, prev in (
        ("DB_NULL_POOL", _PREV_DB_NULL_POOL),
        ("SCHEDULER_LEADER_ENABLED", _PREV_SCHEDULER_LEADER_ENABLED),
    ):
        if prev is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = prev


_TESTS_DIR = Path(__file__).resolve().parent
_DATABASE_TEST_DIRS = (_TESTS_DIR / "integration", _TESTS_DIR / "cli")


def _uses_test_database(request: pytest.FixtureRequest) -> bool:
    """A test of the integration run, or one that takes the ``async_engine``."""
    if "async_engine" in request.fixturenames:
        return True
    path = Path(str(request.node.path)).resolve()
    return any(base in path.parents for base in _DATABASE_TEST_DIRS)


@pytest.fixture(scope="session", autouse=True)
def _audit_triggers_connection() -> Generator[None, None, None]:
    """Close the connection of the check below at session end."""
    yield
    from tests import audit_triggers

    audit_triggers.dispose()


@pytest.fixture(autouse=True)
def _audit_append_only_triggers_dropped(request: pytest.FixtureRequest) -> None:
    """Drop the #3166 append-only triggers before a test that uses the database.

    ``create_all`` does not install them, but the test database holds them
    when it was built with ``alembic upgrade head`` or a migration test left it
    at head earlier in the session; every cleanup that deletes the audit or
    history rows a test wrote would then fail. A catalog read when they are
    absent. Tests of the rules install the shipped DDL and drop it themselves
    (``tests/audit_triggers.py``).
    """
    if _uses_test_database(request):
        from tests import audit_triggers

        audit_triggers.drop_if_present()


@pytest.fixture(autouse=True)
def _capacity_gate_needs_a_session(monkeypatch):
    """Run ``MemoryService._ensure_capacity`` only against a session (#1941).

    The capacity-lock check reads the workspace and two counts at the entry of
    every memory read/write. Hundreds of service tests drive those methods
    with a bare ``MagicMock`` session whose ``execute`` answers a scripted
    sequence; the extra reads would consume it. The check therefore runs only
    when ``self.db`` is an ``AsyncSession`` — a real one (integration tests)
    or a ``MagicMock(spec=AsyncSession)``, which is how
    ``tests/services/test_memory_service_capacity_lock.py`` exercises it.
    """
    from services.memory_service import MemoryService

    real = MemoryService._ensure_capacity

    async def _gated(self, *args, **kwargs):
        if isinstance(self.db, AsyncSession):
            await real(self, *args, **kwargs)

    monkeypatch.setattr(MemoryService, "_ensure_capacity", _gated)


@pytest.fixture(autouse=True)
def _managed_target_guards_need_a_session(monkeypatch):
    """Service doubles have no ownership database; actual sessions exercise the new SQL.

    Match the capacity fixture above: do not consume a scripted unrelated
    query sequence in hundreds of old service-unit tests. No production bypass
    is installed; the ownership/concurrency tests use actual PostgreSQL sessions.
    """
    from unittest.mock import Mock

    from services import sync_audit, sync_managed_guard, sync_management

    real_maintenance = sync_management.maintain_sync_management

    async def guarded_maintenance(db):
        if isinstance(db, AsyncSession) and not isinstance(db, Mock):
            return await real_maintenance(db)
        return None

    monkeypatch.setattr(sync_management, "maintain_sync_management", guarded_maintenance)
    real_prune = sync_audit.prune_activity

    async def guarded_prune(db, **kwargs):
        if isinstance(db, AsyncSession) and not isinstance(db, Mock):
            return await real_prune(db, **kwargs)
        return None

    monkeypatch.setattr(sync_audit, "prune_activity", guarded_prune)

    for name in (
        "assert_context_mutable",
        "assert_memory_mutable",
        "assert_resource_mutable",
        "assert_vector_memory_mutable",
    ):
        real = getattr(sync_managed_guard, name)

        async def guarded(db, *args, _real=real, **kwargs):
            if isinstance(db, AsyncSession) and not isinstance(db, Mock):
                return await _real(db, *args, **kwargs)
            return None

        monkeypatch.setattr(sync_managed_guard, name, guarded)
    for name, default in (
        ("target_fence", sync_managed_guard.TargetFence(None, None, None)),
        ("service_mode", sync_managed_guard.TargetFence(None, None, None)),
        ("event_applicable", True),
        ("management_modes", {}),
        ("live_public_endpoint_context_ids", set()),
        ("fence_state_for_memories", None),
    ):
        real = getattr(sync_managed_guard, name)

        async def guarded_result(db, *args, _real=real, _default=default, **kwargs):
            if isinstance(db, AsyncSession) and not isinstance(db, Mock):
                return await _real(db, *args, **kwargs)
            return _default

        monkeypatch.setattr(sync_managed_guard, name, guarded_result)


@pytest.fixture(autouse=True)
def _recall_post_commit_writes_need_a_session(monkeypatch):
    """Run recall's post-commit writes only against a real session (#1985).

    ``MemoryService._recall_record_access`` (access stats + promotion),
    ``MemoryService._recall_run_hebbian_learning`` and
    ``MemoryService._recall_ensure_graph_row`` (#3023) each open their own session
    on the request session's engine. Under a bare ``MagicMock`` session there
    is no engine, and the fallback would connect to whatever ``DATABASE_URL``
    names, so each write runs only when ``self.db`` is an ``AsyncSession``
    bound to an ``AsyncEngine`` (a real session, or a mock that sets
    ``db.bind`` to an ``AsyncEngine`` spec). Tests that pin a write set that
    bind and patch ``_isolated_session``, or call the original through
    ``MemoryService.__dict__``.
    """
    from services.memory_service import MemoryService

    def _gate(name: str):
        real = getattr(MemoryService, name)

        async def _gated(self, *args, **kwargs):
            if isinstance(self.db, AsyncSession) and isinstance(
                getattr(self.db, "bind", None), AsyncEngine
            ):
                return await real(self, *args, **kwargs)
            return None

        monkeypatch.setattr(MemoryService, name, _gated)

    _gate("_recall_record_access")
    _gate("_recall_run_hebbian_learning")
    _gate("_recall_ensure_graph_row")


# Modules that call the capacity lock directly, and the name each binds. The
# context resolvers carry it for every context-addressed route (#1948) and MCP
# tool (#1954, ``_helpers._resolve_context``); the workspace-addressed routes
# that resolve no context keep their own call (#1941). Their tests drive the
# handlers with a mocked ``db`` / ``perm`` / service whose session is a bare
# MagicMock; the same rule as above applies.
_CAPACITY_GATED_ROUTES = (
    ("services.permission_service", "ensure_not_capacity_locked"),
    ("services.permission_service", "ensure_member_seated"),
    ("services.plan_seats", "ensure_member_seated"),
    ("services.plan_seats", "ensure_context_writable"),
    ("services.permission_service", "ensure_context_writable"),
    ("services.context_service", "ensure_member_seated"),
    ("services.file_storage_service", "ensure_context_writable"),
    ("api.routes.share_keys", "ensure_context_not_capacity_locked"),
    ("api.routes.feedback", "ensure_not_capacity_locked"),
    ("api.routes.feedback", "ensure_context_writable"),
    ("api.routes.analyses", "ensure_not_capacity_locked"),
    ("api.routes.sleep_reports", "ensure_not_capacity_locked"),
    ("api.routes.public_search", "ensure_not_capacity_locked"),
    ("api.routes.resource_ingest", "ensure_not_capacity_locked"),
    ("mcp_server.tools._helpers", "ensure_not_capacity_locked"),
)


@pytest.fixture(autouse=True)
def _capacity_gated_routes_need_a_session(monkeypatch):
    """Run the capacity-lock check only against a session (#1941, #1948).

    ``tests/api/test_capacity_lock_routes.py`` and
    ``tests/services/test_permission_capacity_policy.py`` patch each name with
    a raising mock to pin where the check sits; that patch wins over this one.
    """
    import importlib

    for module_name, attr in _CAPACITY_GATED_ROUTES:
        module = importlib.import_module(module_name)
        real = getattr(module, attr)

        async def _gated(db, *args, _real=real, **kwargs):
            if isinstance(db, AsyncSession):
                await _real(db, *args, **kwargs)

        monkeypatch.setattr(module, attr, _gated)


@pytest.fixture(autouse=True)
def _bearer_limits_need_a_session(monkeypatch):
    """Count an API key's or access token's request only with a real session.

    The REST dependencies read the plan of the caller's workspace with one
    statement on the request's session. Unit tests drive them with mocks that
    answer a scripted sequence, which that statement would consume. The rules
    run on real sessions in ``tests/integration/test_request_limits_db.py``.
    """
    from unittest.mock import Mock

    import auth.dependencies as dependencies

    real = dependencies.limit_bearer_request

    async def _gated(request, db, *args, **kwargs):
        if isinstance(db, AsyncSession) and not isinstance(db, Mock):
            await real(request, db, *args, **kwargs)

    monkeypatch.setattr(dependencies, "limit_bearer_request", _gated)


@pytest.fixture(autouse=True)
def _request_limit_counts_of_one_test(request, monkeypatch):
    """Count requests against the limits per test, in memory.

    The counters are per account and minute in Redis. Route tests share a few
    account ids, so with a database and Redis at hand the requests of earlier
    tests in the same minute would use up the limit of a later one. The limits
    themselves stay on. The tests in ``tests/integration`` count in Redis.
    """
    if _TESTS_DIR / "integration" in Path(str(request.node.path)).resolve().parents:
        return
    from services import request_limits

    counts: dict[str, int] = {}

    async def _add(key: str, amount: int, ttl: int | None = None) -> int:
        counts[key] = counts.get(key, 0) + amount
        return counts[key]

    async def _increment(key: str, ttl: int | None = None) -> int:
        return await _add(key, 1, ttl)

    async def _read(key: str) -> int:
        return counts.get(key, 0)

    monkeypatch.setattr(request_limits, "increment_counter", _increment)
    monkeypatch.setattr(request_limits, "incrby_counter", _add)
    monkeypatch.setattr(request_limits, "read_counter", _read)


@pytest.fixture
def request_limits_reported(monkeypatch):
    """``REQUEST_LIMITS_MODE=report``: for tests of another rule whose account
    sends more requests than the limits of a Free workspace."""
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "request_limits_mode", "report")


@pytest.fixture(autouse=True)
def _clear_pricing_cache():
    """Reset the process-local ``llm_pricing`` cache around every test (#713).

    ``LLMPricingService`` caches resolved prices in a module-global ``TTLCache``
    for the recall hot path. Without clearing it between tests, a pricing row
    seeded by one test would leak into another that seeds a different price for
    the same ``(provider, model, unit_type, date)`` key — making cost
    assertions order-dependent. Cheap (a dict clear) so applied unconditionally.
    """
    from services.llm_pricing_service import clear_pricing_cache

    clear_pricing_cache()
    yield
    clear_pricing_cache()


@pytest.fixture(autouse=True)
def _clear_access_event_deny_state():
    """Reset the access-event deny cap and the request's deny claim (#3165).

    Both are process-local: the per-account cap would otherwise fill up across
    tests that share fixture ids, and the claim would carry over between tests
    run in one context.
    """
    from services.memory_access_event_writer import clear_deny_state

    clear_deny_state()
    yield
    clear_deny_state()


@pytest.fixture(autouse=True)
def _clear_vocabulary_cache():
    """Reset the process-local write-lint tag vocabulary cache around every test (#1512).

    ``fetch_vocabulary_cached`` keeps a module-global ``TTLCache`` keyed by
    (workspace, context, scope). Without clearing it, a vocabulary mocked by one
    test would be served as a cache hit to a later test using the same fixture
    ids, making lint assertions order-dependent. Cheap (a dict clear).
    """
    from services.tag_resolution import clear_vocabulary_cache

    clear_vocabulary_cache()
    yield
    clear_vocabulary_cache()


@pytest.fixture(autouse=True)
def _clear_self_hosted_reachability_cache():
    """Reset the process-local self-hosted probe cache around every test (#2049).

    ``ensure_self_hosted_reachable`` remembers a successful ``/v1/models`` probe
    per base URL; without clearing it, one test's mocked success would skip
    another test's probe. Cheap (a dict clear).
    """
    from services.llm_providers.self_hosted_provider import (
        clear_self_hosted_reachability_cache,
    )

    clear_self_hosted_reachability_cache()
    yield
    clear_self_hosted_reachability_cache()


@pytest.fixture
def no_identity_links():
    """No account is linked to another (#1784, #1807).

    The link-set lookups run one more ``db.execute`` than the scripted mock
    sessions of many unit modules expect: a private recall resolves the
    caller's link set, a private-context mismatch asks whether two ids are
    linked, a private tag vocabulary is keyed by the link set. Modules that
    script their sessions opt in with
    ``pytestmark = pytest.mark.usefixtures("no_identity_links")``.
    Real link behaviour is covered against Postgres in
    ``tests/integration/test_identity_links_db.py``.
    """
    from unittest.mock import patch

    async def only_self(_db, user_id):
        return frozenset({user_id})

    async def not_linked(_db, user_id, other_user_id):
        return other_user_id is not None and user_id == other_user_id

    with (
        patch("services.search_service.linked_user_ids", only_self),
        patch("services.tag_resolution.linked_user_ids", only_self),
        patch("services.permission_service.is_same_owner", not_linked),
        # The private-context gates ask through ``opens_private_context``.
        patch("services.identity_link_service.is_same_owner", not_linked),
    ):
        yield


def pytest_configure(config: pytest.Config) -> None:
    """Validate asyncio_default_test_loop_scope matches fixture loop scope.

    Session-scoped fixtures (async_engine, db_session) require session-scoped loops.
    Configure via pyproject.toml: asyncio_default_test_loop_scope = "session"
    """
    try:
        scope = config.getini("asyncio_default_test_loop_scope")
    except ValueError:
        return
    if scope != "session":
        raise pytest.UsageError(
            "asyncio_default_test_loop_scope must be 'session' in pyproject.toml "
            "to match session-scoped async fixtures (async_engine, db_session)."
        )


_E2E_DIR = Path(__file__).parent / "e2e"


def _e2e_explicitly_requested(config: pytest.Config) -> bool:
    """True only when the caller deliberately opted into the e2e suite.

    Opt-in signals: a CLI path under ``tests/e2e`` (how ``make test-e2e``
    invokes pytest), an ``-m e2e`` marker selection, or ``RUN_E2E=1``.
    """
    if os.environ.get("RUN_E2E"):
        return True
    markexpr = config.getoption("markexpr", default="") or ""
    if "e2e" in markexpr:
        return True
    return any("e2e" in str(arg) for arg in config.invocation_params.args)


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Keep the Playwright e2e suite out of in-process unit/integration runs.

    ``tests/e2e`` drives Playwright's *sync* API (``sync_playwright()`` in
    ``tests/e2e/conftest.py``), which runs its own asyncio event loop on the
    main thread. The rest of the suite shares a single session-scoped loop
    (``asyncio_default_test_loop_scope = "session"``). Mixing the two in one
    process leaves Playwright's loop current, so every ``pytest-asyncio`` test
    collected after ``tests/e2e`` dies with
    ``RuntimeError: Runner.run() cannot be called from a running event loop``.

    The Makefile targets already pass ``--ignore=tests/e2e``, but a bare
    ``pytest`` / ``pytest tests/`` (``testpaths = ["tests"]``) would otherwise
    pull e2e in and produce ~1000 misleading failures. Skip the e2e subtree
    unless it is explicitly requested (see ``_e2e_explicitly_requested``).
    """
    if collection_path != _E2E_DIR and _E2E_DIR not in collection_path.parents:
        return None  # not an e2e path — defer to default collection
    if _e2e_explicitly_requested(config):
        return None
    return True


# Test database URL — default to localhost (Docker port-mapped)
TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://kagura:kagura_dev_password@localhost:5432/kagura_test",
)


def _test_database_required() -> bool:
    """Whether this run must have a usable test database (``REQUIRE_TEST_DATABASE=1``)."""
    return os.environ.get("REQUIRE_TEST_DATABASE") == "1"


def _test_database_unavailable(error: BaseException) -> NoReturn:
    """End the ``async_engine`` setup: skip, or fail when the database is required.

    The unit job and a local run without Postgres skip every ``db_session``
    test. A job whose whole point is those tests sets
    ``REQUIRE_TEST_DATABASE=1`` so that a schema the database rejects turns
    it red instead of green-by-skip (#1885).
    """
    if _test_database_required():
        pytest.fail(
            f"Test database not usable but REQUIRE_TEST_DATABASE=1: {error}",
            pytrace=False,
        )
    pytest.skip(f"Test database not available: {error}")


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def async_engine():
    """Create async engine for tests.

    Skips if the DB is unavailable, or fails under ``REQUIRE_TEST_DATABASE=1``.
    """
    engine = create_async_engine(
        TEST_DATABASE_URL,
        poolclass=NullPool,
        echo=False,
    )

    try:
        async with engine.begin() as conn:
            await conn.run_sync(AuthBase.metadata.create_all)
            await conn.run_sync(MemoryBase.metadata.create_all)
            await conn.execute(
                text(
                    "INSERT INTO oauth_token_storage (id, mode) VALUES (1, 'hashed') ON CONFLICT (id) DO NOTHING"
                )
            )
    except Exception as e:
        await engine.dispose()
        _test_database_unavailable(e)

    yield engine

    # Cleanup
    try:
        async with engine.begin() as conn:
            await conn.run_sync(MemoryBase.metadata.drop_all)
            await conn.run_sync(AuthBase.metadata.drop_all)
    except Exception:
        pass  # Ignore cleanup errors
    finally:
        await engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def db_session(async_engine) -> AsyncGenerator[AsyncSession, None]:
    """Create database session for tests."""
    async_session_maker = async_sessionmaker(
        async_engine,
        class_=AsyncSession,
        expire_on_commit=False,
    )

    async with async_session_maker() as session:
        try:
            yield session
        finally:
            try:
                await session.rollback()
            except Exception:
                pass  # Ignore rollback errors
            try:
                await session.close()
            except Exception:
                pass  # Ignore close errors


@pytest_asyncio.fixture
async def acting_accounts(async_engine):
    """Real ``users`` rows for the actor ids a test passes to admin writes (#3198).

    An admin write that records its actor locks the actor's ``users`` row
    first and refuses an id with no account (``SYSADMIN-005``). ``role``
    defaults to ``user`` so the row does not count as a remaining system
    admin in a test about the admin protections. The rows this fixture
    created are deleted afterwards.
    """
    from uuid import uuid4

    from sqlalchemy import delete, select

    from models.auth import User

    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    created: list[str] = []

    async def _make(*user_ids: str, role: str = "user") -> None:
        async with maker() as session:
            existing = set(
                (
                    await session.execute(select(User.user_id).where(User.user_id.in_(user_ids)))
                ).scalars()
            )
            for user_id in user_ids:
                if user_id in existing:
                    continue
                session.add(
                    User(
                        user_id=user_id,
                        email=f"actor-{uuid4().hex[:12]}@example.com",
                        role=role,
                    )
                )
                created.append(user_id)
            await session.commit()

    yield _make

    if created:
        async with maker() as session:
            await session.execute(delete(User).where(User.user_id.in_(created)))
            await session.commit()


@pytest.fixture
def fernet_api_key_secret(monkeypatch) -> str:
    """A fresh Fernet key as ``API_KEY_SECRET``, with a new encryptor (#2239).

    ``utils.encryption.get_encryptor`` reads the key from the cached settings,
    which a test must not rebuild (see the check at the top of this module):
    patch the cached instance and drop the encryptor singleton. ``monkeypatch``
    restores both, the previous encryptor included.
    """
    from cryptography.fernet import Fernet

    import utils.encryption as enc_module
    from config.settings import get_settings

    key = Fernet.generate_key().decode()
    monkeypatch.setattr(get_settings(), "api_key_secret", key)
    monkeypatch.setattr(enc_module, "_encryptor", None)
    return key


# Non-async fixtures for simple data
@pytest_asyncio.fixture
def test_user_id() -> str:
    """Test user ID."""
    return "test_user_123"


@pytest_asyncio.fixture
def test_memory_data() -> dict:
    """Test memory data."""
    return {
        "summary": "テストメモリー：認証エラー修正",
        "context_summary": "ユーザーからログイン失敗の報告があり、調査を開始。",
        "content": "auth.pyのverify_token関数にexpired_atの検証を追加",
        "details": {"code_diff": "...", "test_results": "All tests passed"},
        "type": "code",
        "importance": 0.8,
        "confidence": 1.0,
        "tags": ["python", "authentication"],
        "context": {"context_id": "test-context", "file_path": "auth.py"},
    }


@pytest.fixture(autouse=True)
def _erasure_fences_need_a_session(monkeypatch):
    """Keep scripted unit DBs at their prior seam; real PG tests exercise fences.

    Like _capacity_gate_needs_a_session, these guards run unchanged against
    actual sessions (and explicit AsyncSession specs) instead of consuming a
    bare MagicMock's unrelated scripted result sequence.
    """
    from services import erasure_write_guard, vector_erasure

    def gate(module, name, default):
        real = getattr(module, name)

        async def guarded(db, *args, **kwargs):
            if isinstance(db, AsyncSession):
                return await real(db, *args, **kwargs)
            return default

        monkeypatch.setattr(module, name, guarded)

    gate(erasure_write_guard, "hold_remember_author", None)
    gate(erasure_write_guard, "hold_acting_admin", None)
    gate(erasure_write_guard, "lock_merge_contexts", None)
    gate(vector_erasure, "embedding_author_current", True)
    gate(vector_erasure, "reconcile_erased_writer", False)
    gate(vector_erasure, "has_vector_erasure_scope", False)


@pytest.fixture(autouse=True)
def _keyword_stats_need_a_session(monkeypatch):
    """#2984: the keyword averages are read from a real session only.

    The point writers read the context's averages (one SELECT, cached). Like
    _erasure_fences_need_a_session, a scripted unit DB (a bare MagicMock)
    keeps its prior statement sequence: it gets no averages (each field
    weighted with its own length). Actual sessions and ``AsyncSession`` specs
    run the real read (tests/services/test_keyword_stats.py, the DB tests).
    """
    from services import keyword_stats, resource_indexer
    from utils.sparse_vector import MemoryFieldStats

    real_memory = keyword_stats.memory_field_stats
    real_resource = keyword_stats.resource_fulltext_avgdl

    async def memory_stats(db, *args, **kwargs):
        if isinstance(db, AsyncSession):
            return await real_memory(db, *args, **kwargs)
        return MemoryFieldStats()

    async def resource_avgdl(db, *args, **kwargs):
        if isinstance(db, AsyncSession):
            return await real_resource(db, *args, **kwargs)
        return None

    monkeypatch.setattr(keyword_stats, "memory_field_stats", memory_stats)
    monkeypatch.setattr(keyword_stats, "resource_fulltext_avgdl", resource_avgdl)
    monkeypatch.setattr(resource_indexer, "resource_fulltext_avgdl", resource_avgdl)
    keyword_stats.clear_keyword_stats_cache()


class SignInSink:
    """The rows ``services.sign_in_records`` wrote in a test (#3164).

    ``rows`` are the inserted ``AuditLog`` objects (each with its fake id),
    ``updates`` the ``(row id, metadata, count)`` of each count raise, and
    ``redis`` the coalescing counters and row keys, ``real`` the seams the
    fixture replaced.
    """

    def __init__(self) -> None:
        self.rows: list = []
        self.updates: list[tuple[int, dict, int]] = []
        self.redis: dict[str, str] = {}
        self.real: dict = {}

    def actions(self) -> list[str]:
        return [row.action for row in self.rows]

    def of(self, action: str) -> list:
        return [row for row in self.rows if row.action == action]


@pytest.fixture(autouse=True)
def sign_in_sink(monkeypatch) -> SignInSink:
    """Sign-in rows go to memory unless a test asks for the database (#3164).

    The sign-in routes write their rows in a session of their own
    (``sign_in_records._insert``), and their coalescing counters in Redis.
    Hundreds of route tests stub the database and Redis piecemeal; without
    this, each sign-in they drive would open a real session. A test reads
    what was written from this fixture, or uses ``sign_in_records_db`` to
    write into its ``db_session``.
    """
    from services import sign_in_records

    sink = SignInSink()

    async def insert(row):
        row.id = len(sink.rows) + 1
        sink.rows.append(row)
        return row.id

    async def raise_count(row_id, metadata, count):
        sink.updates.append((row_id, metadata, count))
        row = sink.rows[row_id - 1]
        stored = (row.user_metadata or {}).get("count")
        if stored is None or stored < count:
            row.user_metadata = metadata

    async def incr(key):
        value = int(sink.redis.get(key, "0")) + 1
        sink.redis[key] = str(value)
        return value

    async def incr_by(key, amount):
        value = int(sink.redis.get(key, "0")) + amount
        sink.redis[key] = str(value)
        return value

    async def take(key):
        return int(sink.redis.pop(key, "0"))

    async def get(key):
        return sink.redis.get(key)

    async def set_(key, value):
        sink.redis[key] = value

    async def claim(key):
        if key in sink.redis:
            return False
        sink.redis[key] = sign_in_records._PENDING
        return True

    async def release(key):
        sink.redis.pop(key, None)

    async def inline(job):
        await job()

    # The real seams, for a test that runs them against a fake Redis.
    sink.real = {
        name: getattr(sign_in_records, name)
        for name in (
            "_insert",
            "_raise_count",
            "_incr",
            "_incr_by",
            "_take",
            "_get",
            "_set",
            "_claim",
            "_release",
            "_schedule",
        )
    }
    monkeypatch.setattr(sign_in_records, "_insert", insert)
    monkeypatch.setattr(sign_in_records, "_raise_count", raise_count)
    monkeypatch.setattr(sign_in_records, "_incr", incr)
    monkeypatch.setattr(sign_in_records, "_incr_by", incr_by)
    monkeypatch.setattr(sign_in_records, "_take", take)
    monkeypatch.setattr(sign_in_records, "_get", get)
    monkeypatch.setattr(sign_in_records, "_set", set_)
    monkeypatch.setattr(sign_in_records, "_claim", claim)
    monkeypatch.setattr(sign_in_records, "_release", release)
    # The writes run inline: a test reads its rows right after the call.
    # ``sign_in_records._run_later`` is the real scheduler.
    monkeypatch.setattr(sign_in_records, "_schedule", inline)
    return sink


@pytest.fixture
def sign_in_records_db(monkeypatch, db_session, sign_in_sink):
    """Write sign-in rows into ``db_session`` (counters stay in memory)."""
    from services import sign_in_records

    async def insert(row):
        return await sign_in_records._insert_in(db_session, row)

    async def raise_count(row_id, metadata, count):
        await sign_in_records._update_count(db_session, row_id, metadata, count)

    monkeypatch.setattr(sign_in_records, "_insert", insert)
    monkeypatch.setattr(sign_in_records, "_raise_count", raise_count)
    return db_session
