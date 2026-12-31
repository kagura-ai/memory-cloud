"""The pin tables of ``tests/auth/test_session_store_ratchet.py``, split by owner.

Each module holds the rows of the source files it lists in ``FILES``
(``shared`` holds every other file), so a change to one area of the code edits
one module. Every module defines the same six tables, and a seventh that is
keyed like ``READERS``:

- ``PINNED``: (file, callee) -> calls that create a session or add an account;
- ``READERS``: (file, function, reader) -> (references, treatment of an
  identity that is not full; the vocabulary is ``treatments.py``);
- ``RENEWING_READS``: (file, function) -> ``get_session`` references that renew;
- ``HOST_PROFILE_CALLS``: (file, function, callee) -> calls that pass
  ``host_profile=``;
- ``PROFILE_COMPARISONS``: (file, function, callee) -> calls that pass
  ``expected_profile=``;
- ``ACCESS_WRITES``: (file, function) -> calls of ``add_account_host_profile``;
- ``ACCESS_TREATMENT``: (file, function, reader) -> how the reader is treated
  for host profile access (the second vocabulary of ``treatments.py``); one
  row per row of ``READERS``.

The ratchet compares the merged tables below with what it finds under
``src`` and checks the split itself: the ``FILES`` sets are disjoint, every
row sits in the module that lists its file, and no key appears twice.
"""

from __future__ import annotations

from types import ModuleType
from typing import Any

from tests.auth.session_store_pins import (
    email_signup,
    oauth_grants,
    profile_oauth_connections,
    profile_start,
    request_paths,
    shared,
    sign_in_routes,
)

#: Every pin module; ``shared`` is the one without ``FILES``.
MODULES: tuple[ModuleType, ...] = (
    shared,
    sign_in_routes,
    request_paths,
    email_signup,
    profile_start,
    oauth_grants,
    profile_oauth_connections,
)
TABLES: tuple[str, ...] = (
    "PINNED",
    "READERS",
    "RENEWING_READS",
    "HOST_PROFILE_CALLS",
    "PROFILE_COMPARISONS",
    "ACCESS_WRITES",
)


def _merged(table: str) -> dict[Any, Any]:
    merged: dict[Any, Any] = {}
    for module in MODULES:
        merged.update(getattr(module, table))
    return merged


PINNED: dict[tuple[str, str], int] = _merged("PINNED")
READERS: dict[tuple[str, str, str], tuple[int, str]] = _merged("READERS")
RENEWING_READS: dict[tuple[str, str], int] = _merged("RENEWING_READS")
HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = _merged("HOST_PROFILE_CALLS")
PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = _merged("PROFILE_COMPARISONS")
ACCESS_WRITES: dict[tuple[str, str], int] = _merged("ACCESS_WRITES")
ACCESS_TREATMENT: dict[tuple[str, str, str], str] = _merged("ACCESS_TREATMENT")
