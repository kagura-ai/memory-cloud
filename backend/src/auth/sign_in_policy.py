"""What a password sign-in must still prove, and what a session may do (#3162).

The password step of ``POST /auth/login`` asks this module which second
factors the account can finish with. An account with TOTP switched on stops
at a pending second step, as it always has; with a passkey too, that step
also accepts the passkey (``POST /auth/passkeys/mfa/verify``).

``REQUIRE_MFA_FOR_PASSWORD`` (``off``, ``admins``, ``all``) adds the
enforcement:

- **Scope** (``applies``): ``all`` covers every account with a password;
  ``admins`` covers an account with a password that is a system admin (by
  ``users.role`` or by the role its session carries, the value the admin
  surface reads), or an owner or admin of a live workspace, or the
  ``owner_user_id`` holder of a live workspace.
- **Verdict** (``session_verdict``): what one identity of a browser session
  may do on one request: ``full``; ``enrol`` (an account in scope with no
  second step, whatever way it signed in: the set-up routes of
  ``ENROLMENT_ROUTES`` only); ``reauth`` (an account in scope with a second
  step, and a session opened with the password alone: sign in again); or
  ``unavailable`` (the read failed). A session written before the sign-in
  method was recorded reads as ``pwd`` in every rule.
- **Sign-in plan** (``sign_in_plan``): the pending second step of a password
  sign-in, which with the mode on also stops an account in scope whose only
  factor is a passkey, and marks the sign-in of an account in scope without a
  factor.

``PASSWORD_LOGIN_ENABLED=false`` switches password sign-in off: the password
paths refuse with 403 ``AUTH-312`` (``require_password_login``), a session
opened with a password must sign in again (verdict rows 0a to 0c), email
sign-up is off with it (``email_signup_enabled``) and the mode reads as
``off`` (nobody signs in with a password, so there is nothing to require).

Everything here reads settings and the account's rows at call time and keeps
nothing. With the mode ``off`` and password sign-in on, nothing here opens a
database session.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import config.settings as _config_settings
from auth.session import SessionAmr, amr_recorded, session_amr
from auth.system_admin_mode import role_grants_system_admin
from auth.workspace_roles import WorkspaceRole
from db.base import get_db
from models.auth import User, UserOAuthProvider, WebAuthnCredential, Workspace, WorkspaceMember
from utils.exceptions import (
    HostProfileAccessUnavailableError,
    MemoryCloudException,
    MfaEnrolmentRequiredError,
    PasswordLoginDisabledError,
    SignInAgainRequiredError,
)
from utils.logger import get_logger

if TYPE_CHECKING:
    from fastapi import Request

logger = get_logger(__name__)

SecondStepMethod = Literal["totp", "passkey"]
EnforcementMode = Literal["off", "admins", "all"]
Verdict = Literal["full", "enrol", "reauth", "unavailable"]
GateState = Literal["enrol", "reauth", "unavailable"]

# Sign-in methods that passed a second step, or never had a password step.
_FULL_AMR: Final[frozenset[str]] = frozenset({"pwd+mfa", "passkey", "oauth"})


@dataclass(frozen=True)
class AccountState:
    """The sign-in methods of one account, read in one statement."""

    has_password: bool
    # ``totp_enabled and totp_secret``, the condition the password step uses.
    has_totp: bool
    role: str
    has_passkey: bool
    # Read for the ``admins`` mode only; False otherwise.
    # An owner or admin member row on a live workspace.
    manages_workspace: bool = False
    # The ``owner_user_id`` of a live workspace (the source of truth for
    # ownership, honoured even without an owner member row).
    owns_workspace: bool = False

    @property
    def has_factor(self) -> bool:
        """TOTP switched on, or at least one passkey."""
        return self.has_totp or self.has_passkey


def _settings() -> _config_settings.Settings:
    # Looked up at call time, as ``system_admin_mode._settings`` does, so a
    # test that swaps ``config.settings.get_settings`` is seen here too.
    return _config_settings.get_settings()


def password_login_enabled() -> bool:
    """``PASSWORD_LOGIN_ENABLED`` of this process (settings only, no I/O)."""
    return bool(_settings().password_login_enabled)


def email_signup_enabled() -> bool:
    """Whether email sign-up is on: ``ENABLE_EMAIL_SIGNUP`` and password sign-in.

    The one reader of the sign-up switch: the sign-up routes, the system-info
    feature and the invitation preview all ask here, so none of them offers
    a form that creates a password account nobody could sign in with.
    """
    settings = _settings()
    return bool(settings.enable_email_signup and settings.password_login_enabled)


def require_password_login() -> None:
    """Refuse a password path while password sign-in is off (403 ``AUTH-312``).

    Settings only, so it runs before any lookup, password check or attempt
    budget. Usable as a FastAPI dependency (it takes no parameter).
    """
    if not password_login_enabled():
        logger.info("password_login_disabled_refused")
        error = PasswordLoginDisabledError()
        # The line above is the request's one line.
        error.logged = True
        raise error


def enforcement_mode() -> EnforcementMode:
    """``REQUIRE_MFA_FOR_PASSWORD`` of this process (settings only, no I/O).

    ``off`` while password sign-in is switched off: nobody signs in with a
    password, and the sessions opened with one end (``session_verdict``).
    """
    settings = _settings()
    if not settings.password_login_enabled:
        return "off"
    return settings.require_mfa_for_password


def verdict_needed() -> bool:
    """Whether a session can be anything but full on this process (no I/O).

    False while the mode is ``off`` and password sign-in is on: every session
    is full, and the readers skip the verdict. Keyed on both switches, not on
    the mode alone: with password sign-in off the mode reads ``off`` and the
    password sessions still end (verdict rows 0a to 0c).
    """
    return enforcement_mode() != "off" or not password_login_enabled()


async def load_account_state(
    db: AsyncSession, user_id: str, mode: EnforcementMode
) -> AccountState | None:
    """Read the account's sign-in methods in one statement.

    For ``admins`` the statement also asks whether the account owns or
    administers a live workspace; for the other modes those fields are False
    and nothing more is asked.

    Args:
        db: The async session.
        user_id: The account.
        mode: The enforcement mode the state is read for.

    Returns:
        The state, or None when the account row is gone.
    """
    has_passkey = exists().where(WebAuthnCredential.user_id == User.user_id)
    columns: list[Any] = [
        User.password_hash.is_not(None),
        and_(User.totp_enabled.is_(True), User.totp_secret.is_not(None)),
        User.role,
        has_passkey,
    ]
    if mode == "admins":
        columns.append(
            exists().where(
                WorkspaceMember.user_id == User.user_id,
                WorkspaceMember.role.in_((WorkspaceRole.OWNER, WorkspaceRole.ADMIN)),
                WorkspaceMember.workspace_id == Workspace.id,
                Workspace.deleted_at.is_(None),
            )
        )
        columns.append(
            exists().where(Workspace.owner_user_id == User.user_id, Workspace.deleted_at.is_(None))
        )
    row = (await db.execute(select(*columns).where(User.user_id == user_id))).one_or_none()
    if row is None:
        return None
    return AccountState(
        has_password=bool(row[0]),
        has_totp=bool(row[1]),
        role=row[2],
        has_passkey=bool(row[3]),
        manages_workspace=bool(row[4]) if mode == "admins" else False,
        owns_workspace=bool(row[5]) if mode == "admins" else False,
    )


def second_step_methods(state: AccountState) -> list[SecondStepMethod]:
    """The factors the account can finish a password sign-in with, TOTP first."""
    methods: list[SecondStepMethod] = []
    if state.has_totp:
        methods.append("totp")
    if state.has_passkey:
        methods.append("passkey")
    return methods


def applies(mode: str, state: AccountState, session_role: object = None) -> bool:
    """Whether ``mode`` covers the account (it is "in scope").

    ``session_role`` is the ``role`` of the session identity being judged:
    under ``admins`` the scope follows the role the admin surface reads as
    well as ``users.role``. A value that is not a string counts as no role.
    Callers without a session pass nothing.
    """
    if not state.has_password:
        return False
    if mode == "all":
        return True
    if mode != "admins":
        return False
    role = session_role if isinstance(session_role, str) else None
    return (
        role_grants_system_admin(state.role)
        or role_grants_system_admin(role)
        or state.manages_workspace
        or state.owns_workspace
    )


# --- the verdict on a session identity ---------------------------------------


@dataclass(frozen=True)
class SessionVerdict:
    """What one identity of a browser session may do on this request."""

    verdict: Verdict
    # The state that was read, or None (mode ``off``, row gone, failed read).
    state: AccountState | None = None
    in_scope: bool = False

    @property
    def full(self) -> bool:
        return self.verdict == "full"


_FULL: Final = SessionVerdict("full")


def _policy_db() -> Any:
    """A short database session of its own for the verdict read.

    The one place this module opens a session. It does not go through
    ``app.dependency_overrides[get_db]``: tests with the mode on patch this
    function or pass ``db``.
    """
    return asynccontextmanager(get_db)()


async def _read_account_state(
    db: AsyncSession | None, user_id: str, mode: EnforcementMode
) -> AccountState | None:
    if db is None:
        async with _policy_db() as own:
            return await load_account_state(own, user_id, mode)
    # On the caller's session, inside a SAVEPOINT: a statement that fails
    # rolls back to it, so the caller's transaction (and its row lock) stays
    # usable. A plain SELECT, no lock: it does not wait on the enrolment
    # handlers' FOR UPDATE.
    async with db.begin_nested():
        return await load_account_state(db, user_id, mode)


async def session_verdict(
    identity: Mapping[str, Any] | None, db: AsyncSession | None = None
) -> SessionVerdict:
    """The verdict on ``identity`` (a stored identity or a projected session).

    Rows, top to bottom:

    0. password sign-in is off (``PASSWORD_LOGIN_ENABLED=false``):
       a. ``amr`` ``pwd`` or ``pwd+mfa``: reauth, no statement;
       b. ``amr`` ``passkey`` or ``oauth``: full, no statement;
       c. no ``amr`` recorded (a session written before the method was
          recorded): reauth when the account has a password, else full (one
          statement; a gone row is reauth, a failed read unavailable);
    1. mode ``off``: full, with no session opened and no statement;
    2. the identity has no account id, or its account row is gone: reauth;
    3. not in scope: full;
    4. in scope, no second step: enrol, whatever the ``amr``;
    5. in scope, a second step, ``amr`` ``pwd+mfa``, ``passkey`` or ``oauth``: full;
    6. in scope, a second step, ``amr`` ``pwd`` (or none recorded): reauth;
    7. the read raised: unavailable.

    Without ``db`` the read takes a short database session of its own, closed
    before this returns. With ``db`` it runs in a SAVEPOINT on it.
    """
    password_on = password_login_enabled()
    mode = enforcement_mode()
    if mode == "off" and password_on:
        return _FULL
    account_id = (identity.get("user_id") or identity.get("sub")) if identity is not None else None
    if identity is None or not isinstance(account_id, str) or not account_id:
        return SessionVerdict("reauth")
    if not password_on:
        # Rows 0a to 0c, before the mode on purpose: the mode reads ``off``
        # while password sign-in is off.
        return await _password_off_verdict(identity, db, account_id)
    try:
        state = await _read_account_state(db, account_id, mode)
    except Exception as exc:
        # A pool timeout is ``sqlalchemy.exc.TimeoutError``, not a driver error.
        logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
        return SessionVerdict("unavailable")
    if state is None:
        return SessionVerdict("reauth")
    if not applies(mode, state, identity.get("role")):
        return SessionVerdict("full", state, False)
    if not state.has_factor:
        return SessionVerdict("enrol", state, True)
    if session_amr(dict(identity)) in _FULL_AMR:
        return SessionVerdict("full", state, True)
    return SessionVerdict("reauth", state, True)


async def _password_off_verdict(
    identity: Mapping[str, Any], db: AsyncSession | None, account_id: str
) -> SessionVerdict:
    """Rows 0a to 0c of ``session_verdict``: password sign-in is off."""
    stored = dict(identity)
    if amr_recorded(stored):
        return _FULL if session_amr(stored) in ("passkey", "oauth") else SessionVerdict("reauth")
    try:
        # Read as for mode ``off``: no workspace probes.
        state = await _read_account_state(db, account_id, "off")
    except Exception as exc:
        logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
        return SessionVerdict("unavailable")
    if state is None or state.has_password:
        return SessionVerdict("reauth", state)
    return SessionVerdict("full", state)


async def locked_account_state(
    db: AsyncSession, user_id: str, mode: EnforcementMode
) -> AccountState:
    """The state of an account whose ``users`` row the caller has locked.

    For the enrolment handlers, under their row lock: one statement, in a
    SAVEPOINT on the caller's session so a failure leaves the caller's
    transaction (and its lock) usable. A failed read raises 503
    ``AUTH-304`` before the caller counts an attempt or writes anything.
    """
    try:
        async with db.begin_nested():
            state = await load_account_state(db, user_id, mode)
    except Exception as exc:
        logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
        raise policy_unavailable_error() from exc
    if state is None:
        # The caller holds the row's lock, so this does not happen; fail closed.
        raise policy_unavailable_error()
    return state


def refuses_enrolment(
    mode: str, state: AccountState, session: Mapping[str, Any], *, first_factor: bool
) -> bool:
    """Whether a session may not add a factor here (#3162).

    Under the enrolment handler's row lock: a session opened with the password
    alone may add only the account's first factor while the mode covers the
    account. Someone else gave the account a factor since the middleware's
    read (a passkey added does not rotate anything the TOTP set-up checks),
    so this session must sign in again with it instead.
    """
    if mode == "off" or first_factor or session_amr(dict(session)) != "pwd":
        return False
    return applies(mode, state, session.get("role"))


# --- what a held session may still reach --------------------------------------

# The set-up routes a session at the gate (verdict ``enrol``) may reach,
# matched on ``(request.method, request.url.path)`` exactly, as ``PUBLIC_PATHS``
# is. The value names the sign-in methods allowed, or None for any. Nothing
# else: not the provider list, the erasure routes, terms acceptance, or the
# routes that turn a factor off. Logout needs no entry (no auth dependency).
_ALL_BUT_PASSWORD_ALONE: Final[frozenset[SessionAmr]] = frozenset({"oauth", "passkey", "pwd+mfa"})
ENROLMENT_ROUTES: Final[Mapping[tuple[str, str], frozenset[SessionAmr] | None]] = MappingProxyType(
    {
        ("GET", "/api/v1/auth/me"): None,
        ("GET", "/api/v1/auth/accounts"): None,
        ("POST", "/api/v1/auth/accounts/switch"): None,
        ("POST", "/api/v1/auth/mfa/setup"): None,
        ("POST", "/api/v1/auth/mfa/enable"): None,
        ("GET", "/api/v1/auth/passkeys"): None,
        ("POST", "/api/v1/auth/passkeys/register/options"): None,
        ("POST", "/api/v1/auth/passkeys/register/verify"): None,
        # Removing the password takes the account out of scope, so a session
        # opened with the password alone cannot do it here.
        ("DELETE", "/api/v1/me/password"): _ALL_BUT_PASSWORD_ALONE,
    }
)


def enrolment_route_allows(method: str, path: str, identity: Mapping[str, Any]) -> bool:
    """Whether a session at the gate may reach ``method path``."""
    key = (method, path)
    if key not in ENROLMENT_ROUTES:
        return False
    allowed = ENROLMENT_ROUTES[key]
    return allowed is None or session_amr(dict(identity)) in allowed


@dataclass(frozen=True)
class RequestCheck:
    """The verdict the session middleware took for one request."""

    verdict: SessionVerdict
    amr: SessionAmr
    amr_recorded: bool
    # Whether ``request.state.user`` is set.
    admitted: bool

    @property
    def gate(self) -> GateState | None:
        """The value of ``request.state.mfa_gate``, or None for a full session."""
        verdict = self.verdict.verdict
        return None if verdict == "full" else verdict


async def check_request(method: str, path: str, identity: Mapping[str, Any]) -> RequestCheck:
    """The verdict on the active identity of a session, for one request.

    Called by the session middleware only while a verdict is needed
    (``verdict_needed``).
    """
    verdict = await session_verdict(identity)
    admitted = verdict.full or (
        verdict.verdict == "enrol" and enrolment_route_allows(method, path, identity)
    )
    return unavailable_check(identity, verdict=verdict, admitted=admitted)


def unavailable_check(
    identity: Mapping[str, Any],
    *,
    verdict: SessionVerdict | None = None,
    admitted: bool = False,
) -> RequestCheck:
    """A ``RequestCheck`` for ``identity`` (``unavailable`` unless told otherwise)."""
    stored = dict(identity)
    return RequestCheck(
        verdict=verdict or SessionVerdict("unavailable"),
        amr=session_amr(stored),
        amr_recorded=amr_recorded(stored),
        admitted=admitted,
    )


def policy_unavailable_error() -> MemoryCloudException:
    """503 ``AUTH-304``: the sign-in policy could not be read (as a store outage)."""
    return MemoryCloudException(
        "Sign-in check is temporarily unavailable. Please try again.",
        status_code=503,
        error_code="AUTH-304",
    )


def profile_gate_outcome(request: Request) -> str | None:
    """Why the session of the request was held for its host profile (#3390).

    ``refused``, ``unavailable`` (the decision could not be read), or None.
    """
    return getattr(request.state, "profile_gate", None)


def refuse_gated_request(request: Request) -> None:
    """Raise the typed refusal for a request whose session was held, if any.

    Called where a session user is required and none is set. The middleware
    withheld the user for one of two reasons:

    - for the host profile (``request.state.profile_gate``, #3390): a
      decision that could not be read is 503 ``AUTH-304``; a refused session
      is answered as a request without a session, so this returns and the
      caller gives its own answer;
    - by the sign-in policy (``request.state.mfa_gate``): the refusal says
      why (403 ``AUTH-311``, 401 ``AUTH-313`` or 503 ``AUTH-304``).

    Without either this returns and the caller answers as it always has.

    One log line per refusal: ``mfa_gate_refused`` at info for ``AUTH-311``
    and ``AUTH-313`` (the handler skips its own), the exception handler's
    line for ``AUTH-304``.
    """
    # A session held for its host profile (#3390) comes first: the sign-in
    # policy was not asked for it.
    profile_gate = profile_gate_outcome(request)
    if profile_gate == "unavailable":
        # The failed read and the held session were logged where they
        # happened; the exception handler's line is this request's line here.
        raise HostProfileAccessUnavailableError()
    if profile_gate == "refused":
        return
    gate = getattr(request.state, "mfa_gate", None)
    if gate not in ("enrol", "reauth", "unavailable"):
        return
    if gate == "unavailable":
        # The exception handler's line (at error) is the one line: the read
        # failure itself was logged where it happened.
        raise policy_unavailable_error()
    check = getattr(request.state, "mfa_check", None)
    logger.info(
        "mfa_gate_refused",
        path=request.url.path,
        method=request.method,
        verdict=gate,
        amr=check.amr if isinstance(check, RequestCheck) else None,
        amr_recorded=check.amr_recorded if isinstance(check, RequestCheck) else None,
    )
    error: MemoryCloudException
    if gate == "enrol":
        error = MfaEnrolmentRequiredError()
    elif password_login_enabled():
        error = SignInAgainRequiredError()
    else:
        # Rows 0a to 0c: the session was opened with a password.
        error = SignInAgainRequiredError(
            "Password sign-in is turned off on this deployment. Sign in again with a "
            "passkey, Google or GitHub"
        )
    # The line above is the one line: the exception handler adds none.
    error.logged = True
    raise error


# --- the password sign-in ------------------------------------------------------


@dataclass(frozen=True)
class SignInPlan:
    """The second step a verified password sign-in stops at.

    ``methods`` empty means no pending step: the session opens. With
    ``enrolment_required`` that session is held at the gate (the account is
    in scope and has no second step).
    """

    methods: list[SecondStepMethod] = field(default_factory=list)
    enrolment_required: bool = False


def sign_in_plan(mode: str, state: AccountState) -> SignInPlan:
    """The plan for a password sign-in of an account in ``state``.

    | Mode | TOTP | Passkey | In scope | Plan |
    |------|------|---------|----------|------|
    | any  | yes  | no      | any      | ``["totp"]`` |
    | any  | yes  | yes     | any      | ``["totp", "passkey"]`` |
    | on   | no   | yes     | yes      | ``["passkey"]`` |
    | on   | no   | no      | yes      | ``[]``, enrolment required |
    | any other                         || ``[]`` |
    """
    if state.has_totp:
        return SignInPlan(second_step_methods(state))
    if applies(mode, state):
        if state.has_passkey:
            return SignInPlan(["passkey"])
        return SignInPlan([], enrolment_required=True)
    return SignInPlan([])


# --- provider linking by address ------------------------------------------------


async def provider_link_refusal(db: AsyncSession, user: User) -> str | None:
    """Why a provider may not be linked by address to ``user`` under the mode.

    ``second_factor_enrolled`` when the mode is on, the account is in scope
    and it has a passkey: an OAuth sign-in never asks for the passkey, as it
    never asks for TOTP (which ``email_account_link_refusal`` refuses already).
    None otherwise, with no I/O while the mode is ``off``. Reads in the
    caller's database session, inside a SAVEPOINT: a failed read is logged
    and refuses the link (``policy_unavailable``), and the caller's
    transaction (and its row lock) stays usable.
    """
    mode = enforcement_mode()
    if mode == "off":
        return None
    try:
        state = await _read_account_state(db, user.user_id, mode)
    except Exception as exc:
        logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
        return "policy_unavailable"
    if state is not None and state.has_passkey and applies(mode, state):
        return "second_factor_enrolled"
    return None


# --- startup ------------------------------------------------------------------


async def count_in_scope_without_factor(db: AsyncSession, mode: EnforcementMode) -> int:
    """How many accounts ``mode`` covers that have no second step yet.

    Read once at startup. The candidates (a password, no TOTP, no passkey)
    are filtered through ``applies``, so the scope rule has one definition.
    """
    if mode == "off":
        return 0
    no_factor = and_(
        User.password_hash.is_not(None),
        ~and_(User.totp_enabled.is_(True), User.totp_secret.is_not(None)),
        ~exists().where(WebAuthnCredential.user_id == User.user_id),
    )
    if mode == "all":
        return int(await db.scalar(select(func.count()).select_from(User).where(no_factor)) or 0)
    rows = await db.execute(
        select(
            User.role,
            exists().where(
                WorkspaceMember.user_id == User.user_id,
                WorkspaceMember.role.in_((WorkspaceRole.OWNER, WorkspaceRole.ADMIN)),
                WorkspaceMember.workspace_id == Workspace.id,
                Workspace.deleted_at.is_(None),
            ),
            exists().where(Workspace.owner_user_id == User.user_id, Workspace.deleted_at.is_(None)),
        ).where(no_factor)
    )
    return sum(
        1
        for role, manages, owns in rows
        if applies(
            mode,
            AccountState(
                has_password=True,
                has_totp=False,
                role=role,
                has_passkey=False,
                manages_workspace=bool(manages),
                owns_workspace=bool(owns),
            ),
        )
    )


async def log_enforcement_at_startup() -> None:
    """One ``mfa_enforcement_enabled`` line when the mode is on; never raises."""
    mode = enforcement_mode()
    if mode == "off":
        return
    count: int | None = None
    try:
        async with _policy_db() as db:
            count = await count_in_scope_without_factor(db, mode)
    except Exception as exc:
        logger.error("mfa_enforcement_count_failed", error_type=type(exc).__name__)
    logger.info("mfa_enforcement_enabled", mode=mode, in_scope_without_second_step=count)


@dataclass(frozen=True)
class PasswordOffCounts:
    """Who can still sign in while password sign-in is off (read at startup)."""

    # Accounts with a password and neither a passkey nor a linked provider
    # configured here (``configured_sign_in_providers``).
    password_only: int
    # System admins on this process, and those with a passkey or a provider.
    system_admins: int
    system_admins_who_can_sign_in: int


# The client id that puts each provider's button on the login page.
_PROVIDER_CLIENT_ID_ENV: Final[Mapping[str, str]] = MappingProxyType(
    {"google": "GOOGLE_CLIENT_ID", "github": "GITHUB_CLIENT_ID"}
)


def configured_sign_in_providers() -> tuple[str, ...]:
    """The providers a person can sign in with here: those whose client id is set.

    The login page offers Google or GitHub only then (``/auth/config`` reads
    the same variables), so a linked provider whose client id is unset is not
    a way in. The default host only: the Google client of an additional host
    profile (``HOST_PROFILE_GOOGLE_CLIENTS``) does not count.
    """
    return tuple(name for name, env in _PROVIDER_CLIENT_ID_ENV.items() if os.getenv(env))


def usable_without_password() -> Any:
    """SQL: the account has a passkey or a linked provider configured here.

    A passkey row counts as it is: one registered under an earlier RP ID
    cannot be told apart from a working one.
    """
    methods: list[Any] = [exists().where(WebAuthnCredential.user_id == User.user_id)]
    providers = configured_sign_in_providers()
    if providers:
        methods.append(
            exists().where(
                UserOAuthProvider.user_id == User.user_id,
                UserOAuthProvider.provider.in_(providers),
            )
        )
    return or_(*methods)


async def count_password_off(db: AsyncSession) -> PasswordOffCounts:
    """Count the accounts password sign-in off leaves without a way in.

    One grouped statement; the system-admin rule (``role_grants_system_admin``)
    is applied to each role value, so it has one definition.
    """
    usable = usable_without_password()
    rows = await db.execute(
        select(
            User.role,
            func.count(),
            func.count().filter(usable),
            func.count().filter(and_(User.password_hash.is_not(None), ~usable)),
        ).group_by(User.role)
    )
    password_only = admins = admins_usable = 0
    for role, total, with_method, only_password in rows:
        password_only += int(only_password or 0)
        if role_grants_system_admin(role):
            admins += int(total or 0)
            admins_usable += int(with_method or 0)
    return PasswordOffCounts(password_only, admins, admins_usable)


async def log_password_login_at_startup() -> None:
    """One ``password_login_disabled`` line while password sign-in is off.

    With the count of accounts whose only sign-in method is a password; at
    error level when there are system admins and none of them has a passkey
    or a linked provider configured here (nobody could sign in to the admin
    pages). Never raises and never refuses startup: set
    ``PASSWORD_LOGIN_ENABLED=true`` and restart to get back in.
    """
    if password_login_enabled():
        return
    try:
        async with _policy_db() as db:
            counts = await count_password_off(db)
    except Exception as exc:
        logger.error("password_login_disabled_count_failed", error_type=type(exc).__name__)
        logger.warning("password_login_disabled")
        return
    fields = {
        "password_only_accounts": counts.password_only,
        "system_admins": counts.system_admins,
        "system_admins_who_can_sign_in": counts.system_admins_who_can_sign_in,
    }
    if counts.system_admins and not counts.system_admins_who_can_sign_in:
        logger.error(
            "password_login_disabled",
            problem="no system admin has a passkey or a linked Google / GitHub sign-in"
            " configured on this deployment",
            **fields,
        )
    else:
        logger.warning("password_login_disabled", **fields)
