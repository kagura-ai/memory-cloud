"""Tool profiles: the endpoint URL picks which tools ``tools/list`` returns.

Issue #1601. ``tools/list`` handed every client all of the registry — about
25,000 tokens of schemas, paid again on every session by a client that loads
them eagerly — although most sessions use a handful of memory tools. The server
cannot control a client's caching, but the client's local MCP configuration
already stores the endpoint URL, so that is where the choice lives::

    /mcp/w/{workspace_id}?profile=core
    /mcp/w/{workspace_id}?tools=remember,recall,reference
    /mcp/w/{workspace_id}?add_tools=list_edges

``tools`` is an explicit allowlist and wins over ``profile``. With neither, the
list is the ``core`` profile (#1849 — ``DEFAULT_PROFILE``); ``profile=full`` is
exactly ``get_tool_definitions()``. ``add_tools`` adds names to the profile
the URL selects (#2354) and is ignored when ``tools`` is present. A tool left out of the list stays callable
(unless the URL sets ``strict=1``, below):
``describe_tools`` names the hidden ones and returns their schemas on request.

A profile is a VIEW, NOT AN AUTHORIZATION BOUNDARY. It filters ``tools/list``:
without ``strict=1`` ``tools/call`` never gates on it (except that the google view refuses
``describe_tools`` and ``guide``, see ``_google_profile``), so a tool left out of the list
stays callable, subject to the same role checks as before. Two tools read the URL's view for
their reply: ``describe_tools``, and ``recall``, which leaves out ``explore``
hints where the URL does not list that tool (#2470). Do not use a profile
to restrict what a key can do — that is what workspace and context roles are
for.

``strict=1`` (#3363) makes ``tools/call`` refuse a tool the same URL's view does
not list (``_call_gate``), and ``describe_tools`` describe only the listed ones.
The caller still chooses the URL: the switch reduces what an agent can be
talked into calling on that connection, not what its credential may do.

``profile=google`` (#2773) is the core set without ``describe_tools`` and
``guide`` (Google's connected-apps policy refuses discovery functions and tool
prose that points at other tools), served with the prose and ``recall``
annotations of ``_google_profile``; ``add_tools`` cannot bring the two back.
``profile=microsoft`` (#2778) is the same view under a second name, for
Microsoft 365 Copilot: everything that reads "the google view" (the list, the
instructions, the replies, recall's learning switch) reads both names.
``profile=muse`` (#3335) is a third name for it, for a Muse connector, whose
review asks that the search tool declare itself read-only.

``profile=write`` (#3107) lists the four tools an agent that only saves
memories calls (``WRITE_TOOLS``), and the server instructions on it name only
those (``transport.WRITE_INSTRUCTIONS_HOWTO``). Its descriptions and replies
are the core ones; ``add_tools`` adds to it like to ``core``.
"""

from urllib.parse import parse_qsl

from mcp_server.tools._definitions import get_tool_definitions
from mcp_server.tools._google_profile import apply_google_surface
from utils.logger import get_logger

logger = get_logger(__name__)

# The memory read/write loop plus what it needs to find its way around:
# contexts (including their lifecycle — create, update, delete; #1973), tags,
# pinned and upcoming memories, feedback. Registry order (the order
# ``tools/list`` answers in), pinned by ``tests/mcp_server/test_tool_profiles.py``
# together with a character budget — adding a tool here costs every ``core`` client.
# ``merge_contexts`` and ``update_search_config`` stay out: rare, and the former
# is destructive to the source context. ``explore`` left in #2470: an opt-in for
# questions that follow a chain of decisions, not part of the default path.
CORE_TOOLS: tuple[str, ...] = (
    "remember",
    "remember_batch",
    "update_memory",
    "recall",
    "reference",
    "recall_upcoming",
    "load_pinned",
    "forget",
    "restore_memory",
    "create_edge",
    "get_context_info",
    "list_contexts",
    "list_tags",
    "create_context",
    "update_context",
    "delete_context",
    "feedback",
    "guide",
    "describe_tools",
    "list",
    "changes_since",
    "bootstrap",
)

# #2773: the core set for Google's connected apps, without the discovery tool
# and the manual (both exist to point at other tools). Its prose and recall's
# annotations come from ``_google_profile``.
GOOGLE_PROFILE = "google"
GOOGLE_EXCLUDED_TOOLS = frozenset({"describe_tools", "guide"})
GOOGLE_TOOLS: tuple[str, ...] = tuple(n for n in CORE_TOOLS if n not in GOOGLE_EXCLUDED_TOOLS)
# #2778: Microsoft 365 Copilot gets the google view under its own name (an
# alias: same tools, prose, annotations, instructions and replies). Copilot
# runs ``readOnlyHint: true`` tools without asking, and its Researcher agent
# uses only those, so the read-only ``recall`` of this view is what it needs.
MICROSOFT_PROFILE = "microsoft"
# #3335: a Muse connector gets the same view under a third name. Its review
# reads ``recall``'s hints, and only this view's ``recall`` makes no learning
# writes, so only here are the read-only hints true.
MUSE_PROFILE = "muse"
GOOGLE_VIEW_PROFILES = frozenset({GOOGLE_PROFILE, MICROSOFT_PROFILE, MUSE_PROFILE})

# #3107: an agent whose only job is to save memories (an end-of-session writer,
# a capture hook): the four write tools, about 30% of the core list. Registry
# order; its size is pinned next to the core list's. The context comes from the
# prompt, ``?context=`` or the credential's default, since ``list_contexts`` and
# ``bootstrap`` are not listed (both stay callable unless the URL sets strict=1).
WRITE_PROFILE = "write"
WRITE_TOOLS: tuple[str, ...] = ("remember", "remember_batch", "update_memory", "forget")

# ``None`` = no filter. Insertion order is the order error messages list them in.
PROFILES: dict[str, tuple[str, ...] | None] = {
    "full": None,
    "core": CORE_TOOLS,
    GOOGLE_PROFILE: GOOGLE_TOOLS,
    MICROSOFT_PROFILE: GOOGLE_TOOLS,
    MUSE_PROFILE: GOOGLE_TOOLS,
    WRITE_PROFILE: WRITE_TOOLS,
}

# What ``tools/list`` returns when the URL selects nothing (#1849). ``full``
# remains one query parameter away; ``tools/call`` reads a profile only with ``strict=1``.
DEFAULT_PROFILE = "core"

# Names read from one ``tools`` (or ``add_tools``) value; the rest is ignored. The registry holds
# far fewer tools, so a longer list is a mistake or abuse, never a real request.
MAX_TOOL_NAMES = 100

# The query string is client-supplied: what gets logged or echoed back in an
# error message is capped so a crafted URL cannot bloat either.
_SHOWN_NAMES = 20
_SHOWN_CHARS = 64

# #3363: the switch that holds ``tools/call`` to the view, and its values
# (``0`` is the same as no switch). Anything else is an error, so a mistyped
# value does not leave a connection open that was meant to be strict.
STRICT_PARAM = "strict"
_STRICT_VALUES = {"1": True, "0": False}


class ToolProfileError(Exception):
    """The URL's ``profile`` / ``tools`` / ``add_tools`` / ``strict`` cannot be served.

    The transports answer it with JSON-RPC ``-32602`` (invalid params);
    ``message`` is written for the person fixing their MCP configuration.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _shown(names: list[str]) -> list[str]:
    return [name[:_SHOWN_CHARS] for name in names[:_SHOWN_NAMES]]


def _read_names(
    value: str, param: str, known: set[str], *, quiet: bool = False
) -> tuple[set[str], list[str]]:
    """The known and the unknown names in a comma-separated ``value``.

    Trimmed, case-sensitive, de-duplicated; only the first ``MAX_TOOL_NAMES``
    are read. Unknown names (and a cut-off tail) are logged once, with
    ``param`` naming the query parameter they came from, unless ``quiet``.
    """
    parts = value.split(",", MAX_TOOL_NAMES)
    truncated = len(parts) > MAX_TOOL_NAMES
    # dict.fromkeys: de-duplicate, keep the order the client wrote.
    requested = list(
        dict.fromkeys(name for part in parts[:MAX_TOOL_NAMES] if (name := part.strip()))
    )
    unknown = [name for name in requested if name not in known]
    if (unknown or truncated) and not quiet:
        logger.info(
            "mcp_tool_profile_names_ignored",
            param=param,
            unknown=_shown(unknown),
            unknown_count=len(unknown),
            truncated=truncated,
        )
    return set(requested) - set(unknown), unknown


def _read_params(query_string: bytes | str | None) -> dict[str, str]:
    """The URL's query parameters, the first value winning when one repeats."""
    if isinstance(query_string, bytes):
        query_string = query_string.decode("utf-8", "replace")
    params: dict[str, str] = {}
    for key, value in parse_qsl(query_string or "", keep_blank_values=True):
        params.setdefault(key, value)
    return params


def is_google_view(query_string: bytes | str | None) -> bool:
    """Whether this URL's view is the ``google`` profile (#2773) or an alias of it.

    ``profile=google``, ``profile=microsoft`` (#2778) or ``profile=muse`` (#3335; trimmed, as
    ``select_tool_definitions`` reads it) and no ``tools=``, which wins over
    ``profile``. ``None`` (no request) is not.
    """
    if query_string is None:
        return False
    params = _read_params(query_string)
    return "tools" not in params and params.get("profile", "").strip() in GOOGLE_VIEW_PROFILES


def is_write_view(query_string: bytes | str | None) -> bool:
    """Whether this URL's view is the ``write`` profile (#3107).

    Read like ``is_google_view``: ``profile=write`` (trimmed) and no ``tools=``.
    ``add_tools`` does not change the answer: the four write tools are still
    listed, so instructions naming them stay true.
    """
    if query_string is None:
        return False
    params = _read_params(query_string)
    return "tools" not in params and params.get("profile", "").strip() == WRITE_PROFILE


def tool_profile_label(query_string: bytes | str | None) -> str | None:
    """The tool view a request's URL selects, as a log label (#3172).

    ``"tools"`` for an explicit ``tools=`` allowlist (it wins over
    ``profile``), else the ``profile`` key (trimmed) or ``DEFAULT_PROFILE``
    when the URL names none. ``add_tools`` does not change the label.
    ``None`` with no request, and for a ``profile`` value that names no
    profile: a client-made-up string is never logged.
    """
    if query_string is None:
        return None
    params = _read_params(query_string)
    if "tools" in params:
        return "tools"
    profile = params.get("profile", DEFAULT_PROFILE).strip()
    return profile if profile in PROFILES else None


def _strict_switch(params: dict[str, str]) -> bool:
    """The ``strict`` switch in the parsed parameters; an invalid value raises."""
    if STRICT_PARAM not in params:
        return False
    value = params[STRICT_PARAM].strip()
    if value not in _STRICT_VALUES:
        raise ToolProfileError(
            f"Invalid params: unknown value {value[:_SHOWN_CHARS]!r} for the "
            f"'{STRICT_PARAM}' query parameter. Valid values: {', '.join(_STRICT_VALUES)}."
        )
    return _STRICT_VALUES[value]


def strict_view_requested(query_string: bytes | str | None) -> bool:
    """Whether this URL holds ``tools/call`` to its view (``strict=1``, #3363).

    Read like the other parameters: percent-decoded, trimmed, the first value
    winning. ``False`` with no request, without the switch and for ``strict=0``.

    Raises:
        ToolProfileError: the switch has another value, a blank one included.
    """
    return _strict_switch(_read_params(query_string))


def select_tool_definitions(query_string: bytes | str | None, *, quiet: bool = False) -> list[dict]:
    """Return the tool definitions the endpoint URL asks ``tools/list`` for.

    Reads these query parameters (the first value wins when one repeats; every
    other parameter is left alone):

    - ``tools``: comma-separated tool names. Names are trimmed, case-sensitive
      and de-duplicated; only the first ``MAX_TOOL_NAMES`` are read. Unknown
      names are ignored and logged once.
    - ``profile``: a key of ``PROFILES``. Not read when ``tools`` is present.
    - ``add_tools`` (#2354): names added to the profile (the given one, or
      ``DEFAULT_PROFILE``), read like ``tools``. Unknown names are ignored and
      logged; matching none is not an error, the profile alone still answers.
      Ignored (and logged) when ``tools`` is present. Under ``profile=google``
      (and its aliases ``microsoft`` and ``muse``) ``describe_tools`` and ``guide`` are
      ignored (and logged) too.
    - ``strict`` (#3363): ``1`` or ``0``. Checked here, so that an invalid
      value fails ``tools/list``; it does not change the list.

    Args:
        query_string: The raw ASGI ``scope["query_string"]`` (percent-encoded
            bytes), the same as ``str``, or ``None``.
        quiet: Leave out the log lines on ignored names (the strict check reads
            the view on every call).

    Returns:
        The selected definitions, always in registry order. With no selection
        this is the ``DEFAULT_PROFILE`` (core) list; ``profile=full`` is
        ``get_tool_definitions()`` unchanged; ``profile=google`` and
        its aliases (``microsoft``, ``muse``) carry the google prose and annotations
        (``_google_profile``).

    Raises:
        ToolProfileError: ``profile`` names no known profile, ``tools``
            matches no known tool, or ``strict`` is neither ``1`` nor ``0``.
    """
    params = _read_params(query_string)
    _strict_switch(params)
    definitions = get_tool_definitions()
    known = {tool["name"] for tool in definitions}

    if "tools" in params:
        if "add_tools" in params and not quiet:
            # The allowlist keeps its exact meaning: a URL that already names
            # its tools is not widened by a second parameter.
            logger.info(
                "mcp_tool_profile_add_tools_ignored",
                reason="tools_present",
                add_tools=params["add_tools"][:_SHOWN_CHARS],
            )
        wanted, unknown = _read_names(params["tools"], "tools", known, quiet=quiet)
        if not wanted:
            named = f" (unknown: {', '.join(map(repr, _shown(unknown)))})" if unknown else ""
            raise ToolProfileError(
                f"Invalid params: the 'tools' query parameter matches no known tool{named}. "
                "List tools without it to see the valid names."
            )
        return [tool for tool in definitions if tool["name"] in wanted]

    profile = DEFAULT_PROFILE
    if "profile" in params:
        profile = params["profile"].strip()
        if profile not in PROFILES:
            raise ToolProfileError(
                f"Invalid params: unknown tool profile {profile[:_SHOWN_CHARS]!r}. "
                f"Valid profiles: {', '.join(PROFILES)}."
            )
    selected = PROFILES[profile]
    if selected is None:  # ``full`` already lists everything ``add_tools`` could add.
        return definitions
    wanted = set(selected)
    if "add_tools" in params:
        added, _ = _read_names(params["add_tools"], "add_tools", known, quiet=quiet)
        if profile in GOOGLE_VIEW_PROFILES and added & GOOGLE_EXCLUDED_TOOLS:
            if not quiet:
                logger.info(
                    "mcp_tool_profile_names_ignored",
                    param="add_tools",
                    excluded=sorted(added & GOOGLE_EXCLUDED_TOOLS),
                    profile=profile,
                )
            added -= GOOGLE_EXCLUDED_TOOLS
        wanted |= added
    selected_tools = [tool for tool in definitions if tool["name"] in wanted]
    if profile in GOOGLE_VIEW_PROFILES:
        return apply_google_surface(selected_tools)
    return selected_tools


def tool_view_names(query_string: bytes | str | None, *, quiet: bool = False) -> frozenset[str]:
    """Names ``tools/list`` returns for this URL (the default profile with no selection).

    Raises:
        ToolProfileError: the selection is broken — the same error ``tools/list`` fails with.
    """
    return frozenset(tool["name"] for tool in select_tool_definitions(query_string, quiet=quiet))


def strict_view_names(query_string: bytes | str | None) -> frozenset[str] | None:
    """The names ``tools/call`` is held to on this URL, or ``None`` without the switch (#3363).

    Raises:
        ToolProfileError: the switch or, next to ``strict=1``, the selection is
            broken: the URL has no view to call into.
    """
    if not strict_view_requested(query_string):
        return None
    return tool_view_names(query_string, quiet=True)


def not_listed_reason(name: str, query_string: bytes | str | None) -> str | None:
    """Why this URL's ``tools/list`` does not name ``name``, for the caller to act on.

    ``None`` when it does, and for a ``query_string`` of ``None``: no request (a
    direct call) has no URL to hold against the tool. A broken selection answers
    with the error ``tools/list`` fails with, since the opt-in cannot work until
    that is fixed. The parameters are named without their ``?``: the URL may
    already have a query, and an existing list has to grow because the first
    value of a repeated parameter is the one read.
    """
    if query_string is None:
        return None
    try:
        if name in tool_view_names(query_string):
            return None
    except ToolProfileError as e:
        return e.message
    if is_google_view(query_string):
        # #2773: the google view's replies name no other tool.
        return "Not available on this connection."
    return (
        f"{name} is not listed on this connection: add it to the tools= or add_tools= "
        f"list in the MCP URL's query if it has one, otherwise add add_tools={name} or "
        "set profile=full."
    )
