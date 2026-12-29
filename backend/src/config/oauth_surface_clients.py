"""Settings parsing for the clients bound to the API+MCP audience (#3360).

``OAUTH_SURFACE_AUDIENCE_CLIENTS`` lists OAuth client ids, separated by
commas. For a listed client the server binds a token to the audience that
names the deployment's REST API and MCP endpoint together, when the token
request names no ``resource`` (``auth.oauth2_server.default_surface_audience``).
Empty (the default) lists none.

ASCII whitespace around an id is dropped and a repeated id counts once. An id
is compared exactly, case included. The setting holds no secret; a malformed
entry refuses startup with a message that names its position, never its value.
That the audience exists in this deployment is checked in ``config.settings``.
"""

from __future__ import annotations

import re
from functools import lru_cache

ENV_NAME = "OAUTH_SURFACE_AUDIENCE_CLIENTS"

# ``oauth_clients.client_id`` holds at most 48 characters.
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,47}")
_WHITESPACE = " \t\r\n"


@lru_cache(maxsize=8)
def parse_surface_audience_clients(raw: str | None) -> frozenset[str]:
    """Parse and validate ``OAUTH_SURFACE_AUDIENCE_CLIENTS``.

    Cached per raw value (the result is immutable).

    Args:
        raw: The env value as read by Settings. Blank means no client.

    Returns:
        The listed client ids.

    Raises:
        ValueError: An entry is empty (also after a trailing comma) or is not
            a client id. The message names the one-based position only.
    """
    if raw is None or not raw.strip(_WHITESPACE):
        return frozenset()
    client_ids = [entry.strip(_WHITESPACE) for entry in raw.split(",")]
    for position, client_id in enumerate(client_ids, start=1):
        if not _CLIENT_ID_RE.fullmatch(client_id):
            raise ValueError(
                f"{ENV_NAME}: entry {position} is not a client id (1 to 48 characters of "
                "A-Z, a-z, 0-9, '.', '_' or '-', starting with a letter or digit)"
            )
    return frozenset(client_ids)
