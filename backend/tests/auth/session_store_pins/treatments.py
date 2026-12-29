"""How a reader of the session store treats an identity that is not full.

The vocabulary of the ``READERS`` tables (``tests/auth/test_session_store_ratchet.py``).
A module of its own: the pin modules and the ratchet both import it.
"""

from __future__ import annotations

CONSTRUCTION = "SessionManager()"

MIDDLEWARE = "middleware verdict on the active identity"
NAMED = "verdict of a named identity of the container"
PINNED_IDENTITY = "verdict of the pinned identity, under the users lock"
ACTIVE_REFUSAL = "refusal unless the active identity is full (add-account)"
LIVENESS = "liveness only; the authority is request.state.user of the same request"
SIGN_IN = "liveness only; the authority is the sign-in of the same request"
EVERY_STATE = "allowed in every state (logout)"
ALLOW_LISTED = "allow-listed container operation; the switched-to account is judged next"
LIFT = "the lift after a first factor, by the locked row's account id"
MCP = "MCP reader: takes the verdict itself"
STORE = "the store's own method"
RENEWAL = "renewal, after the verdict admitted the request"
CONSTRUCTED = "construction"
