"""Per-request flag: the request's API key was issued by someone other than its holder.

A workspace owner can provision an API key for a member or viewer (a service
identity, an agent workload): the key acts as that member, but the owner held
its secret. Such a key is *delegated* (``api_keys.issued_by_user_id`` set). It
reaches what the member reaches in the workspace, except the member's private
contexts: those stay with the member's own credentials (session, OAuth, keys
the member issued).

The flag is set where the agent scope is set (``auth.agent_scope``): every
adapter that authenticates an API key records both from the same verified
key, and every adapter that resets the agent scope resets this flag too, so
the two cannot disagree. It is ``False`` for every other credential, which
leaves the private-context rules unchanged there.

The rule itself is applied by ``services.identity_link_service``
(``opens_private_context`` / ``private_context_visible``) and the permission
chokepoints; this module only carries the per-request fact.

A second flag rides on the same two calls (#3245): the request's API key is a
connector's shared key (``VerifiedKey.connector_scoped`` or
``is_connector_key``). Its owner is not the person on the other end of the
connector, so a read that is for the person only refuses it
(``services.sleep_jobs_policy.own_credential``) even where
``CONNECTOR_KEY_SCOPE=log`` lets the key reach the route.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_delegated: ContextVar[bool] = ContextVar("credential_delegated", default=False)
_connector: ContextVar[bool] = ContextVar("credential_connector", default=False)


def set_credential_delegated(value: bool) -> None:
    """Set (or clear) the current request's delegated-credential flag."""
    _delegated.set(bool(value))


def credential_is_delegated() -> bool:
    """Whether the current request authenticated with a delegated API key."""
    return _delegated.get()


def set_credential_connector(value: bool) -> None:
    """Set (or clear) the current request's connector-key flag."""
    _connector.set(bool(value))


def credential_is_connector() -> bool:
    """Whether the current request authenticated with a connector's shared key."""
    return _connector.get()


def set_credential_connector_from_verified(verified: Any) -> None:
    """Set the connector-key flag from a ``VerifiedKey``-shaped object.

    Read strictly (``is True``) so a test double's attribute does not count;
    ``None`` (no key) clears it.
    """
    if verified is None:
        set_credential_connector(False)
        return
    set_credential_connector(
        getattr(verified, "connector_scoped", False) is True
        or getattr(verified, "is_connector_key", False) is True
    )


def set_credential_delegated_from_verified(verified: Any) -> None:
    """Set the flag from a ``VerifiedKey``-shaped object (``issued_by_user_id``).

    ``None`` (no key) clears it.
    """
    issued_by = getattr(verified, "issued_by_user_id", None) if verified is not None else None
    set_credential_delegated(issued_by is not None)


@contextmanager
def credential_delegated_as(value: bool) -> Iterator[None]:
    """Decide on behalf of another key for the block: a check made for a key
    other than the request's own (a connector's write key while an
    administrator configures its routes) sees that key's delegation."""
    token = _delegated.set(bool(value))
    try:
        yield
    finally:
        _delegated.reset(token)
