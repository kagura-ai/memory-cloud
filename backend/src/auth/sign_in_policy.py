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

Everything here reads settings and the account's rows at call time and keeps
nothing. With the mode ``off`` nothing here opens a database session.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Literal

from sqlalchemy import and_, exists, func, select
from sqlalchemy.ext.asyncio import AsyncSession

import config.settings as _config_settings
from auth.session import SessionAmr, amr_recorded, session_amr
from auth.system_admin_mode import role_grants_system_admin
from auth.workspace_roles import WorkspaceRole
from db.base import get_db
from models.auth import User, WebAuthnCredential, Workspace, WorkspaceMember
from utils.exceptions import (
    MemoryCloudException,
    MfaEnrolmentRequiredError,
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


def enforcement_mode() -> EnforcementMode:
    """``REQUIRE_MFA_FOR_PASSWORD`` of this process (settings only, no I/O)."""
    return _settings().require_mfa_for_password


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
    mode = enforcement_mode()
    if mode == "off":
        return _FULL
    account_id = (identity.get("user_id") or identity.get("sub")) if identity is not None else None
    if identity is None or not isinstance(account_id, str) or not account_id:
        return SessionVerdict("reauth")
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

    Called by the session middleware only while the mode is on.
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


def refuse_gated_request(request: Request) -> None:
    """Raise the typed refusal for a request the sign-in policy held, if any.

    Called where a session user is required and none is set: when the
    middleware withheld the user (``request.state.mfa_gate``), the refusal
    says why (403 ``AUTH-311``, 401 ``AUTH-313`` or 503 ``AUTH-304``);
    otherwise this returns and the caller answers as it always has.

    One log line per refusal: ``mfa_gate_refused`` at info for ``AUTH-311``
    and ``AUTH-313`` (the handler skips its own), the exception handler's
    line for ``AUTH-304``.
    """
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
    error: MemoryCloudException = (
        MfaEnrolmentRequiredError() if gate == "enrol" else SignInAgainRequiredError()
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
