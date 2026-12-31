"""The audit reader token: a read-only service credential for the audit export (#3166).

``AUDIT_READER_TOKEN`` (and, during a rotation, ``AUDIT_READER_TOKEN_PREVIOUS``)
is what a log shipper presents as ``Authorization: Bearer <token>`` to page the
audit trails over HTTP. It is accepted by ``require_audit_export_principal``
only, and only ``GET /api/v1/audit/export`` uses that dependency (pinned by
``tests/api/test_system_admin_surface.py``, ``ADMIN_OR_READER_SURFACE``): every
other route authenticates against sessions, API keys or the system-admin gate
and refuses it.

It works in every ``SYSTEM_ADMIN_MODE`` (decision D-E of #3166): setting the
token is an explicit opt-in to one read-only route, so a deployment that turned
the admin surface off can still ship its audit trail. With the token unset,
``off`` stays absolute: 404 before any credential is read.

It is deployment-wide and not an account: no users row, no erasure subject. The
principal is ``audit_reader:<slot>`` (0 the current token, 1.. a previous one).
The token is compared in constant time (``hmac.compare_digest`` of SHA-256
digests, every candidate, no short-circuit) and never logged.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastapi import Depends, HTTPException, Request

import config.settings as _config_settings
from auth.dependencies import get_current_user_optional, require_admin
from auth.single_authorization import sole_authorization
from auth.system_admin_mode import credential_digest
from utils.logger import get_logger

if TYPE_CHECKING:
    from fastapi import FastAPI
    from fastapi.routing import RouteContext

logger = get_logger(__name__)

AUDIT_READER_PRINCIPAL_PREFIX: Final = "audit_reader:"
AUDIT_READER_PRINCIPAL_KIND: Final = "audit_reader"
_BEARER_PREFIX: Final = "Bearer "


def audit_reader_enabled() -> bool:
    """Whether ``AUDIT_READER_TOKEN`` is set on this process (settings only)."""
    return bool(_config_settings.get_settings().audit_reader_token)


def match_audit_reader_token(authorization: str | None) -> int | None:
    """The reader token slot an ``Authorization`` value carries, or None.

    The token only: ``verify_audit_reader_credential`` adds the client address
    rule. Every candidate is compared, so the time does not tell which one
    matched or whether any did.
    """
    settings = _config_settings.get_settings()
    current = settings.audit_reader_token
    if not current or authorization is None or not authorization.startswith(_BEARER_PREFIX):
        return None
    presented = credential_digest(authorization[len(_BEARER_PREFIX) :])
    matched: int | None = None
    for slot, candidate in enumerate((current, *settings.audit_reader_previous_tokens)):
        if hmac.compare_digest(presented, credential_digest(candidate)) and matched is None:
            matched = slot
    return matched


def verify_audit_reader_credential(
    authorization: str | None, client_host: str | None
) -> int | None:
    """The reader token slot the ``Authorization`` value presents, or None.

    None when ``AUDIT_READER_TOKEN`` is empty, the header is missing or not
    ``Bearer <value>`` (the scheme is case-sensitive, as for the service
    credential), or the value matches no token. Every candidate is compared,
    so the time does not tell which one matched or whether any did. A matching
    token from a client address outside ``AUDIT_READER_ALLOWED_CIDRS`` (when
    set) raises 404, the body an unknown path gets.

    Returns:
        0 for ``AUDIT_READER_TOKEN``, 1.. for an ``AUDIT_READER_TOKEN_PREVIOUS``
        entry, else None.
    """
    matched = match_audit_reader_token(authorization)
    if matched is None:
        return None
    networks = _config_settings.get_settings().audit_reader_allowed_networks
    if networks:
        from auth.observation_credentials import host_in_networks

        if not host_in_networks(client_host, networks):
            logger.warning("audit_reader_outside_allowed_networks", token_slot=matched)
            raise HTTPException(status_code=404, detail="Not Found")
    return matched


def build_audit_reader_principal(slot: int) -> dict[str, Any]:
    """The principal of a request that presented the reader token.

    ``user_id`` and ``email`` carry ``audit_reader:<slot>`` (never an address,
    never an account id); detection is by ``principal_kind``. ``role`` is not
    ``admin``, so a forgotten role check fails closed.
    """
    principal_id = f"{AUDIT_READER_PRINCIPAL_PREFIX}{slot}"
    return {
        "user_id": principal_id,
        "sub": principal_id,
        "email": principal_id,
        "name": principal_id,
        "role": AUDIT_READER_PRINCIPAL_KIND,
        "principal_kind": AUDIT_READER_PRINCIPAL_KIND,
        "current_workspace_id": None,
    }


def is_audit_reader_principal(principal: dict[str, Any] | None) -> bool:
    """True for the principal ``require_audit_export_principal`` builds for the token."""
    return principal is not None and principal.get("principal_kind") == AUDIT_READER_PRINCIPAL_KIND


async def require_audit_export_principal(
    request: Request,
    session_user: dict | None = Depends(get_current_user_optional),
) -> dict:
    """The audit export's gate: the reader token, else a system admin of this mode.

    The token is checked first; ``require_admin`` is called directly (not as a
    dependency) so it never runs before the token check and the route stays
    out of ``routes_behind_require_admin`` on purpose. With
    ``AUDIT_READER_TOKEN`` unset nothing is read here and ``require_admin``
    answers as on every admin route (``off``: 404 before any credential). Two
    ``Authorization`` headers count as none (#2801) and fall through. A
    non-matching bearer (an API key, the operator token) goes on to
    ``require_admin``, which refuses or admits it exactly as on
    ``GET /api/v1/admin/audit-logs``.
    """
    if audit_reader_enabled():
        client_host = request.client.host if request.client else None
        slot = verify_audit_reader_credential(sole_authorization(request), client_host)
        if slot is not None:
            from auth.agent_scope import set_agent_scope
            from auth.history_principal import set_history_principal

            set_agent_scope(None)
            set_history_principal()
            # A relayed cookie must not bill usage or attribute anything to the
            # cookie's user; the reader principal is the only identity here.
            request.state.user = None
            request.state.user_id = None
            if slot > 0:
                logger.warning("audit_reader_token_previous_used", token_slot=slot)
            logger.info(
                "audit_reader_request",
                token_slot=slot,
                method=request.method,
                path=request.url.path,
            )
            return build_audit_reader_principal(slot)
    return await require_admin(request, session_user)


AuditExportPrincipal = Annotated[dict, Depends(require_audit_export_principal)]


def route_accepts_audit_reader(route: Any) -> bool:
    """Whether a route's dependency tree contains ``require_audit_export_principal``."""

    def _depends_on_gate(dependant: Any) -> bool:
        return any(
            dep.call is require_audit_export_principal or _depends_on_gate(dep)
            for dep in dependant.dependencies
        )

    dependant = getattr(route, "dependant", None)
    return dependant is not None and _depends_on_gate(dependant)


def routes_behind_audit_export_gate(app: FastAPI) -> list[RouteContext]:
    """Every REST route of ``app`` that accepts the reader token, with its full path."""
    from fastapi.routing import APIRoute, iter_route_contexts

    return [
        context
        for context in iter_route_contexts(app.routes)
        if isinstance(context.original_route, APIRoute) and route_accepts_audit_reader(context)
    ]
