"""Reset password and/or MFA for a local admin user.

Issue #51: Password + MFA login for initial admin.

Usage:
    cd backend && python -m src.cli.reset_password

A password reset is the account's compromise-recovery path, so resetting the
password here (choices 1 and 3) does what the emailed-link reset does
(``PasswordAccountService.complete_reset``), in one transaction (#1866):

- the owner's ``users`` row is locked and every OAuth2 / MCP token, pending
  authorization code and device code of the account is revoked with the
  shared statements of ``services/oauth_grant_revocation.py``, in their lock
  order ``users -> oauth_authorization_codes -> oauth_device_codes ->
  oauth_tokens``;
- emailed reset / set-up links are invalidated (#1678) and the known devices
  are forgotten (#1769), so the next sign-in from each browser is reported;
- every passkey of the account is deleted (#2660): one registered from a
  stolen session must not outlive the reset;
- every linked Google / GitHub identity is disconnected (#2676), so after the
  reset only the new password (and MFA) signs in; the owner connects the
  providers again from Profile;
- every browser session of the account is deleted from the session store
  (Redis, ``REDIS_URL``) with ``strict=True`` before the commit.

The session store must be reachable. It is probed before the password prompt
and the reset is refused when it cannot be reached; a delete that fails
later rolls the transaction back. Either way the password, MFA and grants
are left as they were and the CLI exits non-zero: a reset that reported
success while the old sessions survived would not contain the incident. If
the commit itself fails after the sessions were deleted, the CLI rolls back
and says so: the password is unchanged, the sessions are already signed out
and the reset has to be run again. Messages name only the store's host and
port and an exception's type, never the URL's credentials or a statement's
parameters. There is no "continue anyway" prompt — while the
session store is down nobody can sign in either, so the operator loses
nothing by bringing it back first. Run the CLI where ``REDIS_URL`` points at
the Redis the API uses (the default ``redis://localhost:6379`` is the port
Docker Compose publishes on the host).

API keys and OAuth client secrets are not revoked; the CLI says so. No audit
row and no notification email are written (operator CLI actions run outside
the API).

With password sign-in switched off (``PASSWORD_LOGIN_ENABLED=false``, #3162)
the CLI still writes the password, but says first that it cannot sign in
until the switch is on again and the API restarted, with the break-glass
order. Choices 1 and 3 then ask before they remove the passkeys and the
Google / GitHub sign-ins, which are the only ways in while the switch is off.

Decision — "Disable MFA only" (choice 2) revokes nothing. It is the recovery
for a lost authenticator, not for a leaked credential: the password, and
with it everything a session or grant was obtained with, stays the same, so
ending the sessions would contain nothing and would only sign the owner out
of every browser and MCP client. It also keeps the lost-authenticator
recovery usable while the session store is down. After a suspected
compromise the operator resets the password (choice 1 or 3), and the CLI
prints that hint.
"""

import getpass
import sys
from pathlib import Path
from typing import Any, cast
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import create_engine, delete, func, select  # noqa: E402
from sqlalchemy.engine import CursorResult  # noqa: E402
from sqlalchemy.orm import Session  # noqa: E402

from auth.password import hash_password  # noqa: E402
from auth.password_policy import (  # noqa: E402
    PASSWORD_REQUIREMENT_LINES,
    PasswordPolicyError,
    validate_password_policy,
)
from auth.recovery_codes import issue_codes  # noqa: E402
from auth.session import SessionManager  # noqa: E402
from cli._env_guard import require_settings, resolve_api_key_secret  # noqa: E402
from cli.db import get_sync_database_url  # noqa: E402
from config.database import get_redis_url  # noqa: E402
from models.auth import User, UserOAuthProvider, WebAuthnCredential  # noqa: E402
from services.email_action_token_service import (  # noqa: E402
    PASSWORD_LINK_PURPOSES,
    invalidation_statement,
)
from services.known_device_service import known_devices_delete  # noqa: E402
from services.oauth_grant_revocation import (  # noqa: E402
    RevokedGrants,
    revoke_oauth_grants_sync,
)
from utils.url_redact import redis_location  # noqa: E402


def _refusal(*lines: str) -> SystemExit:
    """Print why the reset cannot start; return the exit for the caller to raise.

    Returned, not raised here, so each caller's ``raise`` shows on its own
    line that the path ends (nothing was written at that point).
    """
    print(f"\n✗ {lines[0]}")
    for line in lines[1:]:
        print(f"  {line}")
    print("  A password reset must sign out every browser session of the account.")
    print("  Nothing was changed.")
    return SystemExit(1)


def _session_store_or_exit() -> SessionManager:
    """Connect to the browser-session store, or refuse the reset (#1866).

    A password reset that cannot sign the old sessions out must not happen:
    exit before anything is prompted for or written. Fail closed — every
    failure to get a working store ends here, each with its own message, and
    only the exception's type is printed (its text may quote the URL).
    """
    redis_url = get_redis_url()
    try:
        return SessionManager(redis_url=redis_url)
    except ImportError as exc:
        raise _refusal(
            "The 'redis' package is not installed in this Python environment.",
            "Run this command from the backend environment (or the API container).",
        ) from exc
    except OSError as exc:
        # ``SessionManager`` reports a refused, timed-out or unresolvable
        # store — whatever the redis client raised — as the builtin
        # ``ConnectionError`` (an ``OSError``).
        raise _refusal(
            f"Cannot reach the session store at {redis_location(redis_url)}"
            f" ({type(exc).__name__}).",
            "Start Redis, or set REDIS_URL to the Redis the API runs on, and run",
            "this command again.",
        ) from exc
    except Exception as exc:
        raise _refusal(f"Could not open the session store ({type(exc).__name__}).") from exc


def _print_password_login_off() -> None:
    """Say what a reset means while password sign-in is switched off (#3162)."""
    print("\n  ⚠ Password sign-in is turned off on this deployment (PASSWORD_LOGIN_ENABLED=false).")
    print("    A password set here cannot sign in until PASSWORD_LOGIN_ENABLED=true and")
    print("    the API is restarted. Break-glass order: set PASSWORD_LOGIN_ENABLED=true,")
    print("    restart the API, run this command, sign in, add a passkey or connect")
    print("    Google / GitHub, then set it back to false and restart again.")


def _confirm_removal(db: Session, user_id: str) -> bool:
    """Ask before choices 1 and 3 remove the ways in left with password sign-in off."""
    passkeys = int(
        db.scalar(
            select(func.count())
            .select_from(WebAuthnCredential)
            .where(WebAuthnCredential.user_id == user_id)
        )
        or 0
    )
    providers = int(
        db.scalar(
            select(func.count())
            .select_from(UserOAuthProvider)
            .where(UserOAuthProvider.user_id == user_id)
        )
        or 0
    )
    print(
        f"\n  ⚠ This removes {passkeys} passkey(s) and disconnects {providers}"
        " Google / GitHub sign-in(s)."
    )
    print("    With password sign-in off, the account is left with NO usable sign-in")
    print("    method until PASSWORD_LOGIN_ENABLED=true and the API is restarted.")
    answer = input("  Remove them and continue? [y/N]: ").strip().lower()
    return answer in ("y", "yes")


def reset_password():
    print("=" * 50)
    print("Kagura Memory Cloud - Reset Password / MFA")
    print("=" * 50)

    # API_KEY_SECRET (environment, then the API container) before the
    # settings: they are cached for the process and the encryptor reads the
    # key from them, so a TOTP secret re-enabled below is encrypted with the
    # API's key, not this host's default (#2239). Not fatal here — only the
    # optional MFA re-enable needs it, and it checks the key below. The
    # settings also run the production secret guard before any DB work.
    api_key_secret = resolve_api_key_secret()
    settings = require_settings()

    engine = create_engine(get_sync_database_url())

    with Session(engine) as db:
        login_id = input("\n  Login ID or user ID: ").strip()
        if not login_id:
            print("✗ Login ID cannot be empty.")
            sys.exit(1)

        user = db.execute(
            select(User).where(User.login_id == login_id, User.auth_method == "password")
        ).scalar_one_or_none()

        if not user:
            user = db.execute(
                select(User).where(User.user_id == login_id, User.password_hash.is_not(None))
            ).scalar_one_or_none()
        if not user:
            print(f"✗ No password user found for '{login_id}'.")
            sys.exit(1)

        print(f"\n  Current MFA: {'enabled' if user.totp_enabled else 'disabled'}")
        password_login = bool(getattr(settings, "password_login_enabled", True))
        if not password_login:
            _print_password_login_off()
        print("\n  What do you want to reset?")
        print("  1) Password only")
        print("  2) Disable MFA only")
        print("  3) Both (password + disable MFA)")
        choice = input("  Choice [1/2/3]: ").strip()

        if choice not in ("1", "2", "3"):
            print("✗ Invalid choice.")
            sys.exit(1)

        # #3162: with password sign-in off, the passkeys and the provider
        # sign-ins choices 1 and 3 remove are the account's only ways in.
        if choice in ("1", "3") and not password_login and not _confirm_removal(db, user.user_id):
            print("  Cancelled. Nothing was changed.")
            sys.exit(1)

        # Reset password. The session store is probed before the prompt: without it there is
        # no password reset (#1866). Choice 2 does not need it.
        session_store = _session_store_or_exit() if choice in ("1", "3") else None
        grants: RevokedGrants | None = None
        sessions_deleted = 0
        passkeys_removed = 0
        providers_unlinked = 0
        if session_store is not None:
            while True:
                print("\nPassword requirements:")
                for line in PASSWORD_REQUIREMENT_LINES:
                    print(f"  - {line}")
                password = getpass.getpass("\n  New Password: ")

                # The shared policy: composition, UTF-8 (#1718), bcrypt's 72 bytes
                # (#1707) — refused before the confirmation prompt.
                try:
                    validate_password_policy(password)
                except PasswordPolicyError as exc:
                    print(f"  ✗ {exc} Try again.")
                    continue

                password_confirm = getpass.getpass("  Confirm:      ")
                if password != password_confirm:
                    print("  ✗ Passwords do not match. Try again.")
                    continue

                break

            password_hash = hash_password(password)
            # First the owner lock and the OAuth2 / MCP grants, in the shared
            # lock order (#1738, #1770): every grant writer waits on the user
            # row from here until the commit.
            grants = revoke_oauth_grants_sync(db, user.user_id)
            user.password_hash = password_hash
            # Kill emailed reset / set-up links in the same commit (#1678): one
            # issued before this reset must not overwrite the new password.
            db.execute(
                invalidation_statement(user_id=user.user_id, purposes=PASSWORD_LINK_PURPOSES)
            )
            # #1769: forget every known browser, so the next sign-in from each
            # is a new device.
            db.execute(known_devices_delete(user.user_id))
            # #2660: and every passkey, as the emailed-link reset does.
            passkeys_removed = int(
                cast(
                    CursorResult[Any],
                    db.execute(
                        delete(WebAuthnCredential).where(WebAuthnCredential.user_id == user.user_id)
                    ),
                ).rowcount
                or 0
            )
            # #2676: and every linked Google / GitHub identity, as the
            # emailed-link reset does. No provider row remains, so the primary
            # pointer has nothing to point at.
            providers_unlinked = int(
                cast(
                    CursorResult[Any],
                    db.execute(
                        delete(UserOAuthProvider).where(UserOAuthProvider.user_id == user.user_id)
                    ),
                ).rowcount
                or 0
            )
            if providers_unlinked:
                user.auth_provider = None

        # Disable MFA
        if choice in ("2", "3"):
            user.totp_recovery_hashes = None
            user.mfa_generation = uuid4().hex
            user.totp_enabled = False
            user.totp_secret = None

        if session_store is not None:
            # Send every write before the sessions go, so a database error
            # surfaces while nothing has been signed out yet.
            db.flush()
            try:
                sessions_deleted = session_store.delete_user_sessions(user.user_id, strict=True)
            except Exception as exc:
                # The old sessions may have survived: the new password and the
                # revocations must not be committed without them (#1866).
                db.rollback()
                print(f"\n✗ Could not delete the browser sessions ({type(exc).__name__}).")
                print("  The reset was rolled back: the password, MFA, OAuth grants, passkeys")
                print("  and sign-in providers are as before. Sessions the store already dropped")
                print("  stay signed out.")
                print("  Check the session store (REDIS_URL) and run this command again.")
                sys.exit(1)

        try:
            db.commit()
        except Exception as exc:
            # Never the exception text: a driver error quotes the statement
            # and its parameters, the new password hash among them.
            db.rollback()
            print(f"\n✗ The database commit failed ({type(exc).__name__}).")
            if session_store is not None:
                print("  The password was NOT changed; MFA, the OAuth grants, the passkeys and")
                print("  the sign-in providers are as before.")
                print("  The browser sessions of the account were already signed out.")
                print("  Run this command again to complete the reset.")
            else:
                print("  Nothing was changed. Run this command again.")
            sys.exit(1)

        if grants is not None:
            pending_codes = grants.authorization_codes + grants.device_codes
            print("  ✓ Password updated.")
            print(
                f"  ✓ Revoked: {sessions_deleted} browser session(s),"
                f" {grants.tokens} OAuth / MCP token(s),"
                f" {pending_codes} pending authorization / device code(s)."
            )
            print("  ✓ Known devices forgotten.")
            print(f"  ✓ Removed {passkeys_removed} passkey(s); the owner registers them again.")
            print(
                f"  ✓ Disconnected {providers_unlinked} Google / GitHub sign-in(s);"
                " the owner connects them again from Profile."
            )
            print("  ⚠ API keys and OAuth client secrets are NOT revoked. After a suspected")
            print("    compromise, review them in Settings.")
        if choice in ("2", "3"):
            print("  ✓ MFA disabled.")
        if choice == "2":
            print("  ⚠ Browser sessions and OAuth / MCP grants were NOT revoked. After a")
            print("    suspected compromise, reset the password (choice 1 or 3).")

        # Offer to re-enable MFA
        if choice in ("2", "3"):
            re_enable = input("\n  Re-enable MFA now? [y/N]: ").strip().lower()
            if re_enable == "y":
                from auth.totp import (  # noqa: E402
                    generate_totp_secret,
                    get_provisioning_uri,
                    verify_totp,
                )

                if not api_key_secret:
                    print("  ⚠ API_KEY_SECRET not available. Ensure Docker is running.")
                elif settings.api_key_secret != api_key_secret:
                    # Encrypting now would use a key the API does not have.
                    print("  ⚠ API_KEY_SECRET changed after the settings were loaded.")
                    print("    MFA remains disabled; run this command again to re-enable it.")
                else:
                    totp_secret = generate_totp_secret()
                    uri = get_provisioning_uri(totp_secret, login_id)
                    print(f"\n  Scan this URI:\n  {uri}")

                    try:
                        import qrcode
                        import qrcode.constants

                        qr = qrcode.QRCode(error_correction=qrcode.constants.ERROR_CORRECT_L)
                        qr.add_data(uri)
                        qr.make(fit=True)
                        qr.print_ascii(invert=True)
                    except ImportError:
                        print("  (Install 'qrcode' package to display QR code in terminal)")

                    verify_code = input("\n  Enter 6-digit code: ").strip()

                    if verify_totp(totp_secret, verify_code):
                        from utils.encryption import get_encryptor  # noqa: E402

                        recovery_codes, user.totp_recovery_hashes = issue_codes()
                        user.mfa_generation = uuid4().hex
                        user.totp_secret = get_encryptor().encrypt(totp_secret)
                        user.totp_enabled = True
                        db.commit()
                        print("  ✓ MFA re-enabled! Save these single-use recovery codes now:")
                        print("\n".join(recovery_codes))
                    else:
                        print("  ✗ Invalid code. MFA remains disabled.")

        print("\n" + "=" * 50)
        print(f"✓ Done for '{login_id}'.")
        print("=" * 50)

    engine.dispose()


if __name__ == "__main__":
    reset_password()
