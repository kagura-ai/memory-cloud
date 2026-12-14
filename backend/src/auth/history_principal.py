"""Verified, non-secret attribution for operation history, never authorization.

Only authentication adapters populate this context. No request headers, labels,
session cookies, token fragments or OAuth access-token IDs are retained here.

#3165: memory access events for people read the same principal. It carries
three more values, none of them a secret: the API key's public non-secret
prefix (``api_keys.key_prefix``, not a token fragment), a keyed hash of the
browser session (``auth.session_ref``, never the cookie), and the workspace
the request is bound to (a workspace-scoped key, or an MCP connection bound by
URL, key or default context), the scope a refused request is recorded in.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal
from uuid import UUID

PrincipalKind = Literal[
    "session",
    "api_key",
    "oauth",
    "resource_token",
    "management_grant",
    "system",
    # #2767: an operator console in SYSTEM_ADMIN_MODE=service. Stored without
    # an actor id (see operation_history_writer.record_operation).
    "operator",
    "unknown",
]


@dataclass(frozen=True)
class HistoryPrincipal:
    kind: PrincipalKind = "unknown"
    credential_id: str | None = None
    client_id: str | None = None
    # #3165: the key's public prefix, the keyed session ref, the bound workspace.
    key_prefix: str | None = None
    session_ref: str | None = None
    scope_workspace_id: UUID | None = None


_principal: ContextVar[HistoryPrincipal | None] = ContextVar("history_principal", default=None)


def set_history_principal(
    kind: PrincipalKind = "unknown",
    *,
    credential_id: str | None = None,
    client_id: str | None = None,
    key_prefix: str | None = None,
    session_ref: str | None = None,
    scope_workspace_id: UUID | None = None,
) -> None:
    """Set attribution from a successfully verified database credential only."""
    _principal.set(
        HistoryPrincipal(
            kind,
            credential_id,
            client_id,
            key_prefix=key_prefix,
            session_ref=session_ref,
            scope_workspace_id=scope_workspace_id,
        )
    )


def set_history_scope_workspace(workspace_id: UUID | None) -> None:
    """Record the workspace the request is bound to on the current principal.

    The MCP transport calls it after its binding decision (#3165); the rest
    of the principal stays as the authentication adapter set it.
    """
    _principal.set(replace(get_history_principal(), scope_workspace_id=workspace_id))


def get_history_principal() -> HistoryPrincipal:
    """Return known authentication evidence; absence means explicitly unknown."""
    return _principal.get() or HistoryPrincipal()


@contextmanager
def history_principal_scope(kind: PrincipalKind) -> Iterator[None]:
    """Attribute local maintenance explicitly, restoring the caller on exit."""
    token = _principal.set(HistoryPrincipal(kind))
    try:
        yield
    finally:
        _principal.reset(token)
