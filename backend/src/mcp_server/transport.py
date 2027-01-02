"""MCP over Streamable HTTP transport.

Implements MCP Streamable HTTP transport (spec 2025-03-26) for remote client connections.
Issue #248: SSE transport removed (deprecated in MCP spec 2025-03-26).
Issue #1544: dual-era — requests carrying MCP 2026-07-28 per-request ``_meta``
are handed to ``mcp_server.transport_stateless`` before any session handling.
"""

import asyncio
import contextlib
import functools
import json
import logging
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID

from starlette.responses import Response
from starlette.types import ASGIApp, Receive, Scope, Send

from auth.host_profile import profile_entry, request_profile_id
from auth.mcp_resource import mcp_base_path
from auth.oauth_profile import oauth_profile, profile_origins
from auth.profile_display import challenge_realm
from auth.session_grant import handed_on_access
from config.constants import APP_VERSION
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from mcp_server.auth import (
    MissingCredentialsError,
    authenticate_mcp_request,
    get_mcp_oauth_scopes,
)
from mcp_server.profile_connection import (
    ProfileConnection,
    ProfileConnectionRefusal,
    RefusalReason,
    resolve_profile_connection,
)
from mcp_server.profile_limits import LimitRefusal, ProfileRequestLimits
from mcp_server.session import get_session_manager, is_server_minted_session_id
from services.workspace_side import id_in_scope, request_side
from utils.exceptions import AuthenticationError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from mcp_server.session import MCPSession
    from mcp_server.tools._errors import ToolFailure
    from services.guardrail_digest import DigestEntries, GuardrailSelection

logger = logging.getLogger(__name__)


def _sanitize_challenge_attr_value(value: str) -> str:
    """Sanitize a string before interpolating it into an RFC 6750
    ``WWW-Authenticate: Bearer ...`` quoted-attribute value.

    The ``error_description`` attribute can echo back malformed-token bytes,
    and a stray ``"`` or CR/LF would close the quoted attribute early or
    split the response (CWE-93 / response splitting). Strip the three
    characters that would break the header — leaving the JSON body to carry
    the unsanitized description for client logging.
    """
    return value.replace("\r", " ").replace("\n", " ").replace('"', "'")


_DEFAULT_REALM = "Kagura Memory Cloud"


def _challenge_metadata(host_profile: str) -> str | None:
    """Where the protected resource metadata of ``host_profile`` is served; None for an unknown id."""
    document = "/.well-known/oauth-protected-resource"
    if host_profile == DEFAULT_PROFILE_ID:
        return f"{get_settings().frontend_url.strip().rstrip('/')}{document}"
    settings = oauth_profile(host_profile)
    if settings is None:
        return None
    # RFC 9728 §3.1 inserts the path of the resource; that form is served for ``/mcp``.
    path = mcp_base_path()
    return f"{settings.issuer}{document}{path if path == '/mcp' else ''}"


def _bearer_challenge(
    *,
    error: str | None = None,
    error_description: str | None = None,
    scope: str | None = None,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> bytes:
    """Build a ``WWW-Authenticate: Bearer ...`` value (RFC 6750 §3, RFC 9728 §5.1).

    ``error`` is left out for a request that carried no credentials (RFC 6750
    §3.1). ``resource_metadata`` is anchored to ``frontend_url`` on the default
    host profile, so a reverse-proxied deployment produces the same absolute URL
    the well-known endpoints publish. On an additional one it names the document
    of that profile at its issuer, and the realm is the profile's name (#3420).
    Every interpolated value is sanitized — ``frontend_url`` is server-side config,
    but a typo or stale value with a stray quote / CR / LF would corrupt the header
    just as effectively as user-controlled token bytes. Defense in depth.
    """
    attrs = [("realm", challenge_realm(host_profile) or _DEFAULT_REALM)]
    if error:
        attrs.append(("error", error))
    if error_description:
        attrs.append(("error_description", error_description))
    if scope:
        attrs.append(("scope", scope))
    if metadata := _challenge_metadata(host_profile):
        attrs.append(("resource_metadata", metadata))
    challenge = ", ".join(f'{name}="{_sanitize_challenge_attr_value(v)}"' for name, v in attrs)
    return f"Bearer {challenge}".encode()


async def _send_json_error(
    send: Send,
    status: int,
    payload: dict[str, Any],
    extra_headers: list[list[bytes]] | None = None,
) -> None:
    """Send a JSON error response on the raw ASGI ``send`` channel (#1456).

    ``mcp_asgi_app`` and its POST handler had nine copies of the same
    ``json.dumps(...).encode()`` → ``http.response.start`` →
    ``http.response.body`` sequence, each one a place a status code or a
    ``content-type`` could quietly drift from its siblings.

    Args:
        send: ASGI send callable.
        status: HTTP status code.
        payload: JSON-serializable body.
        extra_headers: Appended after ``content-type`` — the 401 path needs
            ``www-authenticate``.
    """
    headers: list[list[bytes]] = [[b"content-type", b"application/json"]]
    if extra_headers:
        headers.extend(extra_headers)
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": json.dumps(payload).encode("utf-8")})


# #3419: fixed texts, which name no profile, workspace or account.
_PROFILE_REFUSALS: dict[RefusalReason, dict[str, str]] = {
    "no_access": {
        "error": "access_denied",
        "error_description": "This account cannot use this service.",
    },
    "no_workspace": {
        "error": "workspace_not_available",
        "error_description": "No workspace is available for this connection.",
    },
}


async def _refuse_profile_connection(send: Send, reason: RefusalReason, profile_id: str) -> None:
    """403 for an accepted credential without a workspace on its host profile (#3419).

    No ``WWW-Authenticate``: the credential is good, and a new authorization
    would be refused in the same way.
    """
    logger.info(f"MCP profile connection refused: reason={reason}, profile={profile_id}")
    await _send_json_error(send, 403, dict(_PROFILE_REFUSALS[reason]))


async def _send_too_many_requests(send: Send, refusal: LimitRefusal) -> None:
    """429 for a request over a limit of an additional host profile (#3428).

    No ``WWW-Authenticate``: the client waits, and a new authorization would
    not help.
    """
    await _send_json_error(
        send,
        429,
        {
            "error": "rate_limit_exceeded",
            "error_description": "Too many requests. Retry after 60 seconds.",
        },
        [[name.lower().encode(), value.encode()] for name, value in refusal.headers.items()],
    )


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _normalize_origin(value: str) -> str | None:
    """Reduce an origin (or a URL) to ``scheme://host[:port]`` for comparison.

    Scheme and host are lower-cased and a default port is dropped, so
    ``https://Example.com:443`` and ``https://example.com`` compare equal.
    Anything that is not an http(s) URL with a host — ``null``, ``*``, a bare
    host name, user info — yields ``None`` and matches nothing.
    """
    try:
        parts = urlsplit(value.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    if scheme not in _DEFAULT_PORTS or not host or parts.username or parts.password:
        return None
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _allowed_origins(host_profile: str = DEFAULT_PROFILE_ID) -> set[str]:
    """The browser origins ``/mcp`` serves (#1740).

    On the default profile: ``CORS_ORIGINS`` (the web UI and whatever the
    deployment already trusts cross-origin), the ``FRONTEND_URL`` origin and
    ``MCP_ALLOWED_ORIGINS``. A ``*`` entry is not an origin and allows nothing
    here. On an additional profile (#3403): the origin of its issuer, where the
    endpoint is, and the one of its ``base_url`` (#3420); none of the three
    settings applies there. The CORS middleware uses the same origins (#3426).
    """
    if host_profile != DEFAULT_PROFILE_ID:
        return set(profile_origins(host_profile))
    settings = get_settings()
    candidates = [
        *settings.cors_origins_list,
        settings.frontend_url,
        *settings.mcp_allowed_origins_list,
    ]
    return {origin for origin in map(_normalize_origin, candidates) if origin}


async def _reject_disallowed_origin(
    headers: dict[bytes, bytes],
    send: Send,
    *,
    log_origin: bool = True,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> bool:
    """Answer 403 when the request carries an ``Origin`` that is not allow-listed.

    MCP Streamable HTTP: servers MUST validate ``Origin`` on incoming
    connections and answer an invalid one with 403 — the defence against DNS
    rebinding, and against a page posting a ``text/plain`` simple request that
    no preflight stops. Runs before authentication (#1740). A request without
    ``Origin`` is served: server-side clients (the Claude and ChatGPT backends,
    CLI clients) send none. ``null`` (sandboxed frames, ``file:``) is invalid.

    Args:
        headers: Lower-cased request headers.
        send: ASGI send callable.
        log_origin: When False the refusal is logged as a fixed line without
            the ``Origin`` value (the custom-domain alias entry, #2809, writes
            no request text to the log).
        host_profile: The host profile of the request; it decides the
            allow-list.

    Returns:
        True when the refusal was sent and the request must go no further.
    """
    raw = headers.get(b"origin")
    if raw is None:
        return False
    origin = raw.decode("latin-1")
    normalized = _normalize_origin(origin)
    if normalized is not None and normalized in _allowed_origins(host_profile=host_profile):
        return False
    if log_origin:
        logger.warning(f"MCP request refused: Origin {origin[:100]!r} is not allowed")
    else:
        logger.warning("MCP request refused: Origin is not allowed")
    await _send_json_error(
        send,
        403,
        {
            "jsonrpc": "2.0",
            "id": None,
            "error": {
                "code": -32600,
                "message": "Forbidden: the request Origin is not allowed for this MCP server",
            },
        },
    )
    return True


def _extract_session_id(
    method: str, path: str, headers: dict[bytes, bytes], query_string: bytes
) -> str | None:
    """Resolve the MCP session id from the request (#1456 extract).

    Priority is unchanged: URL path, then the ``mcp-session-id`` header, then a
    ``session_id`` query parameter. The path form only applies to the legacy
    ``POST /mcp/messages/{session_id}/`` shape.

    Returns:
        The session id, or ``None`` when the request carries none.
    """
    if method == "POST" and path.startswith("/mcp/messages/"):
        # /mcp/messages/mcp-xxx/ -> mcp-xxx
        path_parts = path.strip("/").split("/")
        if len(path_parts) >= 3:  # ['mcp', 'messages', 'session_id']
            logger.debug(f"MCP session_id from path: {path_parts[2]}")
            return path_parts[2]

    session_id_header = headers.get(b"mcp-session-id")
    if session_id_header:
        session_id = session_id_header.decode("utf-8")
        logger.debug(f"MCP session_id from header: {session_id}")
        return session_id

    # "replace", not strict: bytes that are not UTF-8 name no session, and must
    # not fail a request whose query only carries a tool profile (#1601).
    query = query_string.decode("utf-8", "replace")
    if "session_id=" in query:
        for param in query.split("&"):
            if param.startswith("session_id="):
                session_id = param.split("=", 1)[1]
                logger.debug(f"MCP session_id from query: {session_id}")
                return session_id

    return None


def _default_correlation_session(mcp_session_id: str) -> None:
    """Use the MCP protocol session as the request's session when baggage named none (#2044).

    Writes record the request's session as their provenance
    (``services.write_provenance``); a client that sends no
    ``gen_ai.conversation.id`` / ``session.id`` baggage still gets one per
    MCP session, with no client change. The id is server-minted (or
    re-adopted only in the server-minted shape) and passes the correlation
    token check like any baggage value. Baggage, when present, wins, and so
    does a client-supplied ``Kagura-Session-Id`` header or
    ``_meta['ai.kagura/sessionId']`` (#2122). Side effect: agent-key
    ``memory_access_events`` rows of such traffic now carry this session id
    too. Stateless (modern) requests have no protocol session: they keep the
    client's id, or None.
    """
    from api.correlation import SESSION_SOURCE_TRANSPORT, get_correlation, offered_session

    corr = get_correlation()
    if corr is None:
        return
    session_id = offered_session(corr, mcp_session_id, SESSION_SOURCE_TRANSPORT)
    if session_id is not None:
        corr.session_id, corr.session_source = session_id, SESSION_SOURCE_TRANSPORT


def _normalize_mcp_path(path: str) -> str:
    """Strip the ``/mcp`` mount prefix for the downstream handlers (#1456)."""
    if path.startswith("/mcp/"):
        return path[4:]
    if path == "/mcp":
        return "/"
    return path


async def _get_user_workspace_id(user_id: str) -> "UUID | None":
    """Get user's current workspace ID.

    Issue #146: Helper to fetch workspace_id for workspace-scoped API keys.

    Args:
        user_id: User ID (varchar, e.g., Google OAuth2 ID)

    Returns:
        Workspace UUID or None if user has no current workspace, or one the
        request does not reach (``services.workspace_side``, #3423)
    """
    from sqlalchemy import select

    from db.base import get_db
    from models.auth import User

    try:
        async with contextlib.aclosing(get_db()) as sessions:
            async for db in sessions:
                result = await db.execute(
                    select(User.current_workspace_id).where(User.user_id == user_id)
                )
                workspace_id = result.scalar_one_or_none()
                if workspace_id is not None and not await id_in_scope(db, workspace_id):
                    return None
                return workspace_id
    except Exception as e:
        logger.warning(f"Failed to get user workspace_id: {e}")
        return None


# This is a dual-era server (#1544). MCP 2026-07-28 splits revisions in two:
#
# - *legacy* — an ``initialize`` handshake opens a session (``Mcp-Session-Id``).
#   2024-11-05 is what ``initialize`` negotiates by default, 2025-03-26 is the
#   Streamable HTTP revision ``handle_streamable_http_post`` implements.
# - *modern* — no handshake and no session: every request carries its protocol
#   version in ``params._meta`` and is served statelessly by
#   ``mcp_server.transport_stateless``.
#
# The two sets stay separate because they are reachable through different
# doors: ``initialize`` must never echo a modern revision (there is no
# session-scoped 2026-07-28), and per-request ``_meta`` must never select a
# legacy one. Only ``server/discover`` and the ``-32022`` error list both.
#
# Listing legacy revisions alone was the #1544 bug: a ``DiscoverResult`` is
# itself a modern signal, so a dual-era client stopped falling back to
# ``initialize`` and a modern-only client (ChatGPT) found no version to speak.
MODERN_PROTOCOL_VERSIONS: tuple[str, ...] = ("2026-07-28",)
LEGACY_PROTOCOL_VERSIONS: tuple[str, ...] = ("2025-03-26", "2024-11-05")
SUPPORTED_PROTOCOL_VERSIONS: tuple[str, ...] = MODERN_PROTOCOL_VERSIONS + LEGACY_PROTOCOL_VERSIONS

# What ``initialize`` answers when the client asks for a revision we do not
# list (or for none): the spec lets the server reply with another version it
# supports, and SHOULD be the latest one. #1740: 2025-03-26, the Streamable
# HTTP revision this handler implements — 2024-11-05 (the default before)
# only defines the HTTP+SSE transport removed in #248. A client that asks for
# 2024-11-05 still gets it echoed.
DEFAULT_PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSIONS[0]

# Legacy revisions whose base protocol requires accepting JSON-RPC batches
# (#1740). 2024-11-05 is left out: its sessions keep the single-message
# contract they always had. A session whose negotiated revision is unknown
# (re-adopted after a restart) is not in this set either.
BATCH_PROTOCOL_VERSIONS: frozenset[str] = frozenset({"2025-03-26"})

# Upper bound on the messages of one batch. Elements are dispatched one after
# another, so this bounds the work (and the tool calls) one POST can trigger.
MAX_BATCH_MESSAGES = 50

# ``params._meta`` key that carries the per-request protocol version. Its
# presence is what marks a request as modern (see ``_is_modern_request``).
PROTOCOL_VERSION_META_KEY = "io.modelcontextprotocol/protocolVersion"
# ``result._meta`` key under which a modern result identifies the server.
SERVER_INFO_META_KEY = "io.modelcontextprotocol/serverInfo"

# ``server/discover`` caching hint (MCP 2026-07-28 caching utility): without a
# guardrail selection the result is static per deployment, identical for every
# user → public, one hour. With one (#1621) it varies by caller → private,
# ``TOOLS_LIST_TTL_MS`` (see ``build_instructions``).
DISCOVER_TTL_MS = 60 * 60 * 1000

# ``tools/list`` caching hint (modern path only). Much shorter than discover:
# a deploy can change a tool's input schema, and a client calling with a stale
# schema gets validation errors until its copy expires.
TOOLS_LIST_TTL_MS = 5 * 60 * 1000

SERVER_INFO = {"name": "kagura-memory-cloud", "version": APP_VERSION}
SERVER_CAPABILITIES: dict[str, dict] = {"tools": {}}


def server_info(host_profile: str) -> dict[str, str]:
    """What the endpoint calls itself on ``host_profile`` (#3427).

    On an additional host profile ``name``, an identifier, is the host of the issuer, and
    ``title`` the name the profile shows, when its entry gives one.

    Returns:
        ``SERVER_INFO`` itself on the default profile and for an id without an enabled entry.
    """
    entry = profile_entry(host_profile)
    settings = oauth_profile(host_profile) if entry is not None else None
    if entry is None or settings is None:
        return SERVER_INFO
    info = {"name": urlsplit(settings.issuer).hostname or host_profile}
    if entry.display_name:
        info["title"] = entry.display_name
    return {**info, "version": APP_VERSION}


# The static half of the server ``instructions`` (#1621): at most 240
# characters, pinned by ``tests/mcp_server/test_instructions_budget.py``.
# ChatGPT / Codex read the first 512 characters as the part that matters, and a
# per-caller guardrail digest (``build_instructions``) is appended after it, so
# the base must leave room for the digest header and its first entry.
#
# #1682: a how-to only. It names what get_context_info returns (a description
# of the context) and never sends the model to fetch rules to follow; what a
# context's members stored is data, returned by the tools the model calls.
# ``tests/mcp_server/test_directory_instruction_boundary.py`` guards the wording.
SERVER_INSTRUCTIONS_HOWTO = (
    "Kagura Memory Cloud: persistent memory for AI agents. list_contexts gives "
    "context IDs; bootstrap(context_id) opens a session (context, pinned notes, "
    "recent changes). remember stores, recall searches; changes_since lists what "
    "changed, when."
)
# #3068: how to type what the user says about themself, so the recall's user
# facts lane (which reads type 'fact') finds it. At most 137 characters. The
# google view serves this sentence alone.
USER_FACTS_TYPING_SENTENCE = (
    "Type what the user says about themself as 'fact' (a condition, constraint or "
    "circumstance), 'preference' or 'event', one item per memory."
)
# #3088: how to write such a memory and what to do when the user's state
# changes, for a writer that carries no skill text. At most 133 characters.
USER_FACTS_WRITING = (
    "Keep names, numbers and dates as stated. When something about the user "
    "changes, store it as a new memory; do not rewrite the old one."
)
# What every view but the google one serves (at most 271 characters, so a
# 240-character head, a space and this text end inside the first 512). It
# follows the how-to (the "head") with a space when no digest is served, and
# comes after a digest, behind a blank line, only when the whole string still
# fits ``INSTRUCTIONS_CAPS.total_chars`` (``render_instructions``' ``tail``).
USER_FACTS_TYPING = f"{USER_FACTS_TYPING_SENTENCE} {USER_FACTS_WRITING}"
# The text a connection without a digest receives (at most 512 characters).
SERVER_INSTRUCTIONS_BASE = f"{SERVER_INSTRUCTIONS_HOWTO} {USER_FACTS_TYPING}"
# Kept as a module attribute for imports that still read the old name.
SERVER_INSTRUCTIONS = SERVER_INSTRUCTIONS_BASE

# #2125: the head when the URL names a default context the caller can
# read (``?context=<uuid>``). Same 240-char budget as the how-to: the fixed text
# is under 200 characters and the name is flattened and cut to
# ``DEFAULT_CONTEXT_NAME_CAP`` (the digest's own rules,
# so a name cannot forge the digest boundary). Pinned with the base in
# ``tests/mcp_server/test_instructions_budget.py``.
DEFAULT_CONTEXT_NAME_CAP = 40
_DEFAULT_CONTEXT_INSTRUCTIONS = (
    "Kagura Memory Cloud. Default context: {name}; omit context_id. bootstrap() opens a "
    "session; remember stores, recall searches; changes_since lists changes. "
    "list_contexts(name_contains=) reaches another."
)


# #3107: the heads on the write view (``?profile=write`` without ``tools=``,
# ``_profiles.is_write_view``). That view lists remember, remember_batch,
# update_memory and forget, so its heads name those four and no other tool
# (``list_contexts``, ``bootstrap``, ``recall`` and ``changes_since`` are not
# listed there). Same 240-character budget as the how-to; the typing sentences
# (``USER_FACTS_TYPING``) follow as on every view but the google one, since a
# writer is the one that needs them. Pinned in ``tests/mcp_server/test_write_profile.py``.
WRITE_INSTRUCTIONS_HOWTO = (
    "Kagura Memory Cloud: persistent memory for AI agents. remember stores a memory, "
    "remember_batch several; update_memory changes one, forget deletes one. Pass the "
    "context_id you were given."
)
WRITE_INSTRUCTIONS_BASE = f"{WRITE_INSTRUCTIONS_HOWTO} {USER_FACTS_TYPING}"
_WRITE_DEFAULT_CONTEXT_INSTRUCTIONS = (
    "Kagura Memory Cloud. Default context: {name}; omit context_id. remember stores a "
    "memory, remember_batch several; update_memory changes one, forget deletes one."
)


def default_context_instructions(name: str) -> str:
    """The head naming the connection's default context (#2125).

    Falls back to ``SERVER_INSTRUCTIONS_HOWTO`` when nothing printable is left
    of the name. #3068: ``build_instructions`` adds ``USER_FACTS_TYPING``.
    """
    from services.guardrail_digest import cut_summary, flatten_summary

    shown = cut_summary(flatten_summary(name), DEFAULT_CONTEXT_NAME_CAP)
    if not shown:
        return SERVER_INSTRUCTIONS_HOWTO
    return _DEFAULT_CONTEXT_INSTRUCTIONS.format(name=shown)


def write_default_context_instructions(name: str) -> str:
    """The write view's head naming the connection's default context (#3107).

    Falls back to ``WRITE_INSTRUCTIONS_HOWTO`` when nothing printable is left
    of the name; ``build_instructions`` adds ``USER_FACTS_TYPING``.
    """
    from services.guardrail_digest import cut_summary, flatten_summary

    shown = cut_summary(flatten_summary(name), DEFAULT_CONTEXT_NAME_CAP)
    if not shown:
        return WRITE_INSTRUCTIONS_HOWTO
    return _WRITE_DEFAULT_CONTEXT_INSTRUCTIONS.format(name=shown)


def instructions_howto(query_string: bytes | str | None) -> str:
    """The how-to (head) for a URL's view, outside the google view (#3107).

    ``WRITE_INSTRUCTIONS_HOWTO`` on the write view, else ``SERVER_INSTRUCTIONS_HOWTO``.
    The google view's texts live in ``_google_profile``; callers decide it first.
    """
    from mcp_server.tools._profiles import is_write_view

    return WRITE_INSTRUCTIONS_HOWTO if is_write_view(query_string) else SERVER_INSTRUCTIONS_HOWTO


def _discover_result(
    instructions: str = SERVER_INSTRUCTIONS_BASE,
    *,
    private: bool = False,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> dict:
    """Build the ``server/discover`` result (MCP 2026-07-28 DiscoverResult).

    Issue #1541: ChatGPT sends this before anything else. The result carries the
    same identity and capabilities as ``initialize`` plus the versions we
    support and the MUST caching hints (``ttlMs`` >= 0, ``cacheScope``).

    Issue #1544: ``supportedVersions`` lists both eras — the modern revision a
    per-request client continues with, and the legacy ones an ``initialize``
    client negotiates.

    Issue #1621: ``instructions`` may carry a per-caller guardrail digest.
    ``private`` marks a result whose bytes may vary by caller: "private —
    caches MUST NOT be shared across authorization contexts", with the shorter
    ``tools/list`` TTL. The defaults keep the no-selection result static per
    deployment — identical for every caller, ``public`` for one hour as
    before; only the base text itself was reworded in #1621.

    #3427: ``host_profile`` is the profile of the request, which names the server.
    """
    return {
        "resultType": "complete",
        "supportedVersions": list(SUPPORTED_PROTOCOL_VERSIONS),
        "capabilities": SERVER_CAPABILITIES,
        "_meta": {SERVER_INFO_META_KEY: server_info(host_profile)},
        "instructions": instructions,
        "ttlMs": TOOLS_LIST_TTL_MS if private else DISCOVER_TTL_MS,
        "cacheScope": "private" if private else "public",
    }


async def _read_digest(
    *,
    user_id: str,
    selection: "GuardrailSelection",
    agent_id: "UUID | None",
    key_workspace_id: "UUID | None",
    timeout_ms: int,
) -> "DigestEntries | None":
    """Open ONE session and read the selected context's tool-triggered set.

    Owns the session lifecycle: ``contextlib.aclosing`` closes the ``get_db``
    generator (and its session) even when the caller's ``asyncio.timeout``
    cancels this coroutine mid-query, and the statement timeout bounds the one
    query on the server side so a cancelled read cannot leave a long-running
    statement behind. Only called when a selection exists or the
    user-credential fallback applies — never for a connector key or with the
    fallback switched off (``initialize`` / ``server/discover`` stay provably
    DB-free there).
    """
    from sqlalchemy import text

    from db.base import get_db
    from services.guardrail_digest import (
        INSTRUCTIONS_CAPS,
        fetch_entries,
        select_last_used_context,
    )

    async with contextlib.aclosing(get_db()) as sessions:
        async for db in sessions:
            # Per-statement server-side bound, local to this transaction.
            # ``set_config`` takes a bound parameter where ``SET LOCAL`` cannot.
            await db.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"),
                {"ms": str(timeout_ms)},
            )
            context_id = selection.context_id
            if selection.mode == "binding" and agent_id is None:
                # A user credential: the context it used last (the caller has
                # already excluded connector keys and the switched-off case).
                context_id = await select_last_used_context(
                    db, user_id=user_id, key_workspace_id=key_workspace_id
                )
                if context_id is None:
                    logger.debug("mcp_guardrail_digest_no_last_used_context")
                    return None
            elif selection.mode == "binding":
                from mcp_server.tools._default_context import default_binding_context_id

                # F2: no existence oracle — nothing above debug.
                context_id = await default_binding_context_id(db, agent_id)
                if context_id is None:
                    return None
            if context_id is None:  # pragma: no cover - explicit always carries one
                return None
            return await fetch_entries(
                db,
                user_id=user_id,
                context_id=context_id,
                key_workspace_id=key_workspace_id,
                limit=INSTRUCTIONS_CAPS.entries,
                # #2918: a suspended workspace is a notice line, not a failure.
                slot_notice=True,
            )
    return None  # pragma: no cover - get_db always yields


async def _read_default_context_name(
    *,
    user_id: str,
    context_id: UUID,
    key_workspace_id: "UUID | None",
    timeout_ms: int,
) -> str | None:
    """The name of the connection default if the caller can read it, else ``None``.

    Read through the chokepoint the read tools use
    (``resolve_context_for_workspace_read``), so a deny — unknown, other
    workspace, private non-creator, whitelist miss, agent binding, seat —
    returns ``None`` and the caller serves the base text with no signal about
    why. Same session discipline as ``_read_digest``.
    """
    from sqlalchemy import text

    from db.base import get_db
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService
    from utils.exceptions import (
        FeatureNotAvailableError,
        NotFoundException,
        WorkspaceSlotSuspendedError,
    )

    async with contextlib.aclosing(get_db()) as sessions:
        async for db in sessions:
            await db.execute(
                text("SELECT set_config('statement_timeout', :ms, true)"),
                {"ms": str(timeout_ms)},
            )
            try:
                context = await PermissionService(db).resolve_context_for_workspace_read(
                    user_id=user_id,
                    context_id=context_id,
                    required_role="viewer",
                    key_workspace_id=key_workspace_id,
                    capacity=CapacityPolicy.ALLOWED,  # naming it reads no memory
                )
            except (NotFoundException, FeatureNotAvailableError, WorkspaceSlotSuspendedError):
                # #2918: a slot-suspended workspace is a state, not a failure.
                logger.debug("mcp_default_context_instructions_denied")
                return None
            return context.name
    return None  # pragma: no cover - get_db always yields


async def _instructions_base(
    *,
    user_id: str,
    query_string: bytes,
    key_workspace_id: "UUID | None",
    era: Literal["legacy", "stateless"],
    deadline: float,
    google: bool = False,
    write: bool = False,
) -> tuple[str, bool]:
    """The head for this connection and whether it varies by caller (#2125).

    ``default_context_instructions`` when ``?context=<uuid>`` names a context
    the caller can read, else ``SERVER_INSTRUCTIONS_HOWTO``. #3068: the head
    only; ``build_instructions`` adds ``USER_FACTS_TYPING`` (the google view:
    ``USER_FACTS_TYPING_SENTENCE``, #3088). ``private`` is
    ``True`` whenever ``?context=`` is present in any form — the answer
    depends on the caller — and the database is opened only for a UUID.
    #2129: without ``?context=``, the credential's own default (a user API
    key's or the OAuth grant's) is named the same way, through the same read,
    and the result is ``private`` too: two keys of one user with different
    defaults get different texts, so no shared cache may hold one for the
    other. An agent-bound key's default binding fills tool arguments
    (``tools._default_context``) but does not change this text: its handshake
    keeps the reads #1621 pins. Fails open to the base text, like the digest,
    and shares the digest's ``deadline``: the handshake waits at most one
    ``mcp_guardrail_digest_timeout_ms`` for both reads together.

    #2773: ``google`` swaps in the google view's texts, which name no tool.
    #3107: ``write`` swaps in the write view's texts, which name only its tools.
    """
    from mcp_server.tools._default_context import select_default_context
    from mcp_server.tools._google_profile import (
        GOOGLE_INSTRUCTIONS_HOWTO,
        google_default_context_instructions,
    )
    from mcp_server.tools._helpers import get_mcp_credential_default_context

    if google:
        base_text, named = GOOGLE_INSTRUCTIONS_HOWTO, google_default_context_instructions
    elif write:
        base_text, named = WRITE_INSTRUCTIONS_HOWTO, write_default_context_instructions
    else:
        base_text, named = SERVER_INSTRUCTIONS_HOWTO, default_context_instructions
    selection = select_default_context(query_string)
    if selection.mode == "none":
        credential_default = get_mcp_credential_default_context()
        if credential_default is None:
            return base_text, False
        context_id, source = credential_default, "credential"
    elif selection.mode == "invalid" or selection.context_id is None:
        logger.info(
            "mcp_context_param_invalid: len=%d parsed=False era=%s", selection.raw_length, era
        )
        return base_text, True
    else:
        context_id, source = selection.context_id, "url"

    settings = get_settings()
    try:
        async with asyncio.timeout_at(deadline):
            name = await _read_default_context_name(
                user_id=user_id,
                context_id=context_id,
                key_workspace_id=key_workspace_id,
                timeout_ms=settings.mcp_guardrail_digest_timeout_ms,
            )
    except Exception as e:  # noqa: BLE001 - fail open to the base text
        logger.warning(
            "mcp_default_context_instructions_failed: reason=%s era=%s", type(e).__name__, era
        )
        return base_text, True
    if name is None:
        return base_text, True
    logger.info(
        "mcp_default_context_instructions_served: context_id=%s era=%s source=%s",
        str(context_id),
        era,
        source,
    )
    return named(name), True


async def build_instructions(
    *,
    user_id: str,
    query_string: bytes,
    key_workspace_id: "UUID | None",
    era: Literal["legacy", "stateless"],
) -> tuple[str, bool]:
    """Return ``(instructions, private)`` for ``initialize`` / ``server/discover`` (#1621).

    The digest of ONE context's tool guardrails is appended to the base text
    when the endpoint URL selects it (``?guardrails=<context_id>``) or, with
    the parameter absent, when the request's credential is an agent-bound key
    whose default (or sole) binding names one — or, for any other user
    credential, the context its own last tool call touched (``select_last_used_context``; the
    fallback a connector's shared key never gets, and
    ``mcp_guardrail_digest_last_used_fallback`` switches off).
    ``?guardrails=off`` and a value that is neither ``off`` nor a UUID
    (``ignored``, logged without its bytes) yield the base text.

    Order, so the DB-free paths stay provably DB-free: the flags, the pure
    query parse and the contextvar reads (agent scope, connector credential)
    run first with no I/O; ``get_db()`` is opened only for ``explicit``,
    ``binding`` with a scope, or the user-credential fallback. ``private`` is
    ``True`` whenever a selection was *attempted* (any ``guardrails=`` value,
    an agent scope, or the fallback) whatever the outcome — a result that may
    vary by caller is never ``public`` — and ``False`` only when the base text
    is all this caller can ever get (a connector key, or the fallback switched
    off), whose bytes are static per deployment and identical for every caller.

    #2125: the base text itself may name the connection's default context
    (``_instructions_base``); ``private`` is then ``True`` as well. Without
    ``?guardrails=``, a ``?context=<uuid>`` default is also the digest's
    context (as if ``?guardrails=<uuid>`` were given), so the text never names
    one context and digests another. #2129: with neither parameter, the
    credential's own default plays that part, ahead of the last-used
    fallback. Both reads share one budget.

    Fails open: a deny, an unknown context, a DB error or the
    ``mcp_guardrail_digest_timeout_ms`` budget expiring all serve the base text
    and never fail the handshake. Denies produce no signal beyond debug level;
    a resolver deny for an agent credential still writes its
    ``memory_access_events`` row (successes write nothing).

    #2773: on the google view (``?profile=google`` without ``tools=``) the
    result is the google base text (or its default-context variant) with no
    digest at all: the digest lists rules for when to call tools, which
    Google's connected-apps policy does not allow server text to set.

    #2929: a connector key under ``CONNECTOR_KEY_SCOPE=enforce`` gets the base
    text of its view and nothing read from a workspace (no digest, no default
    context's name), with no I/O; ``private`` is ``True`` when the URL carries
    ``guardrails=`` or ``context=`` and ``False`` when it selects nothing.

    #3068: every text without a digest is the head and ``USER_FACTS_TYPING``
    (``USER_FACTS_TYPING_SENTENCE`` in the google view, #3088;
    ``SERVER_INSTRUCTIONS_BASE`` / ``GOOGLE_INSTRUCTIONS_BASE`` when no
    default context is named). A digest is built on the head and fitted as
    before; ``USER_FACTS_TYPING`` follows it only when the whole string still
    fits, else ``USER_FACTS_TYPING_SENTENCE`` alone (#3088).

    #3417: a credential issued on an additional host profile gets the one
    fixed text of its tool set, ahead of everything above: no settings, no I/O,
    whatever the URL asks for.

    #3107: on the write view (``?profile=write`` without ``tools=``) the head is
    ``WRITE_INSTRUCTIONS_HOWTO`` (or its default-context variant), which names
    only the four tools that view lists; the rest is as on the core view.
    """
    from auth.agent_scope import get_agent_scope
    from mcp_server.auth import get_mcp_connector_credential
    from mcp_server.tools._connector_scope import connector_key_narrowed
    from mcp_server.tools._default_context import select_default_context
    from mcp_server.tools._google_profile import GOOGLE_INSTRUCTIONS_BASE
    from mcp_server.tools._helpers import get_mcp_credential_default_context
    from mcp_server.tools._profiles import is_google_view, is_write_view
    from mcp_server.tools.restricted import RESTRICTED_INSTRUCTIONS, restricted_mode_active
    from services.guardrail_digest import (
        GuardrailSelection,
        render_instructions,
        select_guardrail_context,
        tool_view_names,
    )

    if restricted_mode_active():
        return RESTRICTED_INSTRUCTIONS, True

    if connector_key_narrowed():
        # Pure parses, no I/O: the answer is public only when the URL selects
        # nothing, since for any other caller such a URL's answer is private.
        selects = (
            select_guardrail_context(query_string).mode != "binding"
            or select_default_context(query_string).mode != "none"
        )
        if is_google_view(query_string):
            return GOOGLE_INSTRUCTIONS_BASE, selects
        if is_write_view(query_string):
            return WRITE_INSTRUCTIONS_BASE, selects
        return SERVER_INSTRUCTIONS_BASE, selects

    settings = get_settings()
    # One budget for the default-context name and the digest together.
    deadline = asyncio.get_running_loop().time() + settings.mcp_guardrail_digest_timeout_ms / 1000
    google = is_google_view(query_string)
    head, base_private = await _instructions_base(
        user_id=user_id,
        query_string=query_string,
        key_workspace_id=key_workspace_id,
        era=era,
        deadline=deadline,
        google=google,
        write=is_write_view(query_string),
    )
    if google:
        # #3088: the google view keeps the typing sentence alone.
        return f"{head} {USER_FACTS_TYPING_SENTENCE}", base_private
    base = f"{head} {USER_FACTS_TYPING}"
    selection = select_guardrail_context(query_string)
    default_selection = select_default_context(query_string)
    if selection.mode == "binding" and default_selection.mode == "url":
        # #2125: without ?guardrails=, the digest follows the ?context= default,
        # so the instructions never name one context and digest another.
        selection = GuardrailSelection("explicit", default_selection.context_id)
    elif selection.mode == "binding" and default_selection.mode == "none":
        # #2129: likewise the credential's own default, before the last-used
        # fallback (a connector key and an agent-bound key never carry one).
        credential_default = get_mcp_credential_default_context()
        if credential_default is not None:
            selection = GuardrailSelection("explicit", credential_default)
    scope = get_agent_scope()
    user_fallback = (
        selection.mode == "binding"
        and scope is None
        and settings.mcp_guardrail_digest_enabled
        and settings.mcp_guardrail_digest_last_used_fallback
        and not get_mcp_connector_credential()
    )
    attempted = selection.mode != "binding" or scope is not None or user_fallback or base_private

    if not settings.mcp_guardrail_digest_enabled:
        return base, attempted
    if selection.mode == "ignored":
        logger.info(
            "mcp_guardrails_param_ignored: len=%d parsed=False era=%s",
            selection.raw_length,
            era,
        )
        return base, True
    if selection.mode == "off":
        return base, True
    if selection.mode == "binding" and scope is None and not user_fallback:
        return base, base_private

    try:
        async with asyncio.timeout_at(deadline):
            entries = await _read_digest(
                user_id=user_id,
                selection=selection,
                agent_id=scope.agent_id if scope is not None else None,
                key_workspace_id=key_workspace_id,
                timeout_ms=settings.mcp_guardrail_digest_timeout_ms,
            )
    except Exception as e:  # noqa: BLE001 - fail open to the base text
        logger.warning("mcp_guardrail_digest_failed: reason=%s era=%s", type(e).__name__, era)
        return base, True

    if entries is not None and entries.workspace_suspended:
        # #2918: no entries, one notice line; the handshake succeeds.
        logger.info("mcp_guardrail_digest_workspace_suspended: era=%s", era)
        return render_instructions(base, entries, tool_names=None, head=head), True

    if entries is None or not entries.entries:
        return base, True

    instructions = render_instructions(
        base,
        entries,
        tool_names=tool_view_names(query_string),
        head=head,
        tail=USER_FACTS_TYPING,
        short_tail=USER_FACTS_TYPING_SENTENCE,
    )
    logger.info(
        "mcp_guardrail_digest_served: context_id=%s entries=%d truncated=%s era=%s selection=%s",
        str(entries.context_id),
        len(entries.entries),
        entries.truncated,
        era,
        "last_used" if user_fallback else selection.mode,
    )
    return instructions, True


def _is_modern_request(body: Any) -> bool:
    """Decide which era serves a ``POST /mcp`` body (#1544).

    Per MCP 2026-07-28 a dual-era server "selects its behavior from how the
    client opens": per-request ``_meta`` → stateless, ``initialize`` → legacy.

    The body is the only signal. The ``MCP-Protocol-Version`` header is NOT
    one: legacy clients (2025-06-18 and later) send it on every session
    request, and a proxy or SDK that stamps its newest known version there
    would otherwise be pulled off a working session into a handler that can
    only reject it. A body that did not parse to a JSON object stays legacy as
    well — that path already answers it with ``-32700`` / ``-32600``.

    ``server/discover`` exists only in the modern protocol, so it is always
    served statelessly — even as a bare probe without ``_meta``. Answering it
    from the session path would mint an orphan ``Mcp-Session-Id`` next to a
    result that advertises a session-less revision.

    Args:
        body: The decoded JSON body, or ``None`` when it did not parse.

    Returns:
        True when the stateless 2026-07-28 handler must serve the request —
        including a request for a version we do not support, which has to
        reach that handler to be answered with ``-32022``.
    """
    if not isinstance(body, dict):
        return False
    method = body.get("method")
    if method == "initialize":
        return False
    if method == "server/discover":
        return True

    params = body.get("params")
    meta = params.get("_meta") if isinstance(params, dict) else None
    return isinstance(meta, dict) and PROTOCOL_VERSION_META_KEY in meta


async def _read_body(receive: Receive) -> bytes:
    """Drain the ASGI request body."""
    chunks: list[bytes] = []
    while True:
        message = await receive()
        if message["type"] == "http.request":
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        elif message["type"] == "http.disconnect":
            break
    return b"".join(chunks)


def _replay_receive(body_bytes: bytes) -> Receive:
    """Build a ``receive`` that replays an already-drained body (#1544).

    ``mcp_asgi_app`` has to read the body to pick the era before it decides
    whether a session is involved at all; the legacy handler still expects to
    read it from ``receive``.
    """
    delivered = False

    async def receive() -> dict[str, Any]:
        nonlocal delivered
        if not delivered:
            delivered = True
            return {"type": "http.request", "body": body_bytes, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


async def _send_jsonrpc_result(
    send: Send, session: "MCPSession | None", request_id: Any, result: dict
) -> None:
    """Send a JSON-RPC success response.

    ``session`` is ``None`` on the stateless (2026-07-28) path, which has no
    protocol-level session: no ``Mcp-Session-Id`` is minted or echoed there.
    """
    response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    headers: list[list[bytes]] = [[b"content-type", b"application/json"]]
    if session is not None:
        headers.append([b"mcp-session-id", session.session_id.encode()])
    await send({"type": "http.response.start", "status": 200, "headers": headers})
    await send({"type": "http.response.body", "body": json.dumps(response).encode()})


def _tool_call_result(
    result: "Sequence[Any]", *, tool: object, profile: str | None = None
) -> dict[str, Any]:
    """Project a handler's ``list[TextContent]`` onto a ``CallToolResult`` (#1622).

    Shared by both eras. A tool *execution* error — anything the handlers
    report through ``_helpers._error_response`` — is still a result, not a
    JSON-RPC error (MCP Tools → Error Handling: "reported in tool results with
    ``isError: true``"), so the client can hand it to the model to self-correct.
    The helper marks that list ``is_error``; here it becomes ``isError: true``
    with ``content`` untouched, so clients that parse the envelope keep working.
    Success results carry no key at all: "if not set, this is assumed to be
    false".

    #3172: every result of both eras and of the public endpoint passes here,
    so this is where an error result writes its one ``mcp_tool_error`` line
    (``_errors.log_tool_error``): no error path can return without it.

    Args:
        result: The tool result content.
        tool: ``params.name`` as sent (client-supplied), for the log line.
        profile: The log line's profile label. ``None`` reads the request
            URL's tool view (``set_mcp_tool_view_query``); the public
            endpoint passes ``"public"``.
    """
    payload: dict[str, Any] = {
        "content": [{"type": item.type, "text": item.text} for item in result]
    }
    if getattr(result, "is_error", False) is True:
        payload["isError"] = True
        from mcp_server.tools._errors import log_tool_error
        from mcp_server.tools._helpers import get_mcp_tool_view_query
        from mcp_server.tools._profiles import tool_profile_label

        if profile is None:
            profile = tool_profile_label(get_mcp_tool_view_query())
        log_tool_error(tool, result, profile=profile)
    return payload


async def _reject_insufficient_scope(
    send: Send,
    request_id: Any,
    tool_name: object,
    *,
    jsonrpc_code: int,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> bool:
    """Refuse a ``tools/call`` whose OAuth token lacks the tool's scope (#1686).

    Shared by both eras, before dispatch. Only OAuth access tokens are gated
    (``get_mcp_oauth_scopes()`` is ``None`` for API keys, agent-bound keys and
    session cookies). The refusal is HTTP 403 with an ``insufficient_scope``
    challenge (MCP authorization, scope challenge handling) and a JSON-RPC
    error whose ``data`` follows the tool-error vocabulary.

    Args:
        send: ASGI send callable.
        request_id: The JSON-RPC request id to echo.
        tool_name: ``params.name`` as sent (client-supplied).
        jsonrpc_code: The era's code for a refused call.
        host_profile: The host profile of the request, named by the challenge.

    Returns:
        True when the refusal was sent and the call must not run.
    """
    granted = get_mcp_oauth_scopes()
    if granted is None:
        return False
    from mcp_server.tools._scopes import challenge_scope, required_scope_for_tool
    from mcp_server.tools.restricted import restricted_mode_active, restricted_tool

    # #3417: a name outside the credential's fixed tool set is refused by the
    # dispatcher; more scope would not change that.
    restricted = restricted_mode_active()
    if restricted and restricted_tool(tool_name) is None:
        return False

    required = required_scope_for_tool(tool_name)
    if required in granted:
        return False

    # #3363: on a strict URL that does not list the tool, the dispatcher refuses
    # the call as a tool result; more scope would not change that. The fixed
    # tool set has no strict view: its dispatcher would run the call.
    from mcp_server.tools._call_gate import strict_view_excludes

    if not restricted and strict_view_excludes(tool_name):
        return False

    from mcp_server.tools._errors import insufficient_scope_failure

    failure = insufficient_scope_failure(tool_name, required)
    shown = str(tool_name)[:100]
    logger.info(f"MCP tools/call refused: tool={shown!r} needs scope {required}")
    challenge = _bearer_challenge(
        error="insufficient_scope",
        error_description=f"This tool needs the {required} scope",
        scope=challenge_scope(granted, required),
        host_profile=host_profile,
    )
    await _send_json_error(
        send,
        403,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {
                "code": jsonrpc_code,
                "message": failure.message,
                "data": failure.jsonrpc_data(),
            },
        },
        [[b"www-authenticate", challenge]],
    )
    return True


# The answer to a session-era request naming a session id this connection
# cannot use — held by another user or workspace, or (for DELETE) not held at
# all: MCP 2025-03-26 session management — 404, and the client starts a new
# session with ``initialize``.
_SESSION_NOT_FOUND_MESSAGE = (
    "This session id cannot be used by this connection. "
    "Send a new initialize request without Mcp-Session-Id."
)

# The methods ``/mcp`` serves, for the ``Allow`` header of its 405s (#2057).
# GET is not one: the server offers no server-initiated SSE stream.
_MCP_ALLOWED_METHODS = "POST, DELETE"


class _StartTrackingSend:
    """ASGI ``send`` that remembers whether the response has started (#1742).

    A failure after ``http.response.start`` cannot be answered with an error
    body any more; only then is the exception re-raised.
    """

    def __init__(self, send: Send) -> None:
        self._send = send
        self.started = False

    async def __call__(self, message: Any) -> None:
        if message.get("type") == "http.response.start":
            self.started = True
        await self._send(message)


def _jsonrpc_error_code(failure: "ToolFailure", *, era: Literal["legacy", "stateless"]) -> int:
    """The JSON-RPC code for a classified failure: it never contradicts ``data``.

    Session-based (legacy) connections keep the custom -32001 (timeout) and
    -32002 (permission denied) of Issue #163; 2026-07-28 marks that sub-range
    as legacy, so the stateless era uses the standard codes only.
    """
    if era == "legacy":
        if failure.fields.get("cause") == "timeout":
            return -32001  # Custom: Tool execution timeout
        if failure.error == "permission_denied":
            return -32002  # Custom: Permission denied
    if failure.error == "validation_error":
        return -32602  # Standard: Invalid params
    return -32603  # Standard: Internal error


async def _send_transport_failure(
    send: Send,
    exc: BaseException,
    *,
    body: Any,
    era: Literal["legacy", "stateless"],
    session_id: str | None = None,
) -> None:
    """Answer an exception outside tool dispatch as a JSON-RPC error (#1742).

    Replaces the bare HTTP 500s (``text/plain`` "Internal Server Error", or
    ``{"error": "Internal error"}`` when a session could not be opened). The
    body is a JSON-RPC error whose ``data`` carries ``cause``,
    ``correlation_id``, ``help`` and retry advice (``describe_transport_exception``);
    the exception text stays in the server log under the ``correlation_id``.
    HTTP 503 when a dependency was down or timed out (with ``Retry-After``
    only when repeating the request is safe), 500 for anything else.

    Args:
        send: ASGI send callable.
        exc: The exception.
        body: The parsed JSON-RPC request, when there is one: its ``id``,
            ``method`` and tool name shape the answer.
        era: Which JSON-RPC code set applies.
        session_id: Echoed in ``Mcp-Session-Id`` when a session was in use.
    """
    from mcp_server.tools._errors import (
        CAUSE_INTERNAL_ERROR,
        RETRY_AFTER_SECONDS,
        describe_transport_exception,
    )

    request = body if isinstance(body, dict) else {}
    params = request.get("params")
    failure = describe_transport_exception(
        exc,
        method=request.get("method"),
        tool_name=params.get("name") if isinstance(params, dict) else None,
    )
    cause = failure.fields.get("cause")
    headers: list[list[bytes]] = []
    if cause is None:
        status = 400  # a refusal the service raised outside dispatch
    elif cause == CAUSE_INTERNAL_ERROR:
        status = 500
    else:
        status = 503
        # Only when a repeat is safe: a write whose outcome is unknown keeps
        # its verify-before-retry advice in ``data`` and gets no automatic
        # retry hint an HTTP client might act on.
        if failure.fields.get("retryable") is True:
            headers.append([b"retry-after", str(RETRY_AFTER_SECONDS).encode()])
    if session_id:
        headers.append([b"mcp-session-id", session_id.encode()])
    await _send_json_error(
        send,
        status,
        {
            "jsonrpc": "2.0",
            "id": request.get("id"),
            "error": {
                "code": _jsonrpc_error_code(failure, era=era),
                "message": failure.message,
                "data": failure.jsonrpc_data(),
            },
        },
        headers,
    )


# Seconds a client should wait after the MCP authentication 503 (#1742).
_AUTH_RETRY_AFTER_SECONDS = 5


async def _send_auth_unavailable(send: Send, exc: BaseException) -> None:
    """503 for a request whose credentials could not be checked (#1742).

    The token lookup failed (database down, an unexpected error): the
    credential may well be valid, so this is not a 401 — no
    ``WWW-Authenticate`` challenge that would make the client re-authorize,
    and no exception text. The exception is logged under the
    ``correlation_id`` the body carries.
    """
    from mcp_server.tools._errors import classify_cause, new_correlation_id

    correlation_id = new_correlation_id()
    logger.error(
        f"MCP auth unavailable: cause={classify_cause(exc)}, "
        f"correlation_id={correlation_id}, exc_type={type(exc).__name__}",
        exc_info=exc,
    )
    await _send_json_error(
        send,
        503,
        {
            "error": "temporarily_unavailable",
            "error_description": "Could not verify credentials right now; retry shortly.",
            "correlation_id": correlation_id,
        },
        [[b"retry-after", str(_AUTH_RETRY_AFTER_SECONDS).encode()]],
    )


async def _end_session(
    send: Send,
    manager: Any,
    session_id: str | None,
    user_id: str,
    workspace_id: "UUID | None",
    *,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> None:
    """``DELETE /mcp``: end the caller's session (MCP session management).

    204 when the named session is the caller's; 404 when this server does not
    hold it (or it was already ended) or another user or workspace does; 400
    without a session id. An ended id is tombstoned for the idle timeout, so a
    later request naming it is 404 rather than re-adopted (#1740). A failed
    session lookup is the JSON-RPC transport failure GET and POST send
    (503 with ``Retry-After`` when retryable; #2074). A session of another host
    profile is answered like another user's (#3403).
    """
    if not session_id:
        await _send_json_error(
            send,
            400,
            {
                "error": "Missing session_id",
                "message": "DELETE requires the Mcp-Session-Id header of the session to end.",
            },
        )
        return
    try:
        lookup, _session = await manager.get_owned_session(
            session_id, user_id, workspace_id, host_profile=host_profile
        )
    except Exception as e:
        # #1742/#2074: same answer as a failed session lookup on POST and GET.
        logger.error(f"MCP DELETE /mcp session lookup failed: {e}", exc_info=True)
        await _send_transport_failure(send, e, body=None, era="legacy")
        return
    if lookup != "owned":
        logger.info(f"MCP DELETE /mcp: no session {session_id} for user={user_id} ({lookup})")
        await _send_session_not_found(send, session_id)
        return
    await manager.terminate_session(session_id)
    logger.info(f"MCP DELETE /mcp: session {session_id} ended by user={user_id}")
    await send({"type": "http.response.start", "status": 204, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def _send_method_not_allowed(send: Send) -> None:
    body = b"Method Not Allowed"
    await send(
        {
            "type": "http.response.start",
            "status": 405,
            "headers": [
                [b"allow", _MCP_ALLOWED_METHODS.encode()],
                [b"content-type", b"text/plain; charset=utf-8"],
                [b"content-length", str(len(body)).encode()],
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


async def _refuse_get_stream(
    send: Send,
    manager: Any,
    session_id: str | None,
    user_id: str,
    workspace_id: "UUID | None",
    *,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> None:
    """``GET /mcp``: 405, since this server offers no server-initiated stream (#2057).

    MCP Streamable HTTP lets a server answer the optional GET stream with an
    event stream or with ``405 Method Not Allowed``. This server sends no
    server-initiated requests or notifications, so it is 405; a 200 stream
    that ended at once made SDK clients reconnect in a tight loop.

    A named session is checked first, without being opened or re-adopted: one
    ended by DELETE, held by another user or workspace, or never minted here
    is the spec's 404, as on POST and DELETE. A server-minted id this server
    does not hold (lost on a restart or the idle timeout) gets 405, not 404:
    the client's next POST re-adopts it (#1686). No session id: 405, and no
    session is opened. A session of another host profile is answered like
    another user's (#3403).
    """
    if session_id:
        try:
            lookup, _session = await manager.get_owned_session(
                session_id, user_id, workspace_id, host_profile=host_profile
            )
        except Exception as e:
            # #1742: same answer as a failed session lookup on POST.
            logger.error(f"MCP GET /mcp session lookup failed: {e}", exc_info=True)
            await _send_transport_failure(send, e, body=None, era="legacy")
            return
        if lookup in ("terminated", "foreign") or (
            lookup == "missing" and not is_server_minted_session_id(session_id)
        ):
            logger.info(f"MCP GET /mcp: session {session_id[:100]!r} not usable ({lookup})")
            await _send_session_not_found(send, session_id)
            return
    logger.debug("MCP GET /mcp: 405, no server-initiated stream")
    await _send_method_not_allowed(send)


async def _answer_without_session(
    scope: Scope, receive: Receive, send: Send, method: str, path: str
) -> None:
    """Answer a request that no MCP handler serves, without touching sessions.

    405 for another method on ``/mcp``, 410 for the removed SSE endpoints
    (Issue #248: ``GET /sse`` and ``POST /messages/…``), 404 for any other path.
    """
    normalized_path = _normalize_mcp_path(path)
    if path in ("/mcp", "/mcp/"):
        logger.warning(f"MCP method not allowed: {method} {path}")
        await _send_method_not_allowed(send)
    elif method == "GET" and normalized_path == "/sse":
        # Issue #248: SSE transport removed (deprecated in MCP spec 2025-03-26)
        logger.warning(f"MCP SSE endpoint removed: {method} {normalized_path}")
        error_response = json.dumps(
            {
                "error": "SSE transport removed",
                "message": "SSE transport was deprecated in MCP spec 2025-03-26. Please use Streamable HTTP (POST /mcp).",
                "migration_guide": "https://modelcontextprotocol.io/specification/2025-03-26/basic/transports",
            }
        )
        await Response(
            error_response, status_code=410, headers={"Content-Type": "application/json"}
        )(scope, receive, send)
    elif method == "POST" and normalized_path.startswith("/messages/"):
        # Issue #248: Legacy POST /messages/ endpoint removed
        logger.warning(f"MCP legacy POST endpoint removed: {method} {normalized_path}")
        error_response = json.dumps(
            {
                "error": "Legacy endpoint removed",
                "message": "POST /messages/ was part of deprecated SSE transport. Please use POST /mcp.",
                "migration_guide": "https://modelcontextprotocol.io/specification/2025-03-26/basic/transports",
            }
        )
        await Response(
            error_response, status_code=410, headers={"Content-Type": "application/json"}
        )(scope, receive, send)
    else:
        logger.warning(f"MCP unsupported: {method} {path}")
        await Response("Not Found", status_code=404)(scope, receive, send)


async def _send_session_not_found(send: Send, session_id: str) -> None:
    await _send_json_error(
        send,
        404,
        {
            "jsonrpc": "2.0",
            "error": {
                "code": -32603,
                "message": _SESSION_NOT_FOUND_MESSAGE,
                "data": {
                    "session_id": session_id,
                    "action": "Send a new 'initialize' request without the Mcp-Session-Id header",
                },
            },
            "id": None,
        },
    )


async def handle_streamable_http_post(
    scope: Scope,
    receive: Receive,
    send: Send,
    session: "MCPSession",
    headers: dict,
) -> None:
    """Handle POST /mcp request (Streamable HTTP Transport).

    Implements MCP Specification 2025-03-26 unified endpoint.

    Args:
        scope: ASGI scope
        receive: ASGI receive
        send: ASGI send
        session: MCP session
        headers: Request headers dict
    """
    body_bytes = await _read_body(receive)

    try:
        body = json.loads(body_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        logger.error(f"MCP POST invalid JSON: {e}")
        await _send_json_error(
            send,
            400,
            {
                "jsonrpc": "2.0",
                "error": {"code": -32700, "message": "Parse error"},
                "id": None,
            },
        )
        return

    # A batch array used to pass the membership test below by list membership
    # and was 202'd as a "notification", leaving the client waiting for a
    # response that never came (#1541 review). #1740: 2025-03-26 requires
    # accepting batches, so a session that negotiated it gets them; any other
    # session keeps the single-message contract.
    if isinstance(body, list):
        if getattr(session, "protocol_version", None) in BATCH_PROTOCOL_VERSIONS:
            await _handle_batch(scope, send, session, body)
            return
        await _send_invalid_request(
            send,
            "Invalid Request: expected a single JSON-RPC object (batch arrays are not "
            "supported on this session's protocol version)",
        )
        return

    await _dispatch_message(scope, send, session, body)


async def _send_invalid_request(send: Send, message: str, request_id: Any = None) -> None:
    """HTTP 400 + JSON-RPC ``-32600`` Invalid Request."""
    await _send_json_error(
        send,
        400,
        {"jsonrpc": "2.0", "error": {"code": -32600, "message": message}, "id": request_id},
    )


class _CapturedResponse:
    """An ASGI ``send`` that keeps one buffered response instead of sending it.

    ``_dispatch_message`` answers every message with a single start + body
    pair; a batch collects those answers into one array (#1740).
    """

    def __init__(self) -> None:
        self.status = 0
        self.headers: dict[bytes, bytes] = {}
        self._body: list[bytes] = []

    async def __call__(self, message: dict[str, Any]) -> None:
        if message["type"] == "http.response.start":
            self.status = message["status"]
            self.headers = dict(message.get("headers", []))
        elif message["type"] == "http.response.body":
            self._body.append(message.get("body", b""))

    @property
    def payload(self) -> Any:
        """The decoded JSON body, or ``None`` for a bodiless (202) answer."""
        raw = b"".join(self._body)
        return json.loads(raw) if raw else None


def _is_jsonrpc_response(message: Any) -> bool:
    """A JSON-RPC response (to a server-initiated request): no method, a result or error."""
    return (
        isinstance(message, dict)
        and "method" not in message
        and "id" in message
        and ("result" in message or "error" in message)
    )


async def _handle_batch(scope: Scope, send: Send, session: "MCPSession", batch: list) -> None:
    """Serve a JSON-RPC batch on a session whose revision allows one (#1740).

    MCP 2025-03-26 (JSON-RPC batching and the Streamable HTTP POST rules):

    * ``initialize`` MUST NOT be part of a batch — the whole array is refused;
    * an array of notifications and/or responses only is answered 202, no body;
    * otherwise each message is dispatched as if it had been posted alone,
      in order, and the answers to the requests are returned as one array.
      A notification gets exactly what it gets posted alone — accepted, with
      no effect (this server acts on no client notification; ``tools/call``
      and the other methods are requests and need an ``id``) — and adds
      nothing to the array. Responses are dropped (this server sends no
      requests of its own, so none can be outstanding).

    The batch is answered 200 — or 403 with the ``insufficient_scope``
    challenge when one of its tool calls was refused for scope, so a client
    can step up just as it would for that call posted alone. The other
    elements still ran; their answers are in the array.
    """
    if not batch:
        await _send_invalid_request(send, "Invalid Request: empty batch")
        return
    if len(batch) > MAX_BATCH_MESSAGES:
        await _send_invalid_request(
            send, f"Invalid Request: a batch holds at most {MAX_BATCH_MESSAGES} messages"
        )
        return
    if any(isinstance(m, dict) and m.get("method") == "initialize" for m in batch):
        await _send_invalid_request(
            send, "Invalid Request: initialize must not be part of a JSON-RPC batch"
        )
        return

    answers: list[Any] = []
    challenge: bytes | None = None
    for message in batch:
        if _is_jsonrpc_response(message):
            continue
        captured = _CapturedResponse()
        try:
            await _dispatch_message(scope, captured, session, message)
        except Exception as e:
            # #1742: this element's answer is a JSON-RPC error with a
            # correlation_id; the elements before it ran and keep their answers.
            captured = _CapturedResponse()
            await _send_transport_failure(captured, e, body=message, era="legacy")
        payload = captured.payload
        if payload is None:  # a notification: 202, nothing to answer
            continue
        answers.append(payload)
        if challenge is None and captured.status == 403:
            challenge = captured.headers.get(b"www-authenticate")

    logger.debug(
        f"MCP batch (Streamable HTTP): messages={len(batch)}, answers={len(answers)}, "
        f"session={session.session_id}"
    )
    if not answers:
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        return

    headers: list[list[bytes]] = [
        [b"content-type", b"application/json"],
        [b"mcp-session-id", session.session_id.encode()],
    ]
    if challenge is not None:
        headers.append([b"www-authenticate", challenge])
    await send(
        {
            "type": "http.response.start",
            "status": 403 if challenge is not None else 200,
            "headers": headers,
        }
    )
    await send({"type": "http.response.body", "body": json.dumps(answers).encode()})


async def _dispatch_message(scope: Scope, send: Send, session: "MCPSession", body: Any) -> None:
    """Answer one decoded JSON-RPC message on a legacy session.

    Posted alone, or one element of a batch (``_handle_batch``). Every path
    sends exactly one response: a JSON body, or 202 without one for a
    notification.
    """
    # A JSON-RPC message is a single object. A scalar used to raise TypeError
    # on the membership test below (HTTP 500).
    if not isinstance(body, dict):
        await _send_invalid_request(send, "Invalid Request: expected a JSON-RPC object")
        return

    method = body.get("method")
    request_id = body.get("id")  # None for a notification

    # Every JSON-RPC message from the client — request or notification — must
    # name its method. This runs BEFORE the notification short-circuit: checked
    # after it, a malformed envelope with no ``id`` (``{}``, ``{"method": 5}``)
    # was silently 202'd as a "notification" and never reached the guard
    # (#1541 review). Without it, -32601 "Method not found: None" would also
    # blame a method the client never sent.
    if not isinstance(method, str) or not method:
        await _send_json_error(
            send,
            400,
            {
                "jsonrpc": "2.0",
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
                "id": request_id,
            },
        )
        return

    # A valid notification (string method, no "id") expects no response.
    if "id" not in body:
        shown = method[:100]
        logger.debug(f"MCP notification: method={shown!r}, session={session.session_id}")
        await send({"type": "http.response.start", "status": 202, "headers": []})
        await send({"type": "http.response.body", "body": b""})
        return

    # Handle initialize request
    if method == "initialize":
        logger.info(f"MCP initialize (Streamable HTTP): session={session.session_id}")

        # Echo the requested revision when it is a legacy one we advertise
        # through server/discover, so the two surfaces cannot contradict each
        # other; anything else negotiates down to the default, as before
        # (#1541). A modern revision is never echoed: 2026-07-28 has no
        # handshake, so there is no session-scoped form of it to agree on
        # (#1544).
        params = body.get("params")
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        protocol_version = (
            requested if requested in LEGACY_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
        )
        # #1740: the negotiated revision decides whether batches are accepted.
        session.protocol_version = protocol_version

        # #1621: ``InitializeResult.instructions`` ("MAY be added to the system
        # prompt"). Codex reads it from initialization; ChatGPT-class clients
        # read the same string from ``server/discover``. Computed once per
        # session here; DB-free unless the URL or an agent binding selects a
        # guardrail context, or the opt-in last-used fallback applies.
        from mcp_server.tools._helpers import get_mcp_key_workspace_scope

        instructions, _private = await build_instructions(
            user_id=session.user_id,
            query_string=scope.get("query_string", b""),
            key_workspace_id=get_mcp_key_workspace_scope(),
            era="legacy",
        )

        # Session ID is returned in the mcp-session-id header
        await _send_jsonrpc_result(
            send,
            session,
            request_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": SERVER_CAPABILITIES,
                "serverInfo": server_info(request_profile_id(scope)),
                "instructions": instructions,
            },
        )
        return

    # Handle tools/list request
    elif method == "tools/list":
        logger.debug(f"MCP tools/list (Streamable HTTP): session={session.session_id}")

        from mcp_server.tools._profiles import ToolProfileError, select_tool_definitions
        from mcp_server.tools.restricted import restricted_definitions, restricted_mode_active

        # #3417: the fixed tool set, whatever the URL selects.
        if restricted_mode_active():
            await _send_jsonrpc_result(
                send, session, request_id, {"tools": restricted_definitions()}
            )
            return

        # #1601 / #1849 / #2354: the endpoint URL (``?profile=`` / ``?tools=`` /
        # ``?add_tools=``) picks what is listed; without either this is the core profile. It is a
        # view, not an authorization boundary — ``tools/call`` below never
        # reads it, so an unlisted tool stays callable under the usual role
        # checks (clients, however, call listed tools only; ``describe_tools``
        # names the rest). The exception is ``?strict=1`` (#3363, ``_call_gate``).
        try:
            tools = select_tool_definitions(scope.get("query_string"))
        except ToolProfileError as e:
            logger.warning(
                f"MCP tools/list rejected (Streamable HTTP): reason={e.message!r}, "
                f"session={session.session_id}"
            )
            # HTTP 200 + JSON-RPC error, like the other errors of this handler.
            await _send_json_error(
                send,
                200,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": -32602, "message": e.message},
                },
                [[b"mcp-session-id", session.session_id.encode()]],
            )
            return
        # #2929: a connector key is offered the connector worker's tools only.
        from mcp_server.tools._connector_scope import tools_for_credential

        tools, _narrowed = tools_for_credential(tools)
        await _send_jsonrpc_result(send, session, request_id, {"tools": tools})
        return

    # Handle tools/call request
    elif method == "tools/call":
        logger.debug(f"MCP tools/call (Streamable HTTP): session={session.session_id}")

        # Params first (#1686), as the stateless era does: a call without a
        # tool name is invalid params, whatever the token's scope.
        call_params = body.get("params")
        call_name = call_params.get("name") if isinstance(call_params, dict) else None
        if not isinstance(call_name, str) or not call_name:
            await _send_json_error(
                send,
                200,  # HTTP 200 + JSON-RPC error, like the other errors of this handler
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: 'name' must be a non-empty string",
                    },
                },
                [[b"mcp-session-id", session.session_id.encode()]],
            )
            return

        # #1742: as on the stateless era (and the MCP SDK), ``arguments`` is
        # an object or absent/null. A string used to reach the tool and come
        # back as raw Python text; an integer, as -32603.
        call_arguments = call_params.get("arguments")
        if call_arguments is not None and not isinstance(call_arguments, dict):
            await _send_json_error(
                send,
                200,  # HTTP 200 + JSON-RPC error, like the other errors of this handler
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {
                        "code": -32602,
                        "message": "Invalid params: 'arguments' must be an object",
                    },
                },
                [[b"mcp-session-id", session.session_id.encode()]],
            )
            return

        # #1686: the OAuth scope check, from this request's token — never the
        # session's, which may have been opened with another one.
        if await _reject_insufficient_scope(
            send,
            request_id,
            call_name,
            jsonrpc_code=-32002,  # Custom: Permission denied (see the catch-all below)
            host_profile=request_profile_id(scope),
        ):
            return

        tool_name = None
        try:
            # Extract tool parameters
            params = body.get("params", {})
            tool_name = params.get("name")
            arguments = params.get("arguments") or {}

            logger.debug(f"MCP calling tool: {tool_name}")

            # Call the tool through extracted helper function
            from api.correlation import client_session_scope
            from mcp_server.tools import execute_tool_call

            # Issue #245: context_id is now in arguments, not session.
            # #2122: ``_meta['ai.kagura/sessionId']`` names this call's session.
            with client_session_scope(params.get("_meta")):
                result = await execute_tool_call(
                    tool_name=tool_name,
                    arguments=arguments,
                    user_id=session.user_id,
                    workspace_id=session.workspace_id,  # Issue #204: workspace info
                )

            await _send_jsonrpc_result(
                send, session, request_id, _tool_call_result(result, tool=tool_name)
            )
            return

        except Exception as e:
            # #1684: ``execute_tool_call`` turns handler exceptions into tool
            # results, so this only sees failures in the plumbing around it.
            # The numeric codes are the same set (Issue #163: -32001 / -32002
            # are custom); message and ``data`` come from the shared error
            # vocabulary, which logs the exception with a correlation_id and
            # never returns an unexpected exception's text or type.
            from mcp_server.tools._errors import describe_tool_exception

            failure = describe_tool_exception(tool_name, e)
            # The numeric code follows the classification, so it never
            # contradicts ``data`` (a ValueError subclass is a server failure,
            # an httpx timeout is a timeout).
            error_code = _jsonrpc_error_code(failure, era="legacy")

            error_response = {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {
                    "code": error_code,
                    "message": failure.message,
                    "data": failure.jsonrpc_data(),
                },
            }
            error_body = json.dumps(error_response).encode()

            await send(
                {
                    "type": "http.response.start",
                    "status": 200,
                    "headers": [[b"content-type", b"application/json"]],
                }
            )
            await send({"type": "http.response.body", "body": error_body})
            return

    # Issue #1541: everything below used to fall through to a "legacy
    # transport" path that dereferenced ``session.transport`` — an attribute
    # MCPSession has not had since #248 (SSE removal) — so ANY other
    # id-bearing request was a guaranteed AttributeError → HTTP 500. ChatGPT
    # opens every session with ``server/discover`` (MCP 2026-07-28) and hit
    # it on each connector registration. Notifications never reach here (202
    # above); requests are answered explicitly, and the unknown case is a
    # JSON-RPC ``-32601`` instead of a crash.

    # Handle ping request (spec utility; MUST answer with an empty result)
    elif method == "ping":
        logger.debug(f"MCP ping (Streamable HTTP): session={session.session_id}")
        await _send_jsonrpc_result(send, session, request_id, {})
        return

    # Handle server/discover request (MCP 2026-07-28 discovery).
    # ``mcp_asgi_app`` routes every ``server/discover`` to the stateless
    # handler (#1544), so this branch only keeps the handler total for direct
    # callers.
    elif method == "server/discover":
        logger.debug(f"MCP server/discover (Streamable HTTP): session={session.session_id}")
        from mcp_server.tools._helpers import get_mcp_key_workspace_scope

        instructions, private = await build_instructions(
            user_id=session.user_id,
            query_string=scope.get("query_string", b""),
            key_workspace_id=get_mcp_key_workspace_scope(),
            era="legacy",
        )
        await _send_jsonrpc_result(
            send,
            session,
            request_id,
            _discover_result(instructions, private=private, host_profile=request_profile_id(scope)),
        )
        return

    # Unknown / unimplemented request method → -32601 Method not found.
    # HTTP 200 + JSON-RPC error, like the tools/call error path above: this
    # handler is the legacy (initialize-handshake) half of the server, and the
    # 404 + -32601 shape belongs to the *modern* (2026-07-28) contract, which
    # ``transport_stateless`` answers for requests carrying modern ``_meta``.
    # ``method`` is client-supplied and unbounded: repr() + a length cap keep a
    # crafted value from forging log lines or bloating the echoed message.
    shown_method = method[:100]
    logger.info(
        f"MCP unknown method (Streamable HTTP): method={shown_method!r}, "
        f"session={session.session_id}"
    )
    await _send_json_error(
        send,
        200,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"Method not found: {shown_method}"},
        },
        [[b"mcp-session-id", session.session_id.encode()]],
    )


def _authorization_count(scope: Scope) -> int:
    """How many ``Authorization`` headers the request carries."""
    return sum(name == b"authorization" for name, _value in scope.get("headers", []))


def _on_its_side(app: ASGIApp) -> ASGIApp:
    """Run each call on the workspace side of its host profile (#3423).

    The session middleware sets the same side for a mounted endpoint; an
    embedder may call it without that middleware.
    """

    @functools.wraps(app)
    async def call(scope: Scope, receive: Receive, send: Send) -> None:
        with request_side(request_profile_id(scope)):
            await app(scope, receive, send)

    return call


@_on_its_side
async def mcp_asgi_app(scope: Scope, receive: Receive, send: Send) -> None:
    """ASGI app for MCP over Streamable HTTP with multi-client support.

    Issue #248: SSE transport removed (deprecated in MCP spec 2025-03-26).

    Supports (Streamable HTTP spec 2025-03-26):
    - POST /mcp: MCP endpoint (tools, prompts, resources)
    - DELETE /mcp: end the caller's session
    - GET /mcp: 405, no server-initiated stream (#2057)

    Multi-Client Architecture:
        Each client gets an isolated MCP session with its own MCP Server instance.

    Authentication:
        - Authorization header: Bearer {api_key} (recommended)
        - If no auth: uses "default_user" (local development only)

    Session Management:
        - Session ID from mcp-session-id header (or auto-generated)
        - Sessions isolated per user_id + session_id
        - Inactive sessions cleaned up after timeout

    Args:
        scope: ASGI scope dict
        receive: ASGI receive callable
        send: ASGI send callable
    """
    method = scope.get("method", "UNKNOWN")
    path = scope.get("path", "")

    logger.debug(f"MCP request: {method} {path}")

    # Extract headers
    headers = dict(scope.get("headers", []))

    # Debug: header names only — values carry credentials (Authorization, Cookie).
    logger.debug(f"MCP headers: {sorted(name.decode('latin-1')[:100] for name in headers)}")

    # #3403: the host profile of the request, resolved once. The Origin
    # check, the credentials and the MCP session all depend on it.
    host_profile = request_profile_id(scope)

    # #1740: Origin before anything else — authentication included, so a
    # refused cross-origin request learns nothing about the credentials it
    # rode on.
    if await _reject_disallowed_origin(headers, send, host_profile=host_profile):
        return

    # Authenticate request (Issue #155: Support both Authorization header and session cookie)
    auth_header = headers.get(b"authorization")
    cookie_header = headers.get(b"cookie")

    # Debug: Log auth sources (presence only)
    logger.debug(f"MCP auth_header: {auth_header is not None}")
    logger.debug(f"MCP cookie_header: {cookie_header is not None}")

    # #3428: an additional host profile limits its requests. A token that was
    # refused again and again in this minute is not looked up any more.
    limits = (
        ProfileRequestLimits(scope, host_profile=host_profile)
        if host_profile != DEFAULT_PROFILE_ID
        else None
    )
    if limits is not None and (refusal := await limits.before_lookup()) is not None:
        await _send_too_many_requests(send, refusal)
        return

    try:
        # #3420: which of two credentials counts must not depend on their order.
        # The default profile takes the last one, as it always did.
        if host_profile != DEFAULT_PROFILE_ID and _authorization_count(scope) > 1:
            raise AuthenticationError("Malformed Authorization header: more than one was sent")

        # Try Authorization header first, then session cookie
        # Issue #245: context_id removed from auth (now required in tool args)
        user_id, _, api_key_workspace_id = await authenticate_mcp_request(
            authorization_header=auth_header,
            cookie_header=cookie_header,  # Issue #155: Add session cookie support
            # #3374: a session cookie counts only on its own host profile.
            host_profile=host_profile,
            # #3390: decided by the session middleware in front of this endpoint.
            profile_access=handed_on_access(scope),
        )

        # #3419: a request on an additional host profile works in the account's
        # workspace of that profile. Decided by the request's profile, on every
        # request, before an MCP session is opened or looked up; the URL and the
        # settings of the default profile are not read for it below.
        connection: ProfileConnection | None = None
        if limits is not None:
            resolved = await resolve_profile_connection(user_id, host_profile=host_profile)
            if isinstance(resolved, ProfileConnectionRefusal):
                await limits.refused()
                await _refuse_profile_connection(send, resolved.reason, host_profile)
                return
            connection = resolved
            # #3428: the minute of the account, before the body is read.
            if (refusal := await limits.accepted(user_id, connection)) is not None:
                await _send_too_many_requests(send, refusal)
                return

        # Issue #963: record the PURE credential workspace scope (None unless this
        # request is authenticated with a workspace-scoped API key or belongs to
        # an additional host profile) so the context-resolution chokepoints can
        # confine such a credential to its workspace. NOT the conflated
        # workspace_id below — the latter becomes the user's *current* workspace
        # for OAuth2/session/global-key auth and would over-confine those callers.
        from mcp_server.tools._default_context import select_default_context
        from mcp_server.tools._helpers import (
            get_mcp_default_context_selection,
            set_mcp_credential_default_context,
            set_mcp_default_context_selection,
            set_mcp_guardrails_selection,
            set_mcp_key_workspace_scope,
            set_mcp_profile_context_unavailable,
            set_mcp_tool_view_query,
        )

        if connection is None:
            query = scope.get("query_string", b"")
            set_mcp_key_workspace_scope(api_key_workspace_id)
        else:
            query = b""
            set_mcp_key_workspace_scope(connection.workspace_id)
            set_mcp_credential_default_context(connection.context_id)
            set_mcp_profile_context_unavailable(connection.context_unavailable)

        # #1621: the URL's ``?guardrails=`` switch, parsed once per request
        # (pure, no I/O) at the same seam so the ``get_context_info`` handler
        # can honour ``?guardrails=off`` without threading a parameter through
        # the tool dispatch. ``build_instructions`` re-parses the same bytes.
        # #3419: off on an additional host profile; an absent parameter would
        # leave the ``get_context_info`` lane on.
        from services.guardrail_digest import GuardrailSelection, select_guardrail_context

        set_mcp_guardrails_selection(
            select_guardrail_context(query) if connection is None else GuardrailSelection("off")
        )
        # #1849: the same URL picks what ``tools/list`` shows; ``describe_tools``
        # and ``recall`` with explore hints derive the view from these bytes when
        # (and only when) they need it.
        set_mcp_tool_view_query(query)
        # #2125: ``?context=<uuid>`` names the connection's default context;
        # the tool dispatcher fills a missing ``context_id`` from it. Pure parse
        # here, per request on both eras (sessions are not extended).
        set_mcp_default_context_selection(select_default_context(query))

        # RFC-0002 P0-4 (#1277): parse W3C traceparent + baggage into the
        # per-request correlation contextvar at the same auth seam (sibling of
        # the #963 key-workspace scope). Advisory-only — never fails the
        # request; missing/invalid headers → server-generated trace/span.
        # #2122: a client-supplied ``Kagura-Session-Id`` names the request's
        # session when baggage did not (both eras; ``_meta`` overrides it per
        # tools/call, see ``client_session_scope``).
        from api.correlation import (
            CLIENT_SESSION_HEADER,
            build_correlation_from_headers,
            set_correlation,
        )

        def _hdr(name: bytes) -> str | None:
            raw = headers.get(name)
            return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw

        try:
            set_correlation(
                build_correlation_from_headers(
                    traceparent=_hdr(b"traceparent"),
                    baggage=_hdr(b"baggage"),
                    surface="mcp",
                    client_session_id=_hdr(CLIENT_SESSION_HEADER.encode("ascii")),
                )
            )
        except Exception:  # pragma: no cover - defensive; correlation is advisory
            set_correlation(None)

        # #3000: how this request's workspace is decided (``tools._workspace_binding``):
        # the account's workspace of an additional host profile, else
        # the URL's workspace, else a workspace-scoped key's, else the workspace
        # of the connection's default context when it passes the check, else
        # the user's current workspace (unbound). Reset first, so nothing of an
        # earlier request in the same context survives a refusal below.
        from mcp_server.tools._helpers import get_mcp_credential_default_context
        from mcp_server.tools._workspace_binding import (
            WorkspaceBinding,
            resolve_default_context_binding,
            set_mcp_workspace_binding,
        )

        set_mcp_workspace_binding(None)
        workspace_id_from_url = scope.get("workspace_id_from_url") if connection is None else None
        binding: WorkspaceBinding
        # Issue #169: For workspace-scoped API keys, use workspace_id from key; otherwise get from user
        if connection is not None:
            workspace_id = connection.workspace_id
            binding = "profile"
        elif api_key_workspace_id:
            workspace_id = api_key_workspace_id
            binding = "key"
        elif workspace_id_from_url:
            workspace_id = await _get_user_workspace_id(user_id)
            binding = "url"
        else:
            # #3000: one indexed read, only when a default context is set; a
            # failed read raises to the 503 below (#1742).
            default_workspace_id = await resolve_default_context_binding(
                user_id,
                get_mcp_default_context_selection(),
                get_mcp_credential_default_context(),
            )
            if default_workspace_id is not None:
                workspace_id = default_workspace_id
                binding = "default_context"
            else:
                workspace_id = await _get_user_workspace_id(user_id)
                binding = "unbound"

        logger.debug(f"MCP authenticated: user={user_id}, workspace={workspace_id}")

        # Issue #XXX: Validate workspace_id from URL matches API key workspace
        # This enables workspace-scoped URLs for Claude Desktop multi-workspace support
        if workspace_id_from_url:
            if api_key_workspace_id:
                # API Key authentication: Strict validation required
                if workspace_id is None or str(workspace_id) != workspace_id_from_url:
                    logger.warning(
                        f"MCP workspace mismatch (API Key): url={workspace_id_from_url}, key={workspace_id}"
                    )
                    await _send_json_error(
                        send,
                        403,
                        {
                            "error": "workspace_mismatch",
                            "error_description": "API key workspace does not match URL workspace. "
                            "Use an API key scoped to this workspace.",
                        },
                    )
                    return
            else:
                # OAuth2 authentication: Allow workspace switching if user is a member
                from uuid import UUID

                from db.base import get_db

                try:
                    workspace_uuid = UUID(workspace_id_from_url)
                except ValueError:
                    logger.warning(f"MCP invalid workspace UUID in URL: {workspace_id_from_url}")
                    await _send_json_error(
                        send,
                        400,
                        {
                            "error": "invalid_request",
                            "error_description": "Invalid workspace ID in URL.",
                        },
                    )
                    return

                # Check if user is a member of the workspace. A failed query
                # raises to the 503 below (#1742), never a 400 or 403.
                async with contextlib.aclosing(get_db()) as sessions:
                    async for db in sessions:
                        from sqlalchemy import select

                        from models.auth import WorkspaceMember

                        result = await db.execute(
                            select(WorkspaceMember).where(
                                WorkspaceMember.workspace_id == workspace_uuid,
                                WorkspaceMember.user_id == user_id,
                            )
                        )
                        member = result.scalar_one_or_none()

                        # #3423: a workspace of another host profile answers
                        # like one the account does not belong to.
                        if member and await id_in_scope(db, workspace_uuid):
                            workspace_id = workspace_uuid
                            logger.debug(f"MCP OAuth2 workspace switch: {workspace_id_from_url}")
                        else:
                            logger.warning(
                                f"MCP OAuth2 not a member: url={workspace_id_from_url}, user={user_id}"
                            )
                            await _send_json_error(
                                send,
                                403,
                                {
                                    "error": "access_denied",
                                    "error_description": "You are not a member of this workspace.",
                                },
                            )
                            return
                        break

        set_mcp_workspace_binding(binding)
        # #3165: the bound workspace is the scope a refused request is
        # recorded in (access events for people). An unbound connection
        # leaves it unset: the account's current workspace applies.
        if binding != "unbound" and workspace_id is not None:
            from auth.history_principal import set_history_scope_workspace

            set_history_scope_workspace(workspace_id)

    except AuthenticationError as auth_error:
        from utils.exceptions import InvalidTokenError, TokenExpiredError, TokenRevokedError

        # Authentication failed - send 401 with RFC 6750 compliant headers
        logger.warning(f"MCP auth failed: {auth_error}")
        # #3428: before the answer, so a client that hangs up is counted too.
        if limits is not None:
            await limits.refused()

        # Map exception type to RFC 6750 §3.1 error code.
        # RFC 6750 limits the error attribute to "invalid_request",
        # "invalid_token", and "insufficient_scope" — internal error codes
        # like AUTH-001/AUTH-003 must NOT leak into the challenge header.
        # An invalid, expired, revoked or other-audience token is
        # invalid_token; a request without credentials gets a challenge with
        # no error code (#1686); anything else (a malformed Authorization
        # header) is invalid_request.
        error_code = "invalid_request"
        error_description = str(auth_error)

        if isinstance(auth_error, (TokenExpiredError, TokenRevokedError, InvalidTokenError)):
            error_code = "invalid_token"
            error_description = getattr(auth_error, "error_description", str(auth_error))

        if isinstance(auth_error, MissingCredentialsError):
            www_authenticate = _bearer_challenge(host_profile=host_profile)
        else:
            www_authenticate = _bearer_challenge(
                error=error_code,
                error_description=error_description,
                host_profile=host_profile,
            )

        await _send_json_error(
            send,
            401,
            {"error": error_code, "error_description": error_description},
            [[b"www-authenticate", www_authenticate]],
        )
        return
    except Exception as auth_error:
        # #1742: the credentials could not be checked (a failed token or
        # membership lookup), which says nothing about whether they are valid.
        # 503, not a 401 that would make the client re-authorize.
        await _send_auth_unavailable(send, auth_error)
        return

    # Era split (#1544). Runs after authentication and the workspace checks
    # above, so both eras inherit them, and BEFORE any session handling: a
    # modern (MCP 2026-07-28) request is stateless — it neither needs nor mints
    # an ``Mcp-Session-Id``, and a stale one on it is ignored rather than 404'd.
    # ``/mcp/`` is what the FastAPI routes normalize to; ``/mcp`` is the raw
    # ASGI mount.
    parsed_body: Any = None  # the JSON-RPC request, for a transport failure's answer (#1742)
    if method == "POST" and path in ("/mcp", "/mcp/"):
        body_bytes = await _read_body(receive)
        try:
            parsed_body = json.loads(body_bytes.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            parsed_body = None  # the legacy handler owns the -32700 answer

        # #3428: the further messages of a batch count too, before any of them
        # runs. A longer list is a 400 that runs nothing.
        if (
            limits is not None
            and isinstance(parsed_body, list)
            and 2 <= len(parsed_body) <= MAX_BATCH_MESSAGES
            and (refusal := await limits.batch(len(parsed_body) - 1)) is not None
        ):
            await _send_too_many_requests(send, refusal)
            return

        if _is_modern_request(parsed_body):
            from mcp_server.transport_stateless import handle_stateless_post

            tracked = _StartTrackingSend(send)
            try:
                await handle_stateless_post(
                    tracked,
                    parsed_body,
                    headers,
                    user_id=user_id,
                    workspace_id=workspace_id,
                    query_string=scope.get("query_string", b""),  # #1601 tool profile
                    host_profile=host_profile,
                )
            except Exception as e:
                if tracked.started:
                    logger.error(f"MCP stateless handler exception: {e}", exc_info=True)
                    raise
                # #1742: a JSON-RPC error with a correlation_id, not a bare 500.
                await _send_transport_failure(send, e, body=parsed_body, era="stateless")
            return

        receive = _replay_receive(body_bytes)

    # Get or create session. Priority: URL path, header, query parameter.
    session_id = _extract_session_id(method, path, headers, scope.get("query_string", b""))

    session_manager = get_session_manager()

    # Session management logic (#1686)
    # POST /mcp: open a session when none is named; a named session is
    #   used when it is the caller's, re-adopted when this server does not
    #   hold it and the id is server-minted, and answered 404 when another
    #   user or workspace holds it, it was ended by DELETE, or it was never
    #   minted here (#1740).
    # DELETE /mcp: end the caller's session (204) and tombstone its id.
    # GET /mcp: 405 (no server-initiated stream, #2057) after the same 404
    #   checks; never opens or re-adopts a session.
    # Anything else — including the removed POST /messages/ and GET /sse
    # endpoints (410) — is answered without touching the session store.
    if method == "DELETE" and path in ("/mcp", "/mcp/"):
        await _end_session(
            send, session_manager, session_id, user_id, workspace_id, host_profile=host_profile
        )
        return
    if method == "GET" and path in ("/mcp", "/mcp/"):
        await _refuse_get_stream(
            send, session_manager, session_id, user_id, workspace_id, host_profile=host_profile
        )
        return
    if method == "POST" and path in ("/mcp", "/mcp/"):
        # NEW: Streamable HTTP endpoint. ``/mcp/`` is what the FastAPI routes
        # hand over for every /mcp, /mcp/ and /mcp/w/{id} request, ``/mcp``
        # the raw ASGI mount: the same rules for both.
        if not session_id:
            # No session named (``initialize``): open one
            # under a server-minted id. Issue #245: context_id removed.
            try:
                session = await session_manager.get_or_create_session(
                    user_id=user_id,
                    workspace_id=workspace_id,  # Issue #146
                    host_profile=host_profile,
                )
            except Exception as e:
                logger.error(f"MCP {method} /mcp session creation failed: {e}", exc_info=True)
                await _send_transport_failure(send, e, body=parsed_body, era="legacy")
                return
            logger.info(f"MCP {method} /mcp: created new session: {session.session_id}")
        else:
            # Ownership before activity: only the caller's own session is
            # touched, so a rejected one still idles out.
            try:
                lookup, session = await session_manager.get_owned_session(
                    session_id, user_id, workspace_id, host_profile=host_profile
                )
            except Exception as e:
                # #1742: same answer as a failure opening a session.
                logger.error(f"MCP {method} /mcp session lookup failed: {e}", exc_info=True)
                await _send_transport_failure(send, e, body=parsed_body, era="legacy")
                return
            if lookup == "terminated":
                # #1740: ended by DELETE — the spec's 404, never re-adopted.
                logger.info(f"MCP {method} /mcp: session {session_id} was terminated")
            elif lookup == "missing" and not is_server_minted_session_id(session_id):
                # #1740: never issued by this server (a client-chosen id), so
                # there is nothing to re-adopt — the spec's 404.
                logger.info(
                    f"MCP {method} /mcp: unknown session id {session_id[:100]!r} "
                    "is not server-minted"
                )
            elif lookup == "missing":
                # Not held here: expired, or lost on a restart or deploy. It
                # is re-adopted for the authenticated caller under the same
                # id, so a client that cannot re-initialize after a 404 keeps
                # working across restarts and idle timeouts (#1686). Only an
                # id in the server-minted shape qualifies (#1740).
                try:
                    session = await session_manager.get_or_create_session(
                        user_id=user_id,
                        workspace_id=workspace_id,  # Issue #146
                        session_id=session_id,
                        host_profile=host_profile,
                    )
                except PermissionError:
                    # Adopted by another caller, or ended, in the meantime.
                    session = None
                except Exception as e:
                    logger.error(f"MCP {method} /mcp session creation failed: {e}", exc_info=True)
                    await _send_transport_failure(send, e, body=parsed_body, era="legacy")
                    return
                else:
                    logger.info(
                        f"MCP {method} /mcp: re-adopted unknown session {session_id} "
                        f"for user={user_id}"
                    )
            elif session is not None:
                logger.debug(f"MCP {method} /mcp: using existing session: {session.session_id}")
            if session is None:
                # Another user's, workspace's or host profile's session, a
                # terminated one, or an id this server never minted: MCP
                # session management — 404, and the client re-initializes.
                await _send_session_not_found(send, session_id)
                return

    else:
        # Every other method or path: answered without opening a session, so
        # no session is ever created under a client-supplied id here (#1686).
        await _answer_without_session(scope, receive, send, method, path)
        return

    logger.debug(
        f"MCP handling: {method} {_normalize_mcp_path(path)} (session={session.session_id})"
    )
    _default_correlation_session(session.session_id)

    # Only POST /mcp gets here: the unified Streamable HTTP endpoint (MCP spec
    # 2025-03-26). Every other method and path was answered above.
    tracked_send = _StartTrackingSend(send)
    send = tracked_send
    try:
        await handle_streamable_http_post(scope, receive, send, session, headers)
    except Exception as e:
        if tracked_send.started:
            logger.error(f"MCP handler exception: {e}", exc_info=True)
            raise
        # #1742: a JSON-RPC error with a correlation_id, not a bare 500.
        await _send_transport_failure(
            send, e, body=parsed_body, era="legacy", session_id=session.session_id
        )
