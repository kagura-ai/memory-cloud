"""The public base URL of the deployment (#3355).

One reader for ``FRONTEND_URL``, the origin every user-facing link, redirect
and discovery document is built from. Pure: imports only ``os``, so modules
that must stay free of the settings import can use it.

The value is read from the process environment on every call. It is not
cached and does not go through ``Settings``: a change of the variable is seen
by the next call, and a value that exists only in the settings' env file is
not seen here (``Settings.frontend_url`` is a separate reader).
"""

from __future__ import annotations

import os

_DEFAULT = "http://localhost:3000"


def frontend_base_url(*, strip_trailing_slash: bool = False) -> str:
    """Return ``FRONTEND_URL`` as it is set in the process environment.

    Args:
        strip_trailing_slash: Drop every trailing ``/`` (``str.rstrip("/")``).
            Nothing else is changed: no whitespace is removed, and an empty
            value stays empty.

    Returns:
        The value of ``FRONTEND_URL``, or ``http://localhost:3000`` when the
        variable is unset.
    """
    value = os.getenv("FRONTEND_URL", _DEFAULT)
    return value.rstrip("/") if strip_trailing_slash else value
