"""Pins of the session-store ratchet: the start of a host profile by an account.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``. A file is listed in ``FILES`` by the
change that adds it (#3401).
"""

from __future__ import annotations

FILES: frozenset[str] = frozenset({"services/profile_start.py"})

PINNED: dict[tuple[str, str], int] = {}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("services/profile_start.py", "issue_start_ticket", "StartTicket"): 1,
    ("services/profile_start.py", "StartTicket._build", "cls"): 1,
    # Decided again under the row lock of the account.
    ("services/profile_start.py", "confirm_profile_start", "profile_access"): 1,
    ("services/profile_start.py", "confirm_profile_start", "stage_initial_acceptance"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {}

ACCESS_WRITES: dict[tuple[str, str], int] = {
    ("services/profile_start.py", "confirm_profile_start"): 1,
}

ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {}
