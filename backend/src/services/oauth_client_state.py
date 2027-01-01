"""What a consent page rests on, as one value (#3413).

The page names a client and asks for a scope; the checks behind it use the
client's redirect URIs, its authentication method and its secret. The digest
below stands for all of them, so that an answer to the page, and the grant it
leads to, can be compared with the client as it is at that moment.
"""

from __future__ import annotations

import json

from auth.deployment_clients import deployment_check
from models.auth import OAuth2Client
from utils.hashing import sha256_hex


def client_state_digest(client: OAuth2Client) -> str:
    """SHA-256 over what a consent page rests on.

    The name, the redirect URIs, the scope, the authentication method and the
    digest of the secret. For a client of the deployment settings the name is
    the row's, which the page shows, and the rest is that of the settings
    entry, which the checks use (``auth.deployment_clients``).

    Reads settings only. The value is an input of the consent token
    (``auth.consent_csrf``): it is neither logged nor put on a page.

    Returns:
        64 lowercase hex characters, or ``""`` for a client that passes no
        check; a caller refuses the empty value.
    """
    gate = deployment_check(client)
    if gate.governed and gate.entry is None:
        return ""
    entry = gate.entry
    if entry is not None:
        values = [
            client.client_name,
            list(entry.redirect_uris),
            entry.scope,
            entry.token_endpoint_auth_method,
            entry.client_secret_sha256,
        ]
    else:
        values = [
            client.client_name,
            list(client.redirect_uris or []),
            client.scope,
            client.token_endpoint_auth_method,
            client.client_secret_hash,
        ]
    # JSON keeps the values apart: two lists of values never give one string.
    return sha256_hex(json.dumps(values, ensure_ascii=True, separators=(",", ":")))
