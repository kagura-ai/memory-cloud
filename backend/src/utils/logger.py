"""Structured logging with color support for Kagura Memory Cloud.

Based on structlog for structured logging with color output in Docker.
"""

import io
import logging
import os
import re
import sys
from typing import TextIO

import structlog

from auth.oidc_logging import redact_oidc_credentials
from utils.url_redact import redact_invite_tokens

# #1359: asyncpg composes CHECK/constraint-violation messages with a
# server-side ``DETAIL:  Failing row contains (...)`` payload — the FULL
# row, including memory content and details.location coordinates.
# SQLAlchemy's ``hide_parameters`` only suppresses bind-parameter echoes;
# it cannot touch this server-composed string. Redact from ``DETAIL:`` to
# the end of the value (DOTALL: row content may itself contain newlines,
# and anything after it — SQLAlchemy's ``[SQL: ...]`` suffix — is cheap
# to lose and safe-side to over-scrub).
_PG_DETAIL_RE = re.compile(r"DETAIL:.*", re.DOTALL)
_REDACTED = "DETAIL: [redacted]"

# #2809: a proxy's certificate permission call names a customer host in its
# query (``/internal/public-mcp-domains/tls-permission?domain=<name>``), and
# uvicorn's access line prints the path with its query. The whole query is
# replaced, whatever it holds; the path stays.
_TLS_PERMISSION_MARKER = "/public-mcp-domains/tls-permission"
_TLS_PERMISSION_QUERY_RE = re.compile(
    r"(/internal/public-mcp-domains/tls-permission/?\?)[^\s\"'#<>]*"
)
_TLS_PERMISSION_QUERY_REDACTED = r"\1domain=[REDACTED]"

# An authorize request carries the client's ``state`` and PKCE challenge in its
# query, and ``return_to`` repeats the whole address at the sign-in routes; the
# access line prints both. The value goes up to the next blank (``return_to``:
# or ``&``), quotes included: the sender chooses the bytes, so none may end it.
# Closing characters right before that end stay, as they mostly belong to the
# text around the address (``(url=...): ``, a JSON string); ``]`` is none of
# them, so that a text scrubbed twice reads the same.
_AUTHORIZE_MARKER = "/oauth/authorize"
_AUTHORIZE_QUERY_RE = re.compile(r"(/oauth/authorize/?\?)(\S+)")
_RETURN_TO_MARKER = "return_to="
_RETURN_TO_RE = re.compile(r"(\breturn_to=)([^\s&]+)")
_CLOSING = "\"'`)}>,;:\\"

# The callback of a Google or GitHub sign-in carries the authorization code and the
# state in its query, which uvicorn's access line prints. The whole query is
# replaced, whatever it holds; the path stays.
_PROVIDER_CALLBACK_RE = re.compile(r"(/auth/(?:google|github)/callback/?\?)[^\s\"'#<>]*")

# Whether setup_logger() has run in this process (see ensure_logger_configured).
_configured = False


def _redact_value(match: re.Match[str]) -> str:
    """``[REDACTED]`` for the value of ``match``; the closing characters after it stay."""
    value = match[2].rstrip(_CLOSING)
    return f"{match[1]}[REDACTED]{match[2][len(value) :]}" if value else match[0]


def _scrub_text(text: str) -> str:
    """Scrub one rendered string: postgres DETAIL (#1359) + invite tokens (#1581).

    #1581: closed-beta invite tokens ride in URLs by API contract (the preview
    PATH, the login ``?invite=`` QUERY), and URLs are what request logging
    records — ``path=request.url.path`` in the global exception handlers fires
    on every 404/410/429, so a rate-limited preview of a VALID link would log a
    live, account-granting token. Same chokepoint, same reasoning as DETAIL.

    #2809: the query of the custom-domain permission call names a customer
    host; it becomes ``domain=[REDACTED]``.

    The query of an OAuth authorize request, the value of ``return_to`` and the
    query of a provider callback (authorization code, state) become
    ``[REDACTED]``.
    """
    if "DETAIL:" in text:
        text = _PG_DETAIL_RE.sub(_REDACTED, text)
    if _TLS_PERMISSION_MARKER in text:
        text = _TLS_PERMISSION_QUERY_RE.sub(_TLS_PERMISSION_QUERY_REDACTED, text)
    if _AUTHORIZE_MARKER in text:
        text = _AUTHORIZE_QUERY_RE.sub(_redact_value, text)
    if _RETURN_TO_MARKER in text:
        text = _RETURN_TO_RE.sub(_redact_value, text)
    if "/callback" in text:
        text = _PROVIDER_CALLBACK_RE.sub(r"\1[REDACTED]", text)
    return redact_oidc_credentials(redact_invite_tokens(text))


def _scrub_detail(value):  # noqa: ANN001, ANN202
    """Recursively scrub DETAIL payloads from strings and containers.

    Nested containers matter (#1360 review): a handler logging
    ``results=[{"error": str(exc)}]`` would otherwise carry the failing
    row straight past a top-level-only scrub — the JSON renderer
    stringifies the structure AFTER the processors have run.
    """
    if isinstance(value, str):
        return _scrub_text(value)
    if isinstance(value, dict):
        return {key: _scrub_detail(item) for key, item in value.items()}
    if isinstance(value, list | tuple):
        return type(value)(_scrub_detail(item) for item in value)
    return value


def redact_pg_detail(logger, method_name, event_dict):  # noqa: ANN001, ANN201
    """structlog processor: scrub postgres DETAIL payloads (#1359).

    Runs on every event so ANY logger that stringifies a DB error (the
    global SQLAlchemyError handler's ``exc_info=True``, ad-hoc
    ``error=str(exc)`` fields, nested dict/list fields) hits one
    chokepoint. The constraint name before DETAIL survives for
    diagnosability; the failing-row payload never reaches log
    aggregation.

    #1581: the same pass also replaces closed-beta invite tokens in any
    string field (``path=``, f-string events, nested values) — see
    ``_scrub_text``. The name is kept for its existing call sites.
    """
    for key, value in event_dict.items():
        event_dict[key] = _scrub_detail(value)
    return event_dict


class _RedactingStdlibFormatter(logging.Formatter):
    """stdlib ``logging`` formatter that scrubs postgres DETAIL payloads (#1359).

    ``redact_pg_detail`` only runs inside the structlog pipeline, but ~30
    modules log via plain ``logging.getLogger(__name__)`` — including the
    secret store, the MCP transport/dispatch catch-alls, and the auth layer —
    whose asyncpg CHECK/IntegrityError text (both the interpolated message and
    the ``exc_info`` traceback) would otherwise reach stdout unredacted,
    defeating #1359 for that whole subset. Scrubbing the fully-rendered record
    catches the message and the appended traceback in one place, regardless of
    how the error reached the record (``msg``/``args``/``exc_info``).

    It WRAPS an inner formatter rather than owning the format string, so it can
    be layered over a host runtime's existing handler formatter (uvicorn, etc.)
    without changing the destination or the ``fmt``/date style — it only scrubs
    the final rendered text (Copilot review, #1359).
    """

    def __init__(self, inner: logging.Formatter | None = None) -> None:
        super().__init__()
        self._inner = inner if inner is not None else logging.Formatter("%(message)s")

    def format(self, record: logging.LogRecord) -> str:  # noqa: A003
        return _scrub_text(self._inner.format(record))


def _redacting_console_traceback(sio, exc_info) -> None:
    """Console exception formatter that scrubs DETAIL from tracebacks.

    The ConsoleRenderer renders exceptions itself (after all processors),
    so the dev branch needs the scrub inside the formatter — the JSON
    branch scrubs the ``format_exc_info``-rendered field instead.
    """
    buffer = io.StringIO()
    structlog.dev.plain_traceback(buffer, exc_info)
    sio.write(_scrub_text(buffer.getvalue()))


def _wrap_uvicorn_handlers() -> None:
    """Give uvicorn's own handlers the redacting formatter; idempotent.

    #1581: uvicorn's own loggers carry their own handlers and do NOT propagate
    to root, so the root-handler wrap in ``setup_logger()`` never sees them —
    and ``uvicorn.access`` prints the whole request line (path + query), i.e.
    exactly where a closed-beta invite token travels. Wrap them the same way:
    destination and format untouched, only the rendered text scrubbed. No-op
    outside uvicorn.
    """
    for uvicorn_logger_name in ("uvicorn", "uvicorn.access"):
        for handler in logging.getLogger(uvicorn_logger_name).handlers:
            if not isinstance(handler.formatter, _RedactingStdlibFormatter):
                handler.setFormatter(_RedactingStdlibFormatter(handler.formatter))


#: Stdlib loggers of provider libraries kept at WARNING whatever LOG_LEVEL says.
_QUIET_LIBRARY_LOGGERS = ("voyage",)


def setup_logger(
    log_level: str | None = None,
    enable_colors: bool = True,
    *,
    stream: TextIO | None = None,
) -> None:
    """Setup structured logger with color support.

    Args:
        log_level: Logging level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
            ``None`` (default) reads ``LOG_LEVEL`` from the environment and
            falls back to INFO; an explicit value wins over the environment.
        enable_colors: Enable color output (default: True)
        stream: Where rendered structlog lines go, and the stdlib root
            handler when this call installs one (default: stdout). Handlers
            the host runtime already installed keep their own destination.
            A one-shot CLI passes ``sys.stderr`` so stdout stays its report
            (#1788).

    A repeat call keeps the configured processor list instance and replaces
    its contents (#2167). Loggers cached on first use
    (``cache_logger_on_first_use``) hold that list, so they pick up the new
    chain, and ``structlog.testing.capture_logs()``, which edits the current
    list in place, still reaches them. Their level and output stream do not
    change: structlog freezes ``wrapper_class`` and ``logger_factory`` per
    logger on first use.
    """
    level_str = (log_level or os.getenv("LOG_LEVEL", "INFO")).upper()
    level = getattr(logging, level_str, logging.INFO)
    if stream is None:
        stream = sys.stdout

    # Configure stdlib logging so DB-error DETAIL payloads logged via plain
    # ``logging.getLogger(__name__)`` (the secret store, MCP transport, auth,
    # neural, etc.) are scrubbed just like the structlog pipeline — closing the
    # #1359 gap where basicConfig(format="%(message)s") shipped them verbatim.
    #
    # Preserve any handlers the host runtime (uvicorn) already installed on the
    # root logger — wrap their formatter with the redactor rather than clearing
    # them, so destinations/format are untouched and only DETAIL is scrubbed
    # (Copilot review). Only install our own handler when root has none yet.
    root_logger = logging.getLogger()
    root_logger.setLevel(level)
    if root_logger.handlers:
        for handler in root_logger.handlers:
            # Idempotent: don't double-wrap on a repeated setup_logger() call.
            if not isinstance(handler.formatter, _RedactingStdlibFormatter):
                handler.setFormatter(_RedactingStdlibFormatter(handler.formatter))
    else:
        stdlib_handler = logging.StreamHandler(stream)
        stdlib_handler.setFormatter(_RedactingStdlibFormatter(logging.Formatter("%(message)s")))
        root_logger.addHandler(stdlib_handler)

    _wrap_uvicorn_handlers()

    # Provider libraries that log request or error text through stdlib
    # logging: voyageai logs a failed request's error message at INFO and the
    # request body at DEBUG on "voyage". Their warnings still come through;
    # our own failure lines carry the error class and status instead.
    for name in _QUIET_LIBRARY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)

    # Determine if colors should be enabled
    use_colors = enable_colors and (os.getenv("LOG_COLORIZE", "true").lower() == "true")

    # Configure structlog
    processors = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.TimeStamper(fmt="iso", utc=False),
    ]

    if use_colors:
        # Color output for development. The redaction processor scrubs
        # string fields; the wrapped exception formatter scrubs the
        # traceback the renderer produces itself (#1359).
        processors.append(redact_pg_detail)
        processors.append(
            structlog.dev.ConsoleRenderer(
                colors=True,
                exception_formatter=_redacting_console_traceback,
            )
        )
    else:
        # JSON output for production. format_exc_info is load-bearing (#1339):
        # without it, exc_info=True serializes as a bare boolean and the
        # traceback is silently dropped — every exc_info caller (worker-app
        # lifecycle failure arms, the unhandled-exception handler) would emit
        # undiagnosable errors in production. The ConsoleRenderer branch above
        # renders exceptions itself and must NOT get this processor (structlog
        # docs: ConsoleRenderer + format_exc_info double-render).
        processors.append(structlog.processors.format_exc_info)
        # #1359: AFTER format_exc_info (the rendered ``exception`` field
        # must exist to be scrubbed), BEFORE the renderer.
        processors.append(redact_pg_detail)
        processors.append(structlog.processors.JSONRenderer())

    # #2167: keep the list identity, the way capture_logs() does — cached
    # loggers hold this list, and a new list would strand them.
    current = structlog.get_config()["processors"]
    if isinstance(current, list):
        current[:] = processors
        processors = current

    structlog.configure(
        processors=processors,
        wrapper_class=structlog.make_filtering_bound_logger(level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=stream),
        cache_logger_on_first_use=True,
    )
    global _configured
    _configured = True


def ensure_logger_configured() -> None:
    """Run ``setup_logger()`` with its defaults unless it already ran in this process.

    ``api.main`` calls this at import time, before the first log line of the
    import (route modules and middleware registration log while the app is
    built), so a uvicorn worker configures logging exactly once, as before. A
    process that configured logging first — pytest's ``tests/conftest.py``, a
    one-shot CLI writing to stderr — keeps its configuration instead of having
    it replaced on every ``api.main`` import (#2241).

    uvicorn's handlers are wrapped either way: a process that configured
    logging before uvicorn installed its handlers (uvicorn started from
    inside an already configured process) still gets them redacted (#1581).
    """
    if not _configured:
        setup_logger()
        return
    _wrap_uvicorn_handlers()


def get_logger(name: str | None = None) -> structlog.BoundLogger:
    """Get a logger instance.

    Args:
        name: Logger name (usually __name__)

    Returns:
        Configured structlog logger
    """
    return structlog.get_logger(name)


# Example usage:
# from utils.logger import get_logger
#
# logger = get_logger(__name__)
# logger.info("server_started", port=8080, version="0.1.0")
# logger.error("database_connection_failed", error=str(e), database="postgresql")
