"""Pins of the session-store ratchet: e-mail sign-up.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``.
"""

from __future__ import annotations

FILES: frozenset[str] = frozenset(
    {
        "api/routes/email_signup.py",
        "services/email_signup_service.py",
    }
)

PINNED: dict[tuple[str, str], int] = {
    # Email sign-up completion.
    ("api/routes/email_signup.py", "_create_password_session"): 1,
}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("api/routes/email_signup.py", "complete_email_signup", "_create_password_session"): 1,
    ("api/routes/email_signup.py", "complete_email_signup", "_safe_redirect_url"): 1,
    ("api/routes/email_signup.py", "complete_email_signup", "_prepare_profile_workspace"): 1,
    # The request: whether a new account may be created on its profile, then
    # the task that carries an additional profile to the pending row (#3391).
    ("api/routes/email_signup.py", "request_email_signup", "require_profile_access"): 1,
    ("api/routes/email_signup.py", "request_email_signup", "add_task"): 1,
    ("services/email_signup_service.py", "process_signup_request", "request"): 1,
    # Whether the existing account may use the profile its notice links to.
    ("services/email_signup_service.py", "EmailSignupService.request", "profile_access"): 1,
    # The link: compared with the profile of the request that opens it.
    ("api/routes/email_signup.py", "preview_email_signup", "preview"): 1,
    ("api/routes/email_signup.py", "complete_email_signup", "complete"): 1,
    ("services/email_signup_service.py", "EmailSignupService.preview", "_live_request"): 1,
    ("services/email_signup_service.py", "EmailSignupService.complete", "_live_request"): 1,
    # The two decisions for the new account, before the hash and before
    # anything of the account is staged.
    (
        "services/email_signup_service.py",
        "EmailSignupService.complete",
        "require_profile_access",
    ): 1,
    ("services/email_signup_service.py", "EmailSignupService.complete", "_create"): 1,
    ("services/email_signup_service.py", "EmailSignupService._create", "require_profile_access"): 1,
    # The terms acceptance, stored with the profile.
    (
        "services/email_signup_service.py",
        "EmailSignupService._create",
        "stage_initial_acceptance",
    ): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {}

ACCESS_WRITES: dict[tuple[str, str], int] = {
    # The row of an account created on an additional profile, in the
    # transaction that creates the account.
    ("services/email_signup_service.py", "EmailSignupService._create"): 1,
}

ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {}
