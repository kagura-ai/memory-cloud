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
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_delegated: ContextVar[bool] = ContextVar("credential_delegated", default=False)


def set_credential_delegated(value: bool) -> None:
    """Set (or clear) the current request's delegated-credential flag."""
    _delegated.set(bool(value))


def credential_is_delegated() -> bool:
    """Whether the current request authenticated with a delegated API key."""
    return _delegated.get()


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
