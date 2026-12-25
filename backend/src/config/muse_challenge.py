"""Settings parsing for the Muse connector's domain verification file (#3335).

Muse's developer platform verifies a connector's MCP server by fetching
``/.well-known/muse-challenge/<token>`` from the server's host, without
credentials, and expects the plain text ``muse-challenge=<token>``. The
operator copies the token the platform shows into ``MUSE_CHALLENGE_TOKENS``.
A token proves control of the host and nothing else; it is not secret.
"""

from __future__ import annotations

import re

# A token is one URL path segment: RFC 3986 unreserved characters only, so the
# path that names it needs no encoding and cannot hold a ``/``.
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~-]{1,256}")


def parse_challenge_tokens(raw: str) -> tuple[str, ...]:
    """Parse ``MUSE_CHALLENGE_TOKENS`` (comma-separated).

    Blanks around a token and blank entries are skipped. The error names the
    token by position, never by value.

    Raises:
        ValueError: A token is not 1 to 256 letters, digits, ``.``, ``_``,
            ``~`` or ``-`` (a likely paste error), is ``.`` or ``..``, or is
            listed twice.
    """
    tokens = tuple(part.strip() for part in raw.split(",") if part.strip())
    for position, token in enumerate(tokens, start=1):
        if not _TOKEN_RE.fullmatch(token) or token in (".", ".."):
            raise ValueError(
                f"MUSE_CHALLENGE_TOKENS entry {position} must be 1 to 256 letters, "
                "digits, '.', '_', '~' or '-'"
            )
    if len(set(tokens)) != len(tokens):
        raise ValueError("MUSE_CHALLENGE_TOKENS lists a token twice")
    return tokens
