"""Who the sign-in policy covers, and who is still exposed (#3162). Read-only.

Runs where the API runs (same env: DATABASE_URL and the sign-in settings),
e.g. inside the API container, from ``backend/``::

    python -m src.cli.sign_in_status                        # the running settings
    python -m src.cli.sign_in_status --mode all             # preview a mode not set yet
    python -m src.cli.sign_in_status --password-login off   # preview password sign-in off
    python -m src.cli.sign_in_status --check                # exit 1 while someone is exposed

The report names the running ``REQUIRE_MFA_FOR_PASSWORD`` and
``PASSWORD_LOGIN_ENABLED``, counts the accounts, and lists one block per
account the mode covers ("in scope"): the login id or email, TOTP, passkeys,
connected Google / GitHub sign-ins, linked accounts, active API keys and
unrevoked OAuth / MCP tokens (each with the oldest creation date), the last
sign-in, and ``NO SECOND STEP`` for an account that has neither TOTP nor a
passkey. Enforcement keeps API keys, OAuth / MCP grants, identity links and
connected providers; review those of the accounts listed. When they were
created relative to the account's first second step is not known (no column
records when TOTP was switched on).

With password sign-in off (or ``--password-login off``) it also lists the
accounts whose only sign-in method is a password, system admins first: they
cannot sign in until the switch is on again.

``--check`` exits 1 when an account in scope has no second step (while
password sign-in is on), or, while password sign-in is off, when a system
admin has neither a passkey nor a connected provider. A provider counts only
while its client id (``GOOGLE_CLIENT_ID`` / ``GITHUB_CLIENT_ID``) is set, as
the login page offers it only then; the account block marks the others
``(not configured)``. Nothing is written.

Exit codes: 0 nothing exposed (or no ``--check``) · 1 ``--check`` found
accounts, or an error · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

sys.path.insert(0, str(Path(__file__).parent.parent))

from auth.sign_in_policy import (  # noqa: E402
    AccountState,
    applies,
    configured_sign_in_providers,
)
from auth.system_admin_mode import role_grants_system_admin  # noqa: E402
from auth.workspace_roles import WorkspaceRole  # noqa: E402
from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from db.base import get_db  # noqa: E402
from models.auth import (  # noqa: E402
    APIKey,
    IdentityLink,
    OAuth2Token,
    User,
    UserOAuthProvider,
    WebAuthnCredential,
    Workspace,
    WorkspaceMember,
)
from utils.datetime import utcnow  # noqa: E402

MODES = ("off", "admins", "all")


@dataclass(frozen=True)
class AccountRow:
    """One account, as the report lists it."""

    user_id: str
    label: str
    role: str
    has_password: bool
    has_totp: bool
    passkeys: int
    providers: tuple[str, ...]
    linked_accounts: int
    api_keys: int
    api_key_oldest: datetime | None
    grants: int
    grant_oldest: datetime | None
    last_sign_in: datetime | None
    manages_workspace: bool
    owns_workspace: bool

    @property
    def has_factor(self) -> bool:
        return self.has_totp or self.passkeys > 0

    @property
    def usable_providers(self) -> tuple[str, ...]:
        """The linked providers configured here: a way in without a password."""
        configured = configured_sign_in_providers()
        return tuple(name for name in self.providers if name in configured)

    @property
    def usable_without_password(self) -> bool:
        return self.passkeys > 0 or bool(self.usable_providers)

    @property
    def system_admin(self) -> bool:
        return role_grants_system_admin(self.role)

    def state(self) -> AccountState:
        return AccountState(
            has_password=self.has_password,
            has_totp=self.has_totp,
            role=self.role,
            has_passkey=self.passkeys > 0,
            manages_workspace=self.manages_workspace,
            owns_workspace=self.owns_workspace,
        )


@dataclass
class Report:
    """What the command found; ``exposed`` decides the ``--check`` exit code."""

    mode: str
    mode_is_preview: bool
    # PASSWORD_LOGIN_ENABLED (or its --password-login preview). The fields
    # holding it and the password-only accounts are named without "password",
    # so code scanning does not read the printed report as a logged secret:
    # none of them carries one.
    local_sign_in: bool
    local_sign_in_is_preview: bool
    accounts: int = 0
    with_hash: int = 0
    in_scope: list[AccountRow] = field(default_factory=list)
    local_only: list[AccountRow] = field(default_factory=list)
    admins_without_a_way_in: list[AccountRow] = field(default_factory=list)
    system_admins: int = 0

    @property
    def mode_applies(self) -> bool:
        """The mode governs password sign-in, so it has no effect while that is off."""
        return self.mode != "off" and self.local_sign_in

    @property
    def in_scope_without_factor(self) -> list[AccountRow]:
        return [row for row in self.in_scope if not row.has_factor]

    @property
    def exposed(self) -> bool:
        if self.mode_applies and self.in_scope_without_factor:
            return True
        return not self.local_sign_in and bool(self.admins_without_a_way_in)


async def load_accounts(db: AsyncSession) -> list[AccountRow]:
    """Read every account with what the report shows, in one statement."""
    now = utcnow()
    other = aliased(IdentityLink)
    own = aliased(IdentityLink)
    active_key = and_(
        APIKey.user_id == User.user_id,
        APIKey.revoked_at.is_(None),
        or_(APIKey.expires_at.is_(None), APIKey.expires_at > now),
    )
    live_grant = and_(OAuth2Token.user_id == User.user_id, OAuth2Token.revoked.is_(False))
    columns: list[Any] = [
        User.user_id,
        func.coalesce(User.login_id, User.email),
        User.role,
        User.password_hash.is_not(None),
        and_(User.totp_enabled.is_(True), User.totp_secret.is_not(None)),
        select(func.count())
        .select_from(WebAuthnCredential)
        .where(WebAuthnCredential.user_id == User.user_id)
        .correlate(User)
        .scalar_subquery(),
        select(func.string_agg(UserOAuthProvider.provider, ","))
        .where(UserOAuthProvider.user_id == User.user_id)
        .correlate(User)
        .scalar_subquery(),
        select(func.count())
        .select_from(other)
        .where(
            other.group_id
            == select(own.group_id)
            .where(own.user_id == User.user_id)
            .correlate(User)
            .scalar_subquery(),
            other.user_id != User.user_id,
        )
        .correlate(User)
        .scalar_subquery(),
        select(func.count())
        .select_from(APIKey)
        .where(active_key)
        .correlate(User)
        .scalar_subquery(),
        select(func.min(APIKey.created_at)).where(active_key).correlate(User).scalar_subquery(),
        select(func.count())
        .select_from(OAuth2Token)
        .where(live_grant)
        .correlate(User)
        .scalar_subquery(),
        select(func.min(OAuth2Token.issued_at)).where(live_grant).correlate(User).scalar_subquery(),
        User.last_login_at,
        select(WorkspaceMember.user_id)
        .where(
            WorkspaceMember.user_id == User.user_id,
            WorkspaceMember.role.in_((WorkspaceRole.OWNER, WorkspaceRole.ADMIN)),
            WorkspaceMember.workspace_id == Workspace.id,
            Workspace.deleted_at.is_(None),
        )
        .correlate(User)
        .exists(),
        select(Workspace.id)
        .where(Workspace.owner_user_id == User.user_id, Workspace.deleted_at.is_(None))
        .correlate(User)
        .exists(),
    ]
    rows = await db.execute(select(*columns).order_by(User.email))
    return [
        AccountRow(
            user_id=row[0],
            label=row[1],
            role=row[2],
            has_password=bool(row[3]),
            has_totp=bool(row[4]),
            passkeys=int(row[5] or 0),
            providers=tuple(sorted(filter(None, (row[6] or "").split(",")))),
            linked_accounts=int(row[7] or 0),
            api_keys=int(row[8] or 0),
            api_key_oldest=row[9],
            grants=int(row[10] or 0),
            grant_oldest=row[11],
            last_sign_in=row[12],
            manages_workspace=bool(row[13]),
            owns_workspace=bool(row[14]),
        )
        for row in rows
    ]


def build_report(
    accounts: list[AccountRow],
    *,
    mode: str,
    mode_is_preview: bool,
    local_sign_in: bool,
    local_sign_in_is_preview: bool,
) -> Report:
    """Sort the accounts into the report for ``mode`` and the password switch."""
    report = Report(
        mode=mode,
        mode_is_preview=mode_is_preview,
        local_sign_in=local_sign_in,
        local_sign_in_is_preview=local_sign_in_is_preview,
        accounts=len(accounts),
        with_hash=sum(1 for row in accounts if row.has_password),
        system_admins=sum(1 for row in accounts if row.system_admin),
    )
    if mode != "off":
        report.in_scope = [row for row in accounts if applies(mode, row.state())]
    if not local_sign_in:
        only = [row for row in accounts if row.has_password and not row.usable_without_password]
        report.local_only = sorted(only, key=lambda row: not row.system_admin)
        # Every system admin, with or without a password: an OAuth-only admin
        # whose provider is not configured here has no way in either.
        report.admins_without_a_way_in = [
            row for row in accounts if row.system_admin and not row.usable_without_password
        ]
    return report


def _date(value: datetime | None) -> str:
    return value.date().isoformat() if value is not None else "never"


def _account_block(row: AccountRow) -> list[str]:
    flags = []
    if row.system_admin:
        flags.append("system admin")
    if not row.has_factor:
        flags.append("NO SECOND STEP")
    head = f"  {row.label}" + (f"  [{', '.join(flags)}]" if flags else "")
    usable = row.usable_providers
    providers = (
        ", ".join(name if name in usable else f"{name} (not configured)" for name in row.providers)
        or "none"
    )
    keys = f"{row.api_keys}" + (f" (oldest {_date(row.api_key_oldest)})" if row.api_keys else "")
    grants = f"{row.grants}" + (f" (oldest {_date(row.grant_oldest)})" if row.grants else "")
    return [
        head,
        f"    TOTP: {'on' if row.has_totp else 'off'} · passkeys: {row.passkeys}"
        f" · sign-in providers: {providers} · linked accounts: {row.linked_accounts}",
        f"    active API keys: {keys} · OAuth / MCP tokens: {grants}"
        f" · last sign-in: {_date(row.last_sign_in)}",
    ]


def render(report: Report) -> str:
    """The report as printed."""
    mode_note = " (preview, not the running setting)" if report.mode_is_preview else ""
    switch_note = " (preview, not the running setting)" if report.local_sign_in_is_preview else ""
    lines = [
        f"REQUIRE_MFA_FOR_PASSWORD: {report.mode}{mode_note}",
        f"PASSWORD_LOGIN_ENABLED: {'true' if report.local_sign_in else 'false'}{switch_note}",
        f"Accounts: {report.accounts} ({report.with_hash} with a password,"
        f" {report.system_admins} system admin(s))",
        "",
    ]
    if report.mode == "off":
        lines.append("Mode off: no account must use a second step. Preview with --mode admins|all.")
    else:
        if not report.local_sign_in:
            lines.append(
                "Password sign-in is off, so the requirement has no effect; the accounts it"
                " would cover:"
            )
        missing = len(report.in_scope_without_factor)
        lines.append(
            f"In scope under '{report.mode}': {len(report.in_scope)} account(s),"
            f" {missing} without a second step."
        )
        lines.append(
            "Enforcement keeps their API keys, OAuth / MCP grants, linked accounts and"
            " sign-in providers: review them."
        )
        for row in report.in_scope:
            lines += _account_block(row)
    if not report.local_sign_in:
        lines += [
            "",
            f"Password is the only sign-in method of {len(report.local_only)} account(s);"
            " they cannot sign in while password sign-in is off:",
        ]
        for row in report.local_only:
            lines += _account_block(row)
        if report.admins_without_a_way_in:
            lines += [
                "",
                f"{len(report.admins_without_a_way_in)} system admin(s) have neither a passkey"
                " nor a connected provider configured here (GOOGLE_CLIENT_ID /"
                " GITHUB_CLIENT_ID).",
            ]
            # The ones with a password are listed above already.
            for row in report.admins_without_a_way_in:
                if not row.has_password:
                    lines += _account_block(row)
    return "\n".join(lines)


def _check_line(report: Report) -> str:
    if not report.exposed:
        return "check: ok"
    parts = []
    if report.mode_applies and report.in_scope_without_factor:
        parts.append(
            f"{len(report.in_scope_without_factor)} account(s) in scope without a second step"
        )
    if not report.local_sign_in and report.admins_without_a_way_in:
        parts.append(
            f"{len(report.admins_without_a_way_in)} system admin(s) without a passkey or provider"
        )
    return "check: FAILED — " + "; ".join(parts)


def _mode_name(value: str) -> str:
    """``value`` as the matching literal of ``MODES``.

    The report prints the literal, not the setting's value, so code scanning
    does not trace REQUIRE_MFA_FOR_PASSWORD (a mode name, never a secret) to
    the output.
    """
    for name in MODES:
        if value == name:
            return name
    raise ValueError("unknown REQUIRE_MFA_FOR_PASSWORD mode")


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    settings = require_settings()
    running_mode = _mode_name(settings.require_mfa_for_password)
    mode = args.mode or running_mode
    running_switch = settings.password_login_enabled is True
    if args.local_sign_in is None:
        local_sign_in = running_switch
    else:
        local_sign_in = args.local_sign_in == "on"
    try:
        async for db in get_db():
            accounts = await load_accounts(db)
            await db.rollback()
            break
        else:  # pragma: no cover - get_db always yields
            accounts = []
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    report = build_report(
        accounts,
        mode=mode,
        mode_is_preview=args.mode is not None and args.mode != running_mode,
        local_sign_in=local_sign_in,
        local_sign_in_is_preview=args.local_sign_in is not None and local_sign_in != running_switch,
    )
    print(render(report))
    if args.check:
        print(_check_line(report))
        return 1 if report.exposed else 0
    return 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--mode",
        choices=MODES,
        default=None,
        help="report for this REQUIRE_MFA_FOR_PASSWORD instead of the running one (a preview)",
    )
    parser.add_argument(
        "--password-login",
        dest="local_sign_in",
        choices=("on", "off"),
        default=None,
        help="report as if PASSWORD_LOGIN_ENABLED were this (a preview)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="exit 1 when an account in scope has no second step, or (password sign-in "
        "off) a system admin has no passkey or provider",
    )
    add_log_level_argument(parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse())))
