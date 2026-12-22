"""OAuth clients an operator allows to register dynamically (#3298).

Dynamic client registration accepts the clients built into
``api.routes.oauth``. An operator adds others at runtime through
``/api/v1/admin/oauth-registration-clients``: a name and one or more exact
redirect URIs, stored in ``oauth_registration_clients`` and
``oauth_registration_client_uris``.

This module holds what the registration endpoint and the admin routes share:
the provider value of such a client, the rules an entry's fields follow, and
the lookup registration makes. The rules:

- a redirect URI is an exact ``https`` URI on a DNS host. It is compared whole
  and as written, so a port, a query and a trailing ``/`` are allowed and are
  part of the comparison; nothing in it is ever a pattern;
- a name is 1 to 100 printable characters, trimmed, with at least one visible
  letter or digit, and unique under :func:`registration_client_name_key`.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from urllib.parse import urlsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.oauth_deployment_clients import (
    MAX_CLIENT_NAME_LENGTH,
    MAX_REDIRECT_URI_LENGTH,
    MAX_REDIRECT_URIS,
    exact_redirect_uri_problem,
)
from models.oauth_registration_client import (
    OAuthRegistrationClient,
    OAuthRegistrationClientUri,
)

__all__ = [
    "MAX_CLIENT_NAME_LENGTH",
    "MAX_REDIRECT_URIS",
    "MAX_REDIRECT_URI_LENGTH",
    "OPERATOR_REGISTERED_PROVIDER",
    "enabled_registration_redirect_uris",
    "registration_client_name_key",
    "registration_client_name_problem",
    "registration_redirect_uri_problem",
]

#: ``oauth_clients.provider`` of a client whose first accepted redirect URI
#: came from an operator's entry (a built-in URI before it gives the built-in
#: value, so the column does not list every client of an entry). One constant,
#: never the entry's name: a rename changes no stored client, and no entry can
#: take the value of a built-in provider. Only DCR stores it (manual creation
#: has a provider pattern that leaves it out, PUT cannot change a provider),
#: and no code gives it a rule of its own: its refresh tokens rotate and its
#: consent page is that of any client.
OPERATOR_REGISTERED_PROVIDER = "operator_registered"

_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
# Two labels or more, the last starting with a letter (so no IPv4 address),
# then an optional port (its range is checked by the shared validator).
_AUTHORITY_RE = re.compile(rf"(?:{_DNS_LABEL}\.)+(?=[A-Za-z]){_DNS_LABEL}(?::[0-9]{{1,5}})?")
_MAX_HOST_LENGTH = 253
# The Hangul fillers: letters by category that render as nothing. NFKC maps
# U+3164 and U+FFA0 to U+1160, so these two cover all four.
_BLANK_LETTERS = frozenset("\u115f\u1160")
# What may follow ``https://``: RFC 3986 characters without ``#``, ``[``, ``]``
# and ``*``, or a percent-encoding.
_URI_REST_RE = re.compile(r"(?:[A-Za-z0-9._~:/?@!$&'()+,;=-]|%[0-9A-Fa-f]{2})+")


def registration_redirect_uri_problem(uri: str) -> str | None:
    """Why ``uri`` cannot be an entry's redirect URI, or None when it can.

    The rules of a deployment-defined client's redirect URI
    (``exact_redirect_uri_problem``), and: only RFC 3986 characters, and a DNS
    name of two labels or more as the host. The answer never contains the URI.
    """
    problem = exact_redirect_uri_problem(uri)
    if problem is not None:
        return problem
    if not _URI_REST_RE.fullmatch(uri.removeprefix("https://")):
        return "a character that must be percent-encoded"
    parts = urlsplit(uri)
    if not _AUTHORITY_RE.fullmatch(parts.netloc) or len(parts.hostname or "") > _MAX_HOST_LENGTH:
        return "a host that is not a full DNS name"
    return None


def registration_client_name_key(name: str) -> str:
    """The form under which two names are the same.

    NFKC, case-folded, runs of blanks as one: ``"Example  App"``,
    ``"example app"`` and its full-width spelling share a key. Computed here
    and stored, so uniqueness does not depend on the database's collation.
    """
    folded = unicodedata.normalize("NFKC", unicodedata.normalize("NFKC", name).casefold())
    return " ".join(folded.split())


def registration_client_name_problem(name: str) -> str | None:
    """Why the trimmed ``name`` cannot be an entry's name, or None when it can."""
    if not name.isprintable():
        return "a character that is not printable"
    key = registration_client_name_key(name)
    if not any(c.isalnum() and c not in _BLANK_LETTERS for c in key):
        return "no visible letter or digit"
    if len(key) > MAX_CLIENT_NAME_LENGTH:
        return f"longer than {MAX_CLIENT_NAME_LENGTH} characters once normalised"
    return None


def enabled_registration_redirect_uris(session: Session, candidates: Sequence[str]) -> set[str]:
    """The ``candidates`` an enabled entry lists, compared whole and as written.

    One query for all of them, on the current rows (nothing is cached). A
    candidate no entry could hold is not sent to the database.
    """
    storable = {uri for uri in candidates if registration_redirect_uri_problem(uri) is None}
    if not storable:
        return set()
    listed = session.execute(
        select(OAuthRegistrationClientUri.redirect_uri)
        .join(
            OAuthRegistrationClient,
            OAuthRegistrationClient.id == OAuthRegistrationClientUri.client_id,
        )
        .where(
            OAuthRegistrationClient.enabled.is_(True),
            OAuthRegistrationClientUri.redirect_uri.in_(sorted(storable)),
        )
    ).scalars()
    return storable & set(listed)
