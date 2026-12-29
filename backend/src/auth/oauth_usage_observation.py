"""Aggregate counters for OAuth Bearer requests: accepted (#3356) and refused (#3361).

Operators can see how OAuth Bearer access tokens are used on the REST API
and on the MCP endpoint: which kind of client presents them, on which route
family, whether the token is bound to a resource (RFC 8707 audience) and
whether it names a ``memory:*`` scope. Acceptance rules are not part of this
module and do not change with it.

The request path only calls ``observe_oauth_accept`` (MCP) or the pair
``note_accepted_oauth_token`` / ``observe_rest_oauth_accept`` (REST). Each is
synchronous, does no I/O, and guards its whole body, so it cannot raise and
cannot change a response. It adds one to an in-process table keyed by
``(route_family, client_id, audience_class, scope_class)``. The table holds
at most ``MAX_KEYS`` keys; a request with a new key after that is counted in
an overflow bucket that carries no client id.

A background task (``OAuthUsageObserver``, one per process, started in the
API lifespan only with ``OAUTH_USAGE_OBSERVATION_ENABLED=true``) takes the
table every ``FLUSH_INTERVAL_SECONDS``, resolves the client ids to classes
with one read of ``oauth_clients`` on a session of its own, and writes one
``oauth_bearer_usage`` log event per ``(route_family, client_class,
audience_class, scope_class)``, with ``count`` and ``window_seconds``. The
client ids are dropped after that. A failed window (database down, timeout)
is dropped and reported with one warning that carries the exception type and
the number of requests not reported; the next window is unaffected.

The unit is an authenticated HTTP request, not a tool call: ``GET`` and
``DELETE`` on the MCP endpoint are counted, a JSON-RPC batch is one. A
request refused for authorization after its token was accepted is counted.
API keys, web sessions, identity tokens of the OpenID provider, rejected
tokens and tokens bound to another resource on MCP are not counted as
accepted.

Two refusals have a count of their own, kept apart from the accepted
requests: ``audience_mismatch`` (MCP: the token is bound to another
resource) and ``wrong_namespace`` (REST or MCP: the bearer has the shape of
an identity-provider access token, was looked up as an OAuth access token and
was not found). ``observe_oauth_refusal`` and
``observe_wrong_namespace_bearer`` follow the same rules as the hooks above:
they run after the refusal is decided and do not change it. The same task
writes one ``oauth_bearer_refusal`` event per ``(route_family, reason,
client_class)`` with ``count`` and ``window_seconds``; ``wrong_namespace``
has no ``client_class``, because such a token belongs to no OAuth client. A
failed window adds ``dropped_refusals`` to its warning when it had any.

Never part of an event: the token or its digest, the token row id, the
resource value, the client id or name, the user id or email, a workspace or
context id, the address, the user agent, the path, the scope string.

Counts are process-local: sum the events of all API processes. A process
that stops without its lifespan shutdown loses its last window.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from auth import mcp_resource
from auth.deployment_clients import DEPLOYMENT_PROVIDER
from auth.oauth_registration_clients import OPERATOR_REGISTERED_PROVIDER
from utils.logger import get_logger

logger = get_logger(__name__)

ROUTE_FAMILIES = ("rest", "mcp")
# The classes of ``auth.mcp_resource.audience_class``, the one classifier.
AUDIENCE_CLASSES = mcp_resource.AUDIENCE_CLASSES
SCOPE_CLASSES = ("memory", "no_memory")
CLIENT_CLASSES = (
    "deployment",
    "cli_seeded",
    "dcr_operator",
    "dcr_builtin",
    "user_created",
    "legacy_unowned",
    "unknown",
)
# ``client_class`` of the requests counted after the table was full.
OVERFLOW_CLIENT_CLASS = "overflow"

_WRONG_NAMESPACE = "wrong_namespace"
REFUSAL_REASONS = ("audience_mismatch", _WRONG_NAMESPACE)

# The shape of an identity-provider access token (``auth.oidc_server`` issues
# it, ``auth.oidc_bearer`` accepts it): a fixed prefix and 43 characters.
IDENTITY_ACCESS_TOKEN_PREFIX = "kmc_oidc_at_"  # noqa: S105 - a public prefix, not a token
IDENTITY_ACCESS_TOKEN_LENGTH = 55

# The public client the seed migration inserts
# (``alembic/versions/e10_624_seed_kagura_cli_client.py``).
CLI_SEEDED_CLIENT_ID = "kagura-cli"
_CUSTOM_PROVIDER = "custom"

MAX_KEYS = 2048
FLUSH_INTERVAL_SECONDS = 60.0
RESOLVE_TIMEOUT_SECONDS = 5.0
_RESOLVE_CHUNK = 500

_SCOPE_SEPARATORS = re.compile(r"[\s,]+")


# ============================================================================
# Classifiers
# ============================================================================


def classify_audience(resource: object) -> str:
    """The audience class of a token's stored ``resource``.

    The class is the one ``auth.mcp_resource.audience_class`` gives, so a
    count names an audience the way the validators do.

    Args:
        resource: The stored value, or ``None``.

    Returns:
        ``none`` for a token bound to no resource, ``mcp`` for any form of
        this server's MCP resource, ``surface`` for the value that names the
        REST API and the MCP endpoint together, ``other`` for everything else.
    """
    return mcp_resource.audience_class(resource)


def classify_scope(scope: object) -> str:
    """Whether a stored scope string names a ``memory:*`` scope.

    REST refuses a token that names none; MCP falls back to the scope its
    client registered. Without this split the two route families cannot be
    compared.

    Args:
        scope: The stored scope string (space- or comma-separated), or ``None``.

    Returns:
        ``memory`` or ``no_memory``.
    """
    if not isinstance(scope, str):
        return "no_memory"
    for name in _SCOPE_SEPARATORS.split(scope):
        if name.startswith("memory:"):
            return "memory"
    return "no_memory"


@dataclass(frozen=True)
class ClientFacts:
    """The columns of an ``oauth_clients`` row that decide its class."""

    client_id: str
    provider: str | None
    owner_id: str | None
    token_endpoint_auth_method: str | None


def classify_client(facts: ClientFacts | None) -> str:
    """The class of an OAuth client.

    In order: ``deployment`` (defined in the deployment's settings),
    ``cli_seeded`` (the seeded public client: its fixed id together with the
    ``none`` token endpoint method, because the seed keeps a row that already
    had that id), ``dcr_operator`` (registered dynamically from an
    operator-added entry), ``user_created`` (has an owner), ``dcr_builtin``
    (ownerless, a recognised provider), ``legacy_unowned`` (ownerless, no
    recognised provider).

    Args:
        facts: The client's columns, or ``None`` when no row was found.

    Returns:
        One of ``CLIENT_CLASSES``; ``unknown`` without a row.
    """
    if facts is None:
        return "unknown"
    if facts.provider == DEPLOYMENT_PROVIDER:
        return "deployment"
    public = facts.token_endpoint_auth_method == "none"  # noqa: S105 - an RFC 7591 method name
    if facts.client_id == CLI_SEEDED_CLIENT_ID and public:
        return "cli_seeded"
    if facts.provider == OPERATOR_REGISTERED_PROVIDER:
        return "dcr_operator"
    if facts.owner_id is not None:
        return "user_created"
    if facts.provider and facts.provider != _CUSTOM_PROVIDER:
        return "dcr_builtin"
    return "legacy_unowned"


def has_identity_token_shape(token: object) -> bool:
    """Whether a bearer value looks like an identity-provider access token.

    A prefix and length check. It says nothing about the token being live, and
    nothing is decided by it except what is counted.

    Args:
        token: The bearer value.

    Returns:
        True for the prefix and length of an identity-provider access token.
    """
    return (
        isinstance(token, str)
        and len(token) == IDENTITY_ACCESS_TOKEN_LENGTH
        and token.startswith(IDENTITY_ACCESS_TOKEN_PREFIX)
    )


# ============================================================================
# Counter and flusher
# ============================================================================

_CountKey = tuple[str, str | None, str, str]
_ClassKey = tuple[str, str, str, str]
_RefusalKey = tuple[str, str, str | None]


class OAuthUsageObserver:
    """The in-process counter and the task that reports it."""

    def __init__(
        self,
        *,
        session_factory: Callable[[], Any],
        flush_interval: float = FLUSH_INTERVAL_SECONDS,
        resolve_timeout: float = RESOLVE_TIMEOUT_SECONDS,
        max_keys: int = MAX_KEYS,
    ) -> None:
        self._session_factory = session_factory
        self._flush_interval = flush_interval
        self._resolve_timeout = resolve_timeout
        self._max_keys = max_keys
        self._counts: dict[_CountKey, int] = {}
        # (route_family, audience_class, scope_class): bounded by the classes.
        self._overflow: dict[tuple[str, str, str], int] = {}
        # (route_family, reason, client_id), at most ``max_keys`` entries as well.
        self._refusals: dict[_RefusalKey, int] = {}
        # (route_family, reason): bounded by the reasons.
        self._refusal_overflow: dict[tuple[str, str], int] = {}
        self._window_started = time.monotonic()
        self._task: asyncio.Task[None] | None = None
        self._stop: asyncio.Event | None = None

    # ------------------------------------------------------------------
    # Request path
    # ------------------------------------------------------------------

    def record(
        self, route_family: object, client_id: object, resource: object, scope: object
    ) -> None:
        """Count one accepted request. No I/O; the caller guards exceptions."""
        if route_family not in ROUTE_FAMILIES:
            return
        family = str(route_family)
        audience = classify_audience(resource)
        scope_class = classify_scope(scope)
        key: _CountKey = (
            family,
            client_id if isinstance(client_id, str) else None,
            audience,
            scope_class,
        )
        counts = self._counts
        current = counts.get(key)
        if current is not None:
            counts[key] = current + 1
        elif len(counts) < self._max_keys:
            counts[key] = 1
        else:
            bucket = (family, audience, scope_class)
            self._overflow[bucket] = self._overflow.get(bucket, 0) + 1

    def record_refusal(self, route_family: object, reason: object, client_id: object) -> None:
        """Count one refused request. No I/O; the caller guards exceptions."""
        if route_family not in ROUTE_FAMILIES or reason not in REFUSAL_REASONS:
            return
        bucket = (str(route_family), str(reason))
        key: _RefusalKey = (*bucket, client_id if isinstance(client_id, str) else None)
        refusals = self._refusals
        current = refusals.get(key)
        if current is not None:
            refusals[key] = current + 1
        elif len(refusals) < self._max_keys:
            refusals[key] = 1
        else:
            self._refusal_overflow[bucket] = self._refusal_overflow.get(bucket, 0) + 1

    def pending(self) -> int:
        """Accepted requests counted and not yet reported."""
        return sum(self._counts.values()) + sum(self._overflow.values())

    def pending_refusals(self) -> int:
        """Refused requests counted and not yet reported."""
        return sum(self._refusals.values()) + sum(self._refusal_overflow.values())

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the reporting task on the running loop."""
        if self._task is None:
            # Raises without a running loop, before the coroutine is created.
            loop = asyncio.get_running_loop()
            self._stop = asyncio.Event()
            self._window_started = time.monotonic()
            self._task = loop.create_task(self._run(), name="oauth_usage_observer")

    async def stop(self, timeout: float = 5.0) -> None:
        """Report the last window within ``timeout``; what is left is lost."""
        task, self._task = self._task, None
        if task is None:
            return
        if self._stop is not None:
            self._stop.set()
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except TimeoutError:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        except Exception as exc:  # noqa: BLE001 - shutdown must finish
            logger.warning("oauth_bearer_usage_observer_failed", error_type=type(exc).__name__)

    async def _run(self) -> None:
        stop = self._stop
        if stop is None:
            return
        while True:
            try:
                await asyncio.wait_for(stop.wait(), timeout=self._flush_interval)
            except TimeoutError:
                # The window elapsed without a stop request: flush and wait again.
                pass
            await self.flush()
            if stop.is_set():
                return

    # ------------------------------------------------------------------
    # Reporting
    # ------------------------------------------------------------------

    async def flush(self) -> None:
        """Report the window that just ended and start the next one. Never raises."""
        # Taken with no await in between: a request counts in exactly one window.
        counts, self._counts = self._counts, {}
        overflow, self._overflow = self._overflow, {}
        refusals, self._refusals = self._refusals, {}
        refusal_overflow, self._refusal_overflow = self._refusal_overflow, {}
        now = time.monotonic()
        window_seconds = max(0, round(now - self._window_started))
        self._window_started = now
        if not (counts or overflow or refusals or refusal_overflow):
            return
        try:
            seen = {key[1] for key in counts} | {key[2] for key in refusals}
            client_ids = sorted(client_id for client_id in seen if client_id is not None)
            facts: dict[str, ClientFacts] = {}
            if client_ids:
                facts = await asyncio.wait_for(
                    self._resolve(client_ids), timeout=self._resolve_timeout
                )
            folded: dict[_ClassKey, int] = {}
            for (family, client_id, audience, scope_class), count in counts.items():
                client_class = classify_client(
                    facts.get(client_id) if client_id is not None else None
                )
                class_key = (family, client_class, audience, scope_class)
                folded[class_key] = folded.get(class_key, 0) + count
            for (family, audience, scope_class), count in overflow.items():
                class_key = (family, OVERFLOW_CLIENT_CLASS, audience, scope_class)
                folded[class_key] = folded.get(class_key, 0) + count
            for family, client_class, audience, scope_class in sorted(folded):
                logger.info(
                    "oauth_bearer_usage",
                    route_family=family,
                    client_class=client_class,
                    audience_class=audience,
                    scope_class=scope_class,
                    count=folded[(family, client_class, audience, scope_class)],
                    window_seconds=window_seconds,
                )
            self._report_refusals(refusals, refusal_overflow, facts, window_seconds)
        except Exception as exc:  # noqa: BLE001 - a failed window is dropped, never raised
            try:
                refused = sum(refusals.values()) + sum(refusal_overflow.values())
                logger.warning(
                    "oauth_bearer_usage_flush_failed",
                    # The type only: a database error message can quote a statement.
                    error_type=type(exc).__name__,
                    dropped=sum(counts.values()) + sum(overflow.values()),
                    **({"dropped_refusals": refused} if refused else {}),
                )
            except Exception:  # noqa: BLE001, S110 - reporting the failure failed; nothing to add
                pass

    @staticmethod
    def _report_refusals(
        refusals: dict[_RefusalKey, int],
        overflow: dict[tuple[str, str], int],
        facts: dict[str, ClientFacts],
        window_seconds: int,
    ) -> None:
        """One event per route family, reason and client class of a window."""
        folded: dict[tuple[str, str, str], int] = {}

        def add(family: str, reason: str, client_class: str, count: int) -> None:
            # A token of the other namespace has no OAuth client to classify.
            key = (family, reason, "" if reason == _WRONG_NAMESPACE else client_class)
            folded[key] = folded.get(key, 0) + count

        for (family, reason, client_id), count in refusals.items():
            known = facts.get(client_id) if client_id is not None else None
            add(family, reason, classify_client(known), count)
        for (family, reason), count in overflow.items():
            add(family, reason, OVERFLOW_CLIENT_CLASS, count)
        for (family, reason, client_class), count in sorted(folded.items()):
            logger.info(
                "oauth_bearer_refusal",
                route_family=family,
                reason=reason,
                **({"client_class": client_class} if client_class else {}),
                count=count,
                window_seconds=window_seconds,
            )

    async def _resolve(self, client_ids: list[str]) -> dict[str, ClientFacts]:
        """The class-deciding columns of ``client_ids``, in a session of its own."""
        from sqlalchemy import select

        from models.auth import OAuth2Client

        facts: dict[str, ClientFacts] = {}
        async with self._session_factory() as session:
            for start in range(0, len(client_ids), _RESOLVE_CHUNK):
                chunk = client_ids[start : start + _RESOLVE_CHUNK]
                rows = await session.execute(
                    select(
                        OAuth2Client.client_id,
                        OAuth2Client.provider,
                        OAuth2Client.owner_id,
                        OAuth2Client.token_endpoint_auth_method,
                    ).where(OAuth2Client.client_id.in_(chunk))
                )
                for row in rows:
                    facts[row.client_id] = ClientFacts(
                        client_id=row.client_id,
                        provider=row.provider,
                        owner_id=row.owner_id,
                        token_endpoint_auth_method=row.token_endpoint_auth_method,
                    )
        return facts


# ============================================================================
# The process's observer and the request-path hooks
# ============================================================================

_observer: OAuthUsageObserver | None = None

# REST: the accepted token's (client_id, resource), set where the token row is
# in hand (``auth.oauth2_bearer.verify_oauth_bearer_token``) and taken where
# the request is accepted (``auth.dependencies``). Nothing else reads it.
_noted_rest_token: ContextVar[tuple[object, object] | None] = ContextVar(
    "oauth_usage_noted_rest_token", default=None
)


def get_oauth_usage_observer() -> OAuthUsageObserver | None:
    """This process's observer, or ``None`` while the observation is off."""
    return _observer


def observe_oauth_accept(
    route_family: str, client_id: object, resource: object, scope: object
) -> None:
    """Count one request accepted with an OAuth Bearer access token.

    Synchronous, no I/O, never raises; does nothing while the observation is
    off.

    Args:
        route_family: ``rest`` or ``mcp``.
        client_id: The token's client id (resolved to a class later, never emitted).
        resource: The token's stored resource, or ``None`` (only its class is kept).
        scope: The token's stored scope string, or ``None`` (only its class is kept).
    """
    try:
        observer = _observer
        if observer is None:
            return
        observer.record(route_family, client_id, resource, scope)
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def observe_oauth_refusal(route_family: str, reason: str, client_id: object = None) -> None:
    """Count one request whose OAuth Bearer token was refused for ``reason``.

    Synchronous, no I/O, never raises; does nothing while the observation is
    off. Called after the refusal is decided.

    Args:
        route_family: ``rest`` or ``mcp``.
        reason: One of ``REFUSAL_REASONS``.
        client_id: The token's client id, if it has one (resolved to a class
            later, never emitted).
    """
    try:
        observer = _observer
        if observer is None:
            return
        observer.record_refusal(route_family, reason, client_id)
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def observe_wrong_namespace_bearer(route_family: str, token: object) -> None:
    """Count a bearer that is not an OAuth access token but has an identity token's shape.

    Called where the OAuth lookup missed. The token is only compared with the
    shape: it is not kept and is no part of a key. Never raises.

    Args:
        route_family: ``rest`` or ``mcp``.
        token: The bearer value of the refused request.
    """
    try:
        if _observer is None:
            return
        if has_identity_token_shape(token):
            observe_oauth_refusal(route_family, _WRONG_NAMESPACE)
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def clear_noted_oauth_token() -> None:
    """Forget a token noted earlier in this context (REST, before verification). Never raises."""
    try:
        if _observer is not None:
            _noted_rest_token.set(None)
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def note_accepted_oauth_token(client_id: object, resource: object) -> None:
    """Keep the verified token's client id and resource for this request (REST). Never raises."""
    try:
        if _observer is not None:
            _noted_rest_token.set((client_id, resource))
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def observe_rest_oauth_accept(scope: object) -> None:
    """Count the REST request whose token was noted, once. Never raises.

    Args:
        scope: The token's stored scope string, or ``None``.
    """
    try:
        if _observer is None:
            return
        noted = _noted_rest_token.get()
        if noted is None:
            return
        _noted_rest_token.set(None)
        observe_oauth_accept("rest", noted[0], noted[1], scope)
    except Exception:  # noqa: BLE001, S110 - the request path must not fail
        pass


def start_oauth_usage_observation(
    *, session_factory: Callable[[], Any] | None = None
) -> OAuthUsageObserver | None:
    """Start the process's observer when ``OAUTH_USAGE_OBSERVATION_ENABLED`` is on.

    A failure to start is reported with one warning (the exception type only)
    and leaves the observation off: the counters never stop the API from
    starting.

    Args:
        session_factory: Session factory (the application's by default).

    Returns:
        The running observer, or ``None`` when the observation is off or
        could not be started.
    """
    global _observer
    from config.settings import get_settings

    if not get_settings().oauth_usage_observation_enabled:
        return None
    if _observer is not None:
        return _observer
    try:
        if session_factory is None:
            from db.base import _get_session_factory

            session_factory = _get_session_factory()
        observer = OAuthUsageObserver(session_factory=session_factory)
        observer.start()
    except Exception as exc:  # noqa: BLE001 - the API starts without the counters
        # The type only: a configuration error message can quote a connection URL.
        logger.warning("oauth_bearer_usage_observer_failed", error_type=type(exc).__name__)
        return None
    _observer = observer
    return observer


async def stop_oauth_usage_observation(timeout: float = 5.0) -> None:
    """Stop the process's observer (API shutdown), reporting its last window."""
    global _observer
    observer, _observer = _observer, None
    if observer is not None:
        await observer.stop(timeout=timeout)
