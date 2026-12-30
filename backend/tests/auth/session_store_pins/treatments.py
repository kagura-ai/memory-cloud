"""The two vocabularies of the session-store pins.

How a reader of the session store treats an identity that is not full (the
``READERS`` tables), and how it is treated for host profile access (the
``ACCESS_TREATMENT`` tables); see ``tests/auth/test_session_store_ratchet.py``.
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

# --- host profile access (#3388) ---------------------------------------------------
# The vocabulary of the ``ACCESS_TREATMENT`` tables. Closed: the ratchet accepts
# no other value.

#: Reached only for a session the per-request decision admitted.
BEHIND_REQUEST_DECISION = "behind the per-request decision: reached only for a session it admitted"
#: The read the per-request decision is taken on, and the store built for it.
DECIDES = "the per-request decision's own read of the session"
#: Works on the container or ends sessions; takes no account's authority.
EXEMPT_CONTAINER = (
    "exempt: works on the container or ends sessions and takes no account's authority; "
    "an account is decided where one is activated"
)
#: A read inside a sign-in, which decides for its account early and late.
SIGN_IN_PATH = "inside a sign-in: the account is decided by the sign-in's early and late decision"
#: The provider callbacks are public paths: no per-request decision runs in
#: front of the reader, and it runs before the callback's own decision.
START_REQUEST_DECISION = (
    "not decided here, deferred: rests on the decision of the request that started the round "
    "trip, up to 300 s earlier; no account is refused while no profile can be enabled"
)
#: The per-request decision was for the active account; this reader is about
#: another account of the session (or about both).
NAMED_NOT_DECIDED = (
    "not decided here, deferred: the per-request decision covers the active account only, not "
    "the other account named; no account is refused while no profile can be enabled"
)
#: The labels that say a decision is missing. Which rows carry them is pinned
#: literally in the ratchet: a new reader cannot be stated this way unnoticed.
DEFERRED: frozenset[str] = frozenset({START_REQUEST_DECISION, NAMED_NOT_DECIDED})
#: A row not stated yet. The ratchet refuses it in every pin module.
NOT_YET = "not stated yet"

ACCESS_VOCABULARY: frozenset[str] = frozenset(
    {BEHIND_REQUEST_DECISION, DECIDES, EXEMPT_CONTAINER, SIGN_IN_PATH, NOT_YET, *DEFERRED}
)
