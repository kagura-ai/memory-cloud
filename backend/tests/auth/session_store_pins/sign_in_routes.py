"""Pins of the session-store ratchet: the sign-in routes and what they call.

See ``tests/auth/session_store_pins/__init__.py`` for the six tables of
``TABLES`` and ``ACCESS_TREATMENT``.
"""

from __future__ import annotations

from tests.auth.session_store_pins.treatments import (
    ACTIVE_REFUSAL,
    ALLOW_LISTED,
    BEHIND_REQUEST_DECISION,
    DECIDES_NAMED,
    EVERY_STATE,
    EXEMPT_CONTAINER,
    LIFT,
    LIVENESS,
    NAMED,
    PINNED_IDENTITY,
    SIGN_IN,
    SIGN_IN_PATH,
)

FILES: frozenset[str] = frozenset(
    {
        "api/routes/auth.py",
        "api/routes/passkeys.py",
        "api/routes/provider_link_confirm.py",
        "api/routes/me_oauth.py",
        "api/routes/me_account.py",
        "auth/roles.py",
        "services/provider_link_confirmation_service.py",
    }
)

# (file, callee) -> number of calls. Each one passes ``amr``.
PINNED: dict[tuple[str, str], int] = {
    # Google and GitHub callbacks: a new session, or an account added to one.
    ("api/routes/auth.py", "create_session"): 3,
    ("api/routes/auth.py", "add_account"): 2,
    # /auth/login without a second step, and /auth/mfa/verify.
    ("api/routes/auth.py", "_open_password_session"): 2,
    # _open_password_session itself.
    ("api/routes/auth.py", "_create_password_session"): 1,
    # Passkey sign-in and the passkey second step.
    ("api/routes/passkeys.py", "_create_password_session"): 2,
    # Link confirmation.
    ("api/routes/provider_link_confirm.py", "create_session"): 1,
}

READERS: dict[tuple[str, str, str], tuple[int, str]] = {
    ("api/routes/auth.py", "_complete_password_sign_in", "session_holds_user"): (2, SIGN_IN),
    ("api/routes/auth.py", "_maybe_link_redirect", "session_holds_user"): (2, PINNED_IDENTITY),
    ("api/routes/auth.py", "_maybe_link_redirect", "account_identity"): (1, PINNED_IDENTITY),
    ("api/routes/auth.py", "_take_add_account_intent", "get_session"): (1, ACTIVE_REFUSAL),
    ("api/routes/auth.py", "list_signed_in_accounts", "list_accounts"): (1, ALLOW_LISTED),
    ("api/routes/auth.py", "switch_active_account", "switch_account"): (1, ALLOW_LISTED),
    ("api/routes/auth.py", "switch_active_account", "account_identity"): (1, ALLOW_LISTED),
    ("api/routes/auth.py", "logout", "get_session"): (2, EVERY_STATE),
    ("api/routes/auth.py", "logout", "remove_account"): (1, EVERY_STATE),
    ("api/routes/me_account.py", "link_identity", "session_holds_user"): (1, NAMED),
    ("api/routes/me_account.py", "link_identity", "proven_within"): (1, NAMED),
    ("api/routes/me_account.py", "link_identity", "account_identity"): (1, NAMED),
    ("api/routes/me_account.py", "list_identity_links", "list_accounts"): (1, NAMED),
    ("api/routes/me_account.py", "list_identity_links", "proven_within"): (2, NAMED),
    ("api/routes/me_account.py", "list_identity_links", "account_identity"): (1, NAMED),
    ("api/routes/passkeys.py", "register_verify", "mark_second_factor"): (1, LIFT),
    ("api/routes/passkeys.py", "_prove", "proven_within"): (1, LIVENESS),
}

RENEWING_READS: dict[tuple[str, str], int] = {}

HOST_PROFILE_CALLS: dict[tuple[str, str, str], int] = {
    ("api/routes/auth.py", "google_callback", "create_session"): 1,
    ("api/routes/auth.py", "github_callback", "create_session"): 1,
    ("api/routes/auth.py", "_create_password_session", "create_session"): 1,
    ("api/routes/auth.py", "_open_password_session", "_create_password_session"): 1,
    ("api/routes/auth.py", "password_login", "_open_password_session"): 1,
    ("api/routes/auth.py", "mfa_verify", "_open_password_session"): 1,
    ("api/routes/passkeys.py", "authenticate_verify", "_create_password_session"): 1,
    ("api/routes/passkeys.py", "second_step_verify", "_create_password_session"): 1,
    ("api/routes/provider_link_confirm.py", "complete_provider_link", "create_session"): 1,
    # #3379: the grant is decided for the request's profile.
    ("api/routes/auth.py", "google_callback", "decide_session_grant"): 1,
    ("api/routes/auth.py", "github_callback", "decide_session_grant"): 1,
    ("api/routes/auth.py", "_create_password_session", "decide_session_grant"): 1,
    ("api/routes/provider_link_confirm.py", "complete_provider_link", "decide_session_grant"): 1,
    # #3389: a sign-in completes within the request's profile.
    ("api/routes/auth.py", "_complete_password_sign_in", "delete_user_sessions"): 1,
    ("api/routes/auth.py", "_complete_password_sign_in", "_prepare_profile_workspace"): 1,
    ("api/routes/auth.py", "_open_password_session", "_complete_password_sign_in"): 1,
    ("api/routes/passkeys.py", "authenticate_verify", "_complete_password_sign_in"): 1,
    ("api/routes/passkeys.py", "second_step_verify", "_complete_password_sign_in"): 1,
    (
        "api/routes/provider_link_confirm.py",
        "complete_provider_link",
        "_complete_password_sign_in",
    ): 1,
    # #3389: decided after the password, and again at the second step, which
    # finishes only on the profile that issued it.
    ("api/routes/auth.py", "password_login", "profile_access"): 1,
    ("api/routes/auth.py", "password_login", "remember_flow_profile"): 1,
    ("api/routes/auth.py", "password_login", "_safe_redirect_url"): 1,
    ("api/routes/auth.py", "password_login", "_answer_profile_start"): 1,
    ("api/routes/auth.py", "mfa_verify", "_require_pending_profile"): 1,
    ("api/routes/auth.py", "mfa_verify", "profile_access"): 1,
    ("api/routes/auth.py", "mfa_verify", "_safe_redirect_url"): 1,
    ("api/routes/auth.py", "mfa_verify", "_answer_profile_start"): 1,
    ("api/routes/auth.py", "_require_pending_profile", "flow_profile_matches"): 1,
    # The same comparison (off the event loop) and decision at the passkey step.
    ("api/routes/passkeys.py", "second_step_options", "to_thread"): 1,
    ("api/routes/passkeys.py", "second_step_verify", "to_thread"): 1,
    ("api/routes/passkeys.py", "second_step_verify", "require_profile_access"): 1,
    # Link confirmation: the pending record carries the profile; decided before
    # the record is taken and again under the row lock.
    (
        "services/provider_link_confirmation_service.py",
        "process_link_offer",
        "PendingProviderLink",
    ): 1,
    ("services/provider_link_confirmation_service.py", "PendingProviderLink._build", "cls"): 1,
    (
        "services/provider_link_confirmation_service.py",
        "ProviderLinkConfirmationService.complete",
        "require_profile_access",
    ): 1,
    (
        "services/provider_link_confirmation_service.py",
        "ProviderLinkConfirmationService.complete",
        "_link",
    ): 1,
    (
        "services/provider_link_confirmation_service.py",
        "ProviderLinkConfirmationService._link",
        "require_profile_access",
    ): 1,
    ("api/routes/provider_link_confirm.py", "complete_provider_link", "complete"): 1,
    # The switch decides for the account it activates.
    ("api/routes/auth.py", "switch_active_account", "require_profile_access"): 1,
    # The four starts keep the profile beside the state; the two sign-ins carry
    # the acceptance of the profile's terms.
    ("api/routes/auth.py", "google_login", "remember_flow_profile"): 1,
    ("api/routes/auth.py", "github_login", "remember_flow_profile"): 1,
    ("api/routes/me_oauth.py", "refresh_oauth", "remember_flow_profile"): 1,
    ("api/routes/me_account.py", "link_provider", "remember_flow_profile"): 1,
    ("api/routes/auth.py", "google_login", "_remember_accepted_terms"): 1,
    ("api/routes/auth.py", "github_login", "_remember_accepted_terms"): 1,
    # The provider callbacks: a state of another profile is an unknown one, the
    # early decision, the profile's terms, a new account, the sweep, the offer.
    ("api/routes/auth.py", "google_callback", "flow_profile_matches"): 1,
    ("api/routes/auth.py", "google_callback", "_take_accepted_terms"): 1,
    ("api/routes/auth.py", "google_callback", "require_profile_access"): 1,
    # The owner of the identity may also start an additional profile: a ticket.
    ("api/routes/auth.py", "google_callback", "profile_access"): 1,
    ("api/routes/auth.py", "google_callback", "_answer_google_start"): 1,
    ("api/routes/auth.py", "_answer_google_start", "issue_start_ticket"): 1,
    ("api/routes/auth.py", "google_callback", "_terms_refusal"): 1,
    ("api/routes/auth.py", "google_callback", "ensure_user"): 1,
    ("api/routes/auth.py", "google_callback", "delete_user_sessions"): 2,
    ("api/routes/auth.py", "google_callback", "_offer_link_confirmation"): 1,
    ("api/routes/auth.py", "google_callback", "_prepare_profile_workspace"): 1,
    # Every answer of the Google callback stays on the origin of the profile.
    ("api/routes/auth.py", "google_callback", "_safe_redirect_url"): 2,
    ("api/routes/auth.py", "google_callback", "_oauth_error_redirect"): 13,
    ("api/routes/auth.py", "google_callback", "_oauth_cancel_redirect"): 1,
    ("api/routes/auth.py", "google_callback", "_other_browser_refusal"): 3,
    ("api/routes/auth.py", "google_callback", "_email_in_use_redirect"): 1,
    ("api/routes/auth.py", "_answer_google_start", "_safe_redirect_url"): 1,
    ("api/routes/auth.py", "_other_browser_refusal", "_oauth_error_redirect"): 1,
    ("api/routes/auth.py", "_offer_link_confirmation", "_email_in_use_redirect"): 1,
    ("api/routes/auth.py", "_email_in_use_redirect", "_safe_redirect_url"): 1,
    ("api/routes/auth.py", "_terms_refusal", "_terms_required_redirect"): 1,
    ("api/routes/auth.py", "_terms_required_redirect", "_safe_redirect_url"): 1,
    ("api/routes/auth.py", "github_callback", "flow_profile_matches"): 1,
    ("api/routes/auth.py", "github_callback", "_take_accepted_terms"): 1,
    ("api/routes/auth.py", "github_callback", "require_profile_access"): 1,
    ("api/routes/auth.py", "github_callback", "_terms_refusal"): 1,
    ("api/routes/auth.py", "github_callback", "ensure_user"): 1,
    ("api/routes/auth.py", "github_callback", "delete_user_sessions"): 2,
    ("api/routes/auth.py", "github_callback", "_offer_link_confirmation"): 1,
    ("api/routes/auth.py", "_offer_link_confirmation", "profile_access"): 1,
    ("api/routes/auth.py", "_offer_link_confirmation", "spawn_link_offer"): 1,
    ("auth/roles.py", "RoleManager.ensure_user", "_ensure_user_postgres"): 1,
    ("auth/roles.py", "RoleManager._ensure_user_postgres", "_link_or_refuse_address_holder"): 1,
    ("auth/roles.py", "RoleManager._ensure_user_postgres", "stage_initial_acceptance"): 1,
    ("auth/roles.py", "RoleManager._link_or_refuse_address_holder", "require_profile_access"): 1,
    # Asked again for a new account, in the transaction that creates it.
    ("auth/roles.py", "RoleManager._ensure_user_postgres", "require_profile_access"): 1,
    # #3402: the identity route asks about the terms document of the profile.
    ("api/routes/auth.py", "get_current_user_info", "acceptance_required"): 1,
    # #3402: the readers about another account of the session ask for it.
    ("api/routes/auth.py", "_maybe_link_redirect", "profile_access"): 1,
    ("api/routes/me_account.py", "link_identity", "profile_access"): 1,
    ("api/routes/me_account.py", "list_identity_links", "profile_access"): 1,
    # #3401: the start path issues its ticket for the request's profile.
    ("api/routes/auth.py", "_answer_profile_start", "issue_start_ticket"): 1,
    # The ticket keeps a target the profile accepts.
    ("api/routes/auth.py", "_answer_profile_start", "_safe_redirect_url"): 1,
}

PROFILE_COMPARISONS: dict[tuple[str, str, str], int] = {
    ("api/routes/auth.py", "_take_add_account_intent", "get_session"): 1,
    ("api/routes/auth.py", "google_callback", "add_account"): 1,
    ("api/routes/auth.py", "github_callback", "add_account"): 1,
    ("api/routes/auth.py", "switch_active_account", "switch_account"): 1,
    # #3402: sign-out ends only a session of the request's profile.
    ("api/routes/auth.py", "logout", "get_session"): 2,
    ("api/routes/auth.py", "logout", "delete_session"): 1,
}

ACCESS_WRITES: dict[tuple[str, str], int] = {
    # #3389: an account created by a provider sign-in on an additional profile.
    ("auth/roles.py", "RoleManager._ensure_user_postgres"): 1,
}

# (file, function, reader) -> how the reader is treated for host profile access.
ACCESS_TREATMENT: dict[tuple[str, str, str], str] = {
    # The completion of a sign-in reads the session that sign-in just wrote.
    ("api/routes/auth.py", "_complete_password_sign_in", "session_holds_user"): SIGN_IN_PATH,
    # The link round trip: started by a session-only route for the account
    # that request was admitted as; the callback, a public path, asks the
    # decision for that account again, under the lock on its row (#3402).
    ("api/routes/auth.py", "_maybe_link_redirect", "session_holds_user"): DECIDES_NAMED,
    ("api/routes/auth.py", "_maybe_link_redirect", "account_identity"): DECIDES_NAMED,
    # Inside a callback: the account that is added is decided like any sign-in.
    ("api/routes/auth.py", "_take_add_account_intent", "get_session"): SIGN_IN_PATH,
    # The account list and the switch work on the container; the switch
    # decides for the account it activates.
    ("api/routes/auth.py", "list_signed_in_accounts", "list_accounts"): EXEMPT_CONTAINER,
    ("api/routes/auth.py", "switch_active_account", "switch_account"): EXEMPT_CONTAINER,
    ("api/routes/auth.py", "switch_active_account", "account_identity"): EXEMPT_CONTAINER,
    # Ends the session or removes its active account; no account's authority.
    ("api/routes/auth.py", "logout", "get_session"): EXEMPT_CONTAINER,
    ("api/routes/auth.py", "logout", "remove_account"): EXEMPT_CONTAINER,
    # Linking two accounts of the session: the request was admitted for the
    # active one; the route asks the decision for each other account it
    # names or lists (#3402).
    ("api/routes/me_account.py", "link_identity", "session_holds_user"): DECIDES_NAMED,
    ("api/routes/me_account.py", "link_identity", "proven_within"): DECIDES_NAMED,
    ("api/routes/me_account.py", "link_identity", "account_identity"): DECIDES_NAMED,
    ("api/routes/me_account.py", "list_identity_links", "list_accounts"): DECIDES_NAMED,
    ("api/routes/me_account.py", "list_identity_links", "proven_within"): DECIDES_NAMED,
    ("api/routes/me_account.py", "list_identity_links", "account_identity"): DECIDES_NAMED,
    # Session-only routes: the request was admitted before the handler runs.
    ("api/routes/passkeys.py", "register_verify", "mark_second_factor"): BEHIND_REQUEST_DECISION,
    ("api/routes/passkeys.py", "_prove", "proven_within"): BEHIND_REQUEST_DECISION,
}
