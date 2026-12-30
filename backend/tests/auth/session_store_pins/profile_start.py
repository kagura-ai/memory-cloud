"""Pins of the session-store ratchet: the start of a host profile by an account.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``. A file is listed in ``FILES`` by the
change that adds it (#3401).
"""

from __future__ import annotations

FILES: frozenset[str] = frozenset({"api/routes/profile_start.py", "services/profile_start.py"})

PINNED: dict[tuple[str, str], int] = {
    ("api/routes/profile_start.py", "create_session"): 1,
}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("services/profile_start.py", "issue_start_ticket", "StartTicket"): 1,
    ("services/profile_start.py", "StartTicket._build", "cls"): 1,
    # Decided again under the row lock of the account.
    ("services/profile_start.py", "confirm_profile_start", "profile_access"): 1,
    ("services/profile_start.py", "confirm_profile_start", "stage_initial_acceptance"): 1,
    # The confirmation: the transaction, then a session as of a password
    # sign-in, under a grant of its own.
    ("api/routes/profile_start.py", "confirm_start", "confirm_profile_start"): 1,
    ("api/routes/profile_start.py", "confirm_start", "_write_started_session"): 1,
    ("api/routes/profile_start.py", "confirm_start", "_complete_password_sign_in"): 1,
    ("api/routes/profile_start.py", "confirm_start", "_safe_redirect_url"): 1,
    ("api/routes/profile_start.py", "_write_started_session", "create_session"): 1,
    ("api/routes/profile_start.py", "_write_started_session", "decide_session_grant"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {}

ACCESS_WRITES: dict[tuple[str, str], int] = {
    ("services/profile_start.py", "confirm_profile_start"): 1,
}

ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {}
