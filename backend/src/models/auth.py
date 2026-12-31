"""SQLAlchemy models for authentication and authorization.

Based on: kagura-ai/src/kagura/auth/models.py

Provides ORM models for:
- users table (OAuth2 users with RBAC)
- audit_logs table (security audit trail)
- api_keys table (Kagura API key management)
- external_api_keys table (OpenAI, Cohere etc. - DB managed)
- oauth_clients table (OAuth2 client applications - Issue #33)
- oauth_authorization_codes table (OAuth2 authorization codes - Issue #33)
- oauth_tokens table (OAuth2 access/refresh tokens - Issue #33)
- contexts table (Memory contexts - Issue #160, renamed from projects)
- context_members table (Context membership - Issue #160)
- mcp_tool_descriptions table (MCP tool i18n - Issue #160)
"""

import secrets
import uuid
from datetime import date as date_type
from datetime import datetime
from decimal import Decimal
from functools import cached_property
from typing import Any

from sqlalchemy import (
    CHAR,
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy import (
    Enum as SAEnum,
)
from sqlalchemy.dialects.postgresql import ARRAY, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql.elements import ColumnElement

from auth.deployment_clients import deployment_check
from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from auth.oauth_scope import client_registered_scope, granted_scope
from auth.workspace_roles import (
    CONTEXT_ROLE_CHECK_SQL,
    WORKSPACE_ROLE_CHECK_SQL,
    ContextRole,
    WorkspaceRole,
)
from config.oauth_deployment_clients import DEPLOYMENT_GRANT_TYPES, DEPLOYMENT_RESPONSE_TYPES
from db.base import Base
from db.constraint_names import CONTEXT_MEMBERS_CONTEXT_USER_UNIQUE
from models.json_types import NullableJSON, NullableJSONB
from utils.datetime import utcnow
from utils.public_id import PublicIdPrefix, public_id_column
from utils.redirect_uri import any_redirect_uri_matches


class User(Base):
    """User model for OAuth2 authentication and RBAC.

    System-level Roles (User.role):
        - admin: System Administrator (platform-wide access)
        - user: Standard user

    Workspace-level Roles (WorkspaceMember.role):
        - owner: Workspace owner
        - admin: Workspace admin (DIFFERENT from system admin)
        - member: Workspace member
        - viewer: Workspace viewer (read-only)

    Issue #166: System Admin vs Workspace Admin separation

    Attributes:
        id: Primary key
        email: User email (unique, from OAuth2)
        user_id: OAuth2 sub claim (unique)
        name: Display name
        picture: Profile picture URL
        role: Access control role (admin/user)
        is_initial_admin: First system admin flag (cannot be deleted/demoted)
        created_at: Account creation timestamp
        updated_at: Last modification timestamp
        last_login_at: Last login timestamp
        known_devices_since: When the first browser was registered as a known
            device (#1769). NULL until then: the first browser sign-in registers
            silently. Set once and never cleared — a password reset deletes the
            device rows but keeps this, so the next sign-in from every browser
            is reported.
        admitted_via: How the account was admitted (#2803, ``auth.admission``):
            ``beta_invite`` / ``allowlist`` / ``workspace_invitation`` /
            ``open_registration`` / ``first_user`` / ``admin_cli``, or
            ``unknown`` (backfill, or a creation nothing described).
        admitted_beta_invite_id: The ``beta_invites.id`` a ``beta_invite``
            admission spent. No foreign key: it survives the invite row.
        admitted_invite_issuer: ``admin`` or ``user``, from the inviter's
            ``users.role`` when the account was created (``beta_invite`` only).
            For an account created before v0.162.0 the f46 backfill took the
            inviter's role at upgrade time, and left the invite id, issuer and
            inviter NULL when no live invite remained (docs/deployment.md).
        admitted_by_user_id: The inviter of a user-minted invite. A
            ``SET NULL`` foreign key: deleting the inviter's account clears it.

        The four admission columns are written once, by the code that creates
        the row, and never rewritten; only the deletion of the inviter's account
        changes ``admitted_by_user_id`` afterwards (``clear_invitees_nowait``,
        with the foreign key's ``SET NULL`` as the backstop). The invite's label
        is never recorded.
    """

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # OAuth2 Identity
    email: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    picture: Mapped[str | None] = mapped_column(String(512), nullable=True)

    # Issue #175: User Preferences
    timezone: Mapped[str] = mapped_column(String(50), nullable=False, default="UTC", index=True)

    # Issue #221: i18n support
    locale: Mapped[str] = mapped_column(String(10), nullable=False, default="en", index=True)

    # Role & Permissions
    role: Mapped[str] = mapped_column(String(50), nullable=False, default="user", index=True)

    # Issue #166: System Admin Protection
    is_initial_admin: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, index=True
    )

    # Workspace (Issue #115 Phase B)
    current_workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )

    # Issue #246: current_context_id removed (context always explicit from Frontend/API)

    # Issue #51: Password + MFA authentication
    login_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True, index=True
    )
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    auth_method: Mapped[str] = mapped_column(
        String(20), nullable=False, default="oauth", server_default=text("'oauth'"), index=True
    )
    totp_secret: Mapped[str | None] = mapped_column(String(255), nullable=True)  # Fernet-encrypted
    totp_enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("false")
    )
    mfa_generation: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Admin plan filtering selects DISTINCT users; every selected column must support equality.
    totp_recovery_hashes: Mapped[list[str] | None] = mapped_column(NullableJSONB, nullable=True)
    # Issue #1678: when ownership of ``email`` was last proven — by an IdP
    # (backfilled for users with a linked OAuth provider) or by following a
    # link sent to the address. Password sign-in by email requires it.
    # ``auth_method`` keeps meaning "the original sign-in method"; whether a
    # user can sign in with a password is ``password_hash IS NOT NULL``.
    email_verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Issue #1734: set when the owner removed a sign-in provider, or a password
    # reset removed one. While set, a later Google sign-in with this account's
    # address is not linked to it automatically (``ensure_user`` refuses with
    # ``email_in_use``); connecting a provider from Profile still works.
    provider_auto_link_blocked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Issue #3264: when this account closed the one-time prompt about
    # announcement emails, with an answer or without one (naive UTC). Set
    # once; while it is set the prompt is not shown again.
    announcement_prompt_seen_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # Issue #3324: the wording version this account was last asked about in the
    # one-time question on service notices, answered or not. While it is the
    # current version the question is not shown again.
    mcp_notice_prompt_seen_version: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    known_devices_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    auth_provider: Mapped[str | None] = mapped_column(
        String(20), nullable=True
    )  # Issue #361: google, github

    # Issue #675 (epic #674): per-user workspace slot bonus.
    # Effective owned-workspace cap = 1 (base) + workspace_slot_bonus.
    # Grandfathered for existing users by alembic e15_675 migration.
    # Phase 1 (#674-A): admin sets manually. Phase 2 (separate epic):
    # Stripe-driven slot purchases will increment/decrement this column.
    workspace_slot_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )

    # #3260: the daily creation limit resets this account has used, across
    # every workspace it owns or has owned (``services.daily_limit_reset``).
    # Counted per owner so that deleting and re-creating a workspace, or an
    # ownership transfer, starts no fresh count; the window runs from
    # ``created_at`` above. What a use added to one day stays on the
    # workspace row (``Workspace.daily_limit_reset_extra``).
    daily_limit_resets_used: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )

    # Issue #1470: the user's shareable referral code. Lazily minted on the
    # first GET /referrals/me (``secrets.token_urlsafe``), so there is no
    # backfill and users who never open the page never get a row update.
    # Deliberately NOT ``user_id``: that column holds the OAuth ``sub`` claim,
    # which is the primary auth identifier for sessions, API keys and MCP auth
    # and must never appear in a URL the user is encouraged to share.
    referral_code: Mapped[str | None] = mapped_column(
        String(24), nullable=True, unique=True, index=True
    )

    # Issue #2803: how the account was admitted, written once at creation.
    # NOT NULL with a server default so a writer that does not know (an app
    # instance from before #2803 during a rolling deploy) records ``unknown``.
    admitted_via: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=text("'unknown'")
    )
    admitted_beta_invite_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )
    admitted_invite_issuer: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # ``use_alter``: a self-reference to ``user_id``, whose unique index
    # ``create_all`` builds after the table, so the key is added after it.
    admitted_by_user_id: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="SET NULL", use_alter=True),
        nullable=True,
        index=True,
    )

    # Relationships
    current_workspace: Mapped["Workspace | None"] = relationship(
        "Workspace", foreign_keys=[current_workspace_id]
    )

    # Constraints
    __table_args__ = (
        CheckConstraint("role IN ('admin', 'user')", name="valid_role"),
        CheckConstraint("auth_method IN ('password', 'oauth')", name="valid_auth_method"),
        # Issue #675: keep ORM CHECK in lockstep with alembic e15_675 so
        # ``Base.metadata.create_all()``-built schemas (used by some tests)
        # reject negative bonus values too. tests/test_schema_drift.py
        # verifies the SQL text matches the migration's ADD CONSTRAINT.
        CheckConstraint("workspace_slot_bonus >= 0", name="workspace_slot_bonus_nonneg"),
        # #3260: kept in lockstep with alembic f91_3260_daily_limit_resets.
        CheckConstraint("daily_limit_resets_used >= 0", name="daily_limit_resets_used_nonneg"),
        # Issue #1678: email sign-in / reset look accounts up by
        # ``lower(email)``. Non-unique (case variants may coexist; the lookup
        # fails closed). Mirrors alembic e86_1678_email_password.
        Index("ix_users_email_lower", text("lower(email)")),
        # Issue #2803: byte-identical to alembic f46_2803_admission_record.
        CheckConstraint(
            "admitted_via IN ('admin_cli', 'allowlist', 'beta_invite', 'first_user', "
            "'open_registration', 'unknown', 'workspace_invitation')",
            name="valid_admitted_via",
        ),
        CheckConstraint(
            "admitted_invite_issuer IN ('admin', 'user')",
            name="valid_admitted_invite_issuer",
        ),
        CheckConstraint(
            "admitted_via = 'beta_invite' OR (admitted_beta_invite_id IS NULL AND "
            "admitted_invite_issuer IS NULL AND admitted_by_user_id IS NULL)",
            name="admitted_invite_fields_beta_only",
        ),
        CheckConstraint(
            "admitted_by_user_id IS NULL OR admitted_invite_issuer = 'user'",
            name="admitted_by_user_issuer_user",
        ),
    )

    def __repr__(self) -> str:
        return f"<User(email='{self.email}', role='{self.role}')>"


class WebAuthnCredential(Base):
    """Discoverable passkey bound to the immutable account, removed on erasure."""

    __tablename__ = "webauthn_credentials"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.user_id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[bytes] = mapped_column(LargeBinary, nullable=False, unique=True)
    public_key: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    sign_count: Mapped[int] = mapped_column(BigInteger, nullable=False)
    transports: Mapped[list[str]] = mapped_column(JSON, nullable=False)
    aaguid: Mapped[str] = mapped_column(String(36), nullable=False)
    backup_eligible: Mapped[bool] = mapped_column(Boolean, nullable=False)
    backup_state: Mapped[bool] = mapped_column(Boolean, nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class UserOAuthProvider(Base):
    """Maps an OAuth identity (provider, sub) to its owning user (#517).

    Composite UNIQUE(provider, oauth_sub) preserves the invariant that an
    OAuth identity belongs to at most one user. UNIQUE(user_id, provider)
    means each user links a given provider at most once.

    Attributes:
        id: Primary key
        user_id: Owner user ID (foreign key → users.user_id, CASCADE delete)
        provider: OAuth provider name (google, github)
        oauth_sub: Provider-issued subject identifier (sub claim)
        linked_at: Timestamp when this provider was first linked
        last_used_at: Timestamp of most recent login via this provider
    """

    __tablename__ = "user_oauth_providers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    oauth_sub: Mapped[str] = mapped_column(String(255), nullable=False)
    linked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    __table_args__ = (
        UniqueConstraint("provider", "oauth_sub", name="uq_user_oauth_providers_provider_sub"),
        UniqueConstraint("user_id", "provider", name="uq_user_oauth_providers_user_provider"),
        CheckConstraint("provider IN ('google', 'github')", name="valid_oauth_provider"),
    )

    def __repr__(self) -> str:
        return f"<UserOAuthProvider(user_id='{self.user_id}', provider='{self.provider}')>"


# Issue #1678: what an emailed one-time link lets its holder do. Byte-identical
# to the CHECK below and to the e86 migration (schema drift test).
EMAIL_ACTION_PURPOSES: tuple[str, ...] = ("verify_email", "set_password", "reset_password")


class EmailActionToken(Base):
    """A single-use, expiring token delivered by email (Issue #1678).

    Only the SHA-256 hex digest of the token is stored; the raw token exists in
    the emailed link alone. A token is consumed by an atomic
    ``UPDATE ... WHERE used_at IS NULL AND expires_at > now`` so two concurrent
    requests cannot both use it.

    Attributes:
        id: Primary key (UUID).
        user_id: The account the link acts on (``ON DELETE CASCADE``).
        purpose: ``verify_email`` / ``set_password`` / ``reset_password``.
        token_hash: SHA-256 hex digest of the raw token (unique).
        email: The address the link was sent to. A link stops working when
            the account's email changes after it was sent.
        expires_at: Naive UTC expiry.
        used_at: Naive UTC time of consumption; NULL while unused.
        created_at: Naive UTC issue time.
    """

    __tablename__ = "email_action_tokens"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    purpose: Mapped[str] = mapped_column(String(20), nullable=False)
    token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        UniqueConstraint("token_hash", name="email_action_tokens_token_hash_key"),
        CheckConstraint(
            "purpose IN ('verify_email', 'set_password', 'reset_password')",
            name="valid_email_action_purpose",
        ),
        Index("ix_email_action_tokens_user_purpose", "user_id", "purpose"),
        # The hourly cleanup's ``used_at < cutoff OR expires_at < cutoff`` (#1738).
        Index("ix_email_action_tokens_used_at", "used_at"),
        Index("ix_email_action_tokens_expires_at", "expires_at"),
    )

    def __repr__(self) -> str:
        return f"<EmailActionToken(user_id='{self.user_id}', purpose='{self.purpose}')>"


class EmailSignupRequest(Base):
    """A pending email + password sign-up (Issue #1734).

    Written after the gate's non-consuming pre-check admitted the address;
    the account itself is created only when the emailed link is followed and
    a password is chosen. Only the SHA-256 hex digest of the token is stored.
    The row is deleted when the sign-up completes (``DELETE ... RETURNING``,
    so a link works once), when a newer request for the same address replaces
    it, and by the hourly cleanup once expired. No foreign key: there is no
    account yet. No return path is stored: the browser that started the
    sign-up keeps it.

    Attributes:
        id: Primary key (UUID), the only identifier ever logged.
        email: The normalized address (``lower(trim)``) the link was sent to.
        token_hash: SHA-256 hex digest of the raw token (unique).
        beta_invite_token_hash: SHA-256 hex digest of the closed-beta invite
            the request carried, or NULL. Never the raw invite token.
        locale: UI language of the sign-up page, validated; NULL = default.
        timezone: Browser time zone, validated; NULL = default.
        host_profile: The host profile the sign-up was requested on; NULL is
            the default profile (#3385).
        created_at: Naive UTC request time.
        expires_at: Naive UTC expiry (``EMAIL_SIGNUP_LINK_TTL_MINUTES``).
    """

    __tablename__ = "email_signup_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    token_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    beta_invite_token_hash: Mapped[str | None] = mapped_column(CHAR(64), nullable=True)
    locale: Mapped[str | None] = mapped_column(String(10), nullable=True)
    timezone: Mapped[str | None] = mapped_column(String(50), nullable=True)
    host_profile: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        UniqueConstraint("token_hash", name="email_signup_requests_token_hash_key"),
        Index("ix_email_signup_requests_email", "email"),
        Index("ix_email_signup_requests_expires_at", "expires_at"),
    )

    def __repr__(self) -> str:
        return f"<EmailSignupRequest(id='{self.id}')>"


class IdentityLink(Base):
    """One account's membership in a link set (Issue #1784).

    Accounts that share a ``group_id`` belong to one person. Ownership checks
    on private contexts and the memories in them match any member of the
    caller's set; roles and workspace membership stay per account. See
    ``services/identity_link_service.py``.

    Attributes:
        id: Primary key (UUID).
        group_id: The link set. Not a foreign key — a set is nothing but its
            rows.
        user_id: The account (``ON DELETE CASCADE``). Unique: an account is
            in at most one set.
        linked_by: The account whose session created this row
            (``ON DELETE SET NULL``, #1807): NULL once that account is gone.
        linked_at: Naive UTC time the account joined the set.
    """

    __tablename__ = "identity_links"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    group_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    linked_by: Mapped[str | None] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="SET NULL", name="identity_links_linked_by_fkey"),
        nullable=True,
    )
    linked_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", name="identity_links_user_id_key"),
        Index("ix_identity_links_group_id", "group_id"),
    )

    def __repr__(self) -> str:
        return f"<IdentityLink(user_id='{self.user_id}', group_id='{self.group_id}')>"


class UserKnownDevice(Base):
    """A browser that has signed in to an account before (Issue #1769).

    A sign-in from a browser not in this table emails the owner. The browser
    is identified by a long-lived device cookie; only the keyed HMAC of its
    value is stored, so the table identifies nothing without the server key.
    No IP address and no user agent are kept — they appear in the notice
    email only.

    Attributes:
        id: Primary key (UUID).
        user_id: The account (``ON DELETE CASCADE``).
        device_hash: HMAC-SHA256 hex digest of the device cookie value.
        first_seen: Naive UTC time of the first sign-in from this browser.
        last_seen: Naive UTC time of the latest sign-in; the retention job
            deletes rows not seen for ``known_device_retention_days``.
    """

    __tablename__ = "user_known_devices"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        server_default=func.gen_random_uuid(),
    )
    user_id: Mapped[str] = mapped_column(
        String(255),
        ForeignKey("users.user_id", ondelete="CASCADE"),
        nullable=False,
    )
    device_hash: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    last_seen: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())

    __table_args__ = (
        UniqueConstraint("user_id", "device_hash", name="user_known_devices_user_device_key"),
        # The retention job's ``last_seen < cutoff`` range scan.
        Index("ix_user_known_devices_last_seen", "last_seen"),
    )

    def __repr__(self) -> str:
        return f"<UserKnownDevice(user_id='{self.user_id}')>"


class AuditLog(Base):
    """Audit log model for security-sensitive operations.

    Security:
        - old_value_hash/new_value_hash store SHA256 hashes, NOT plaintext

    Attributes:
        id: Primary key
        user_email: Email of user who performed the action
        user_id: OAuth2 sub of user
        action: Action type (config_update, role_assign, etc.)
        resource: Resource identifier
        old_value_hash: SHA256 hash of old value
        new_value_hash: SHA256 hash of new value
        user_metadata: Additional context (JSON)
        ip_address: Client IP address
        user_agent: Client user agent
        created_at: Timestamp
    """

    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Who
    user_email: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # indexed since #2298 (f17): erasure, its re-run and ops look rows up by it
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # What
    action: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    resource: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # Details (SHA256 hashes, NOT plaintext!)
    old_value_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    new_value_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_metadata: Mapped[dict[str, Any] | None] = mapped_column(NullableJSON, nullable=True)

    # Context
    ip_address: Mapped[str | None] = mapped_column(String(45), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String, nullable=True)

    # Timestamp
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), index=True
    )

    def __repr__(self) -> str:
        return f"<AuditLog(action='{self.action}', resource='{self.resource}')>"


class APIKey(Base):
    """Kagura API Key model for programmatic access.

    Security:
        - SHA256 hash (never stores plaintext after creation)
        - Optional expiration
        - Revocation support

    Attributes:
        id: Primary key
        key_hash: SHA256 hash of API key
        key_prefix: First 16 characters (for display)
        name: Friendly name
        user_id: Owner user ID
        created_at: Creation timestamp
        last_used_at: Last usage timestamp
        revoked_at: Revocation timestamp (NULL = active)
        expires_at: Expiration timestamp (NULL = no expiration)
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # #1008: the id that leaves the server; ``id`` stays internal.
    public_id: Mapped[str] = public_id_column(PublicIdPrefix.API_KEY)

    # API Key Data
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # Issue #169: Workspace-scoped API keys (access all contexts in workspace)
    # Migration 034: context_id removed (deprecated)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # Issue #626: Public-bound API key — attribution to one is_public=true
    # context for per-key rate-limit, audit, and revoke. Mutually exclusive
    # with workspace_id (CHECK constraint at the DB level).
    bound_context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Issue #1275 (RFC-0002 P0-2): agent-bound member key. ON DELETE CASCADE,
    # not SET NULL — SET NULL would silently widen a dead agent's keys back to
    # full member scope (privilege escalation by deletion); CASCADE is also
    # what the account-erasure workspace hard-delete path relies on. Mutually
    # exclusive with bound_context_id (CHECK below). Key↔agent workspace
    # consistency is enforced at mint time in the service layer and
    # re-asserted defensively at verify.
    agent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("agents.id", ondelete="CASCADE"),
        nullable=True,
    )

    # #2129: the MCP default context of this key — a context-scoped tool
    # called without ``context_id`` runs in it (below ``?context=`` on the
    # URL). A preference, not a grant: the dispatcher writes it into the
    # arguments and the same resolvers decide. Never on a public-bound or an
    # agent-bound key (CHECKs below; agents keep their binding default).
    # SET NULL: deleting the context leaves the key without a default.
    default_context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="SET NULL"),
        nullable=True,
    )

    # #1952: the connector this key is the write key of. The FK is the link;
    # the ``connector:{id}`` name is display and uniqueness only. CASCADE, not
    # SET NULL — a key outliving its connector would be an unowned
    # workspace-wide write key (the ``agent_id`` argument above), and the
    # ``resources`` / ``workspaces`` cascades remove connectors without going
    # through ``delete_connector``. Key↔connector workspace equality is
    # enforced at mint and re-asserted at verify, like the agent binding.
    connector_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspace_connectors.id", ondelete="CASCADE"),
        nullable=True,
    )

    # The account that issued this key when it is not the key's holder (a key
    # a workspace owner provisioned for a member, migration f80). NULL: the
    # holder issued it (or nothing recorded otherwise). A key with an issuer
    # acts as its holder everywhere except the holder's private contexts,
    # which it never reaches (``auth.credential_delegation``). Not a foreign
    # key: the issuer may leave or be erased; the marker must stay.
    issued_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Migration 034: Visibility control (Zero-knowledge model)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    visibility_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Migration 035: Encrypted plaintext for display until hidden
    plaintext_encrypted: Mapped[str | None] = mapped_column(String, nullable=True)

    # Indexes
    __table_args__ = (
        Index("idx_user_name", "user_id", "name"),
        Index("idx_revoked", "revoked_at"),
        Index("idx_expires", "expires_at"),
        Index("idx_api_keys_bound_context_id", "bound_context_id"),
        # Issue #1275: partial index over only the agent-bound rows so the
        # verify-path agent lookup and per-agent key listings stay
        # proportional to bound keys, not the table.
        Index(
            "idx_api_keys_agent",
            "agent_id",
            postgresql_where=text("agent_id IS NOT NULL"),
        ),
        CheckConstraint(
            "bound_context_id IS NULL OR workspace_id IS NULL",
            name="ck_api_keys_binding_workspace_exclusion",
        ),
        # Issue #1275: agent binding and public binding are mutually
        # exclusive, extending the exclusion precedent above.
        CheckConstraint(
            "agent_id IS NULL OR bound_context_id IS NULL",
            name="ck_api_keys_agent_public_exclusion",
        ),
        # Issue #1281 item 4: an agent-bound member key is always
        # workspace-scoped. Enforced at mint + re-asserted at verify; this
        # single-table CHECK makes it a structural DB guarantee (migration e67).
        CheckConstraint(
            "agent_id IS NULL OR workspace_id IS NOT NULL",
            name="ck_api_keys_agent_requires_workspace",
        ),
        # #2129: the credential default context (migration f09).
        Index("idx_api_keys_default_context_id", "default_context_id"),
        CheckConstraint(
            "default_context_id IS NULL OR bound_context_id IS NULL",
            name="ck_api_keys_default_not_bound",
        ),
        CheckConstraint(
            "default_context_id IS NULL OR agent_id IS NULL",
            name="ck_api_keys_default_not_agent",
        ),
        # #1952: a connector's write key (migration f13). Partial like
        # idx_api_keys_agent — the FK cascade and the rotate lookup read it.
        # The CHECKs keep it a plain workspace key: workspace-scoped, not
        # agent-bound, no default context (not public-bound follows from
        # requires_workspace + ck_api_keys_binding_workspace_exclusion).
        Index(
            "idx_api_keys_connector",
            "connector_id",
            postgresql_where=text("connector_id IS NOT NULL"),
        ),
        CheckConstraint(
            "connector_id IS NULL OR workspace_id IS NOT NULL",
            name="ck_api_keys_connector_requires_workspace",
        ),
        CheckConstraint(
            "connector_id IS NULL OR agent_id IS NULL",
            name="ck_api_keys_connector_not_agent",
        ),
        CheckConstraint(
            "connector_id IS NULL OR default_context_id IS NULL",
            name="ck_api_keys_connector_not_default",
        ),
    )

    def __repr__(self) -> str:
        return f"<APIKey(name='{self.name}', prefix='{self.key_prefix}')>"


class ShareKey(Base):
    """Context-scoped, read-only, TTL-bounded share key (Issue #1027).

    A shareable credential that lets a user hand out a temporary, narrow,
    recall-only key for **one** context without exposing their personal API
    key. It is a *composition* of three already-shipped primitives, kept in
    its own table so the security invariants are structural rather than
    enforced by branching the hot ``api_keys`` auth path:

    - Context scope (#629/#626 prior art): ``context_id`` binds the key to a
      single context. Unlike ``APIKey.bound_context_id`` (which is
      ``is_public``-only attribution), a share key may bind a **private**
      context the user owns — confinement comes from the dedicated verify
      path (``ShareKeyManager`` + the share-recall dependency), never from
      inheriting the owner's current workspace.
    - Read scope (#649): ``scope`` is fixed to ``"memory:read"``. The key is
      only ever honored by the dedicated share-recall surface; every other
      endpoint authenticates against ``api_keys`` and therefore rejects a
      share key outright (fail-closed allow-list, not a verb deny-list).
    - TTL (#889 prior art): ``expires_at`` is **always** set — a share key is
      time-limited by construction. ``ShareKeyManager`` clamps the requested
      lifetime to a 30-day ceiling and rejects expired keys on use.

    Security:
        - SHA256 hash (never stores plaintext)
        - Mandatory expiry (``expires_at`` is NOT NULL)
        - Per-key revoke + audit (``revoked_at`` / ``last_used_at``)
    """

    __tablename__ = "share_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # #1008: the id that leaves the server; ``id`` stays internal.
    public_id: Mapped[str] = public_id_column(PublicIdPrefix.SHARE_KEY)

    # Key material
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    key_prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # The single context this key is confined to (#1027). Required — a share
    # key with no binding has no meaning. CASCADE so a deleted context takes
    # its share keys with it (the key would resolve to nothing anyway).
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        nullable=False,
        # Index is declared explicitly in __table_args__ (idx_share_keys_context_id)
        # rather than via index=True here, to avoid create_all emitting a second
        # auto-named ix_share_keys_context_id that the migration does not have.
    )

    # Fixed to "memory:read". Stored explicitly (not implied) for auditability
    # and so a future widening is an explicit, reviewable change.
    scope: Mapped[str] = mapped_column(
        String(32), nullable=False, default="memory:read", server_default="memory:read"
    )

    # Timestamps. expires_at is NOT NULL — share keys always expire (#1027 AC).
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

    __table_args__ = (
        Index("idx_share_keys_user_name", "user_id", "name"),
        Index("idx_share_keys_context_id", "context_id"),
        Index("idx_share_keys_revoked", "revoked_at"),
        Index("idx_share_keys_expires", "expires_at"),
    )

    def __repr__(self) -> str:
        return f"<ShareKey(name='{self.name}', prefix='{self.key_prefix}')>"


class ExternalAPIKey(Base):
    """External API Key model for third-party services (OpenAI, Cohere etc.).

    User-specific API keys stored encrypted in database.

    Security:
        - Fernet symmetric encryption (can decrypt for usage)
        - Per-user API keys
        - Audit trail

    Attributes:
        id: Primary key
        key_name: Unique identifier (e.g., "openai_embedding")
        provider: Service provider (e.g., "openai", "cohere")
        encrypted_value: Fernet-encrypted API key value
        user_id: Owner user ID
        created_at: Creation timestamp
        updated_at: Last modification timestamp
        updated_by: Email of user who last modified
    """

    __tablename__ = "external_api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # API Key Identity
    key_name: Mapped[str] = mapped_column(String(100), nullable=False, index=True)
    provider: Mapped[str] = mapped_column(String(50), nullable=False, index=True)

    # Encrypted Value (Fernet)
    encrypted_value: Mapped[str] = mapped_column(String, nullable=False)

    # Owner
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # Issue #82 → #160: Context-scoped external keys (renamed from project)
    context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        nullable=True,
    )

    # Issue #146: Workspace-scoped external keys
    # Issue #385: NOT NULL — every external API key belongs to exactly one workspace.
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )

    # Issue #105: Enable/disable state
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
    )

    # Audit Trail
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )
    updated_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Indexes
    __table_args__ = (
        Index("idx_external_user_provider", "user_id", "provider"),
        Index("idx_external_updated", "updated_at"),
        Index("idx_external_enabled", "user_id", "provider", "enabled"),  # Issue #105
        # Issue #385: at most one enabled key per (workspace, context, provider).
        # Includes context_id so the service-layer context > workspace priority
        # contract (embedding / llm / reranker) permits a context-scoped key and
        # a workspace-scoped (context_id IS NULL) fallback to coexist for the
        # same provider. Disabled keys are exempt so an owner can hold a spare
        # key in disabled state. NULLS NOT DISTINCT (PG 15+) makes NULL
        # context_ids collide, blocking two workspace-scoped rows for the same
        # provider.
        Index(
            "uq_external_api_keys_workspace_provider_enabled",
            "workspace_id",
            "context_id",
            "provider",
            unique=True,
            postgresql_where=text("enabled = true"),
            postgresql_nulls_not_distinct=True,
        ),
        # Issue #385: unique key_name per workspace. Guarantees the
        # scalar_one_or_none() lookups in the update/toggle/delete handlers can
        # never raise MultipleResultsFound (→ 500) on legacy data pre-#381 that
        # had per-user uniqueness only.
        Index(
            "uq_external_api_keys_workspace_key_name",
            "workspace_id",
            "key_name",
            unique=True,
        ),
    )

    def __repr__(self) -> str:
        status = "enabled" if self.enabled else "disabled"
        return f"<ExternalAPIKey(key_name='{self.key_name}', provider='{self.provider}', {status})>"


# ============================================================================
# OAuth2 Authorization Server Models (Issue #33)
# ============================================================================


class OAuth2Client(Base):
    """OAuth2 Client model for registered applications.

    Stores OAuth2 client registration data for applications that want to
    access Kagura Memory Cloud API (e.g., ChatGPT Connectors, Claude Desktop).

    Attributes:
        id: Primary key
        client_id: OAuth2 client identifier (unique, public)
        client_secret_hash: SHA256 hash of client secret (confidential, always required)
        client_name: Human-readable name (e.g., "ChatGPT Connector")
        owner_id: User ID who registered this client. ``None`` for clients
            created via Dynamic Client Registration (RFC 7591) — DCR is a
            public, owner-less endpoint, so the workspace context is resolved
            from the consenting user's session at ``/authorize`` time
            rather than from the client record. See migration revision
            ``d04_519_oauth_owner_nullable`` (issue #519).
        redirect_uris: Allowed redirect URIs (JSON array)
        grant_types: Allowed grant types (JSON array: authorization_code, refresh_token)
        response_types: Allowed response types (JSON array: code)
        scope: Allowed scopes (space-separated: memory:read, memory:write, memory:admin)
        token_endpoint_auth_method: Client authentication method (client_secret_post, client_secret_basic)
        created_at: Registration timestamp
        updated_at: Last modification timestamp

    Authlib Integration:
        Implements the required interface for Authlib's AuthorizationCodeGrant:
        - get_client_id(): Returns client_id
        - get_default_redirect_uri(): Returns first redirect_uri
        - check_redirect_uri(redirect_uri): Validates redirect_uri
        - has_client_secret(): Returns True (always)
        - check_client_secret(secret): Validates client secret
        - check_token_endpoint_auth_method(method): Validates auth method
        - check_response_type(response_type): Validates response_type
        - check_grant_type(grant_type): Validates grant_type
        - get_allowed_scope(scope): The scope granted for a request, by the
          rule in ``auth.oauth_scope`` (#1686)
    """

    __tablename__ = "oauth_clients"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Client Identity
    client_id: Mapped[str] = mapped_column(String(48), nullable=False, unique=True, index=True)
    client_secret_hash: Mapped[str] = mapped_column(
        String(64), nullable=False
    )  # SHA256 hash (always required)
    client_name: Mapped[str] = mapped_column(String(100), nullable=False)
    # Issue #519 (#513 follow-up): DCR-registered clients (RFC 7591) have no
    # human owner — ``dynamic_client_registration`` creates them with
    # ``owner_id=None``. Admin-managed clients still record the creating
    # user's id. Migration revision ``d04_519_oauth_owner_nullable`` drops
    # the corresponding NOT NULL DB constraint.
    owner_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)

    # Issue #169: Workspace-scoped OAuth clients (access all contexts in workspace)
    # Migration 034: context_id removed (deprecated)
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )

    # OAuth2 Configuration
    redirect_uris: Mapped[list[str]] = mapped_column(
        JSON, nullable=False
    )  # ["https://example.com/callback"]
    grant_types: Mapped[list[str]] = mapped_column(
        JSON, nullable=False, default=["authorization_code", "refresh_token"]
    )
    response_types: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=["code"])
    scope: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=DCR_DEFAULT_SCOPE,
    )
    token_endpoint_auth_method: Mapped[str] = mapped_column(
        String(50), nullable=False, default="client_secret_post"
    )

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )

    # Migration 034: Visibility control (Zero-knowledge model)
    hidden_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    visibility_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Migration 035: Encrypted plaintext secret for display until hidden
    plaintext_secret_encrypted: Mapped[str | None] = mapped_column(String, nullable=True)

    # Migration 036: Provider type (claude, chatgpt, cursor, gemini, custom; DCR
    # also stores codex, hermes, openclaw for loopback native clients — #1657;
    # gemini by exact Google redirect — #2222; muse by its exact callback URIs — #2410, #2487;
    # grok by its exact callback URI — #2779; operator_registered for a client an
    # operator added at runtime — #3298)
    provider: Mapped[str] = mapped_column(String(50), nullable=False, server_default="custom")

    #: #3405: the host profile the row belongs to; NULL is the default profile.
    host_profile: Mapped[str | None] = mapped_column("host_profile_id", String(64), nullable=True)

    # Relationships
    tokens: Mapped[list["OAuth2Token"]] = relationship(
        "OAuth2Token", back_populates="client", cascade="all, delete"
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<OAuth2Client(client_id='{self.client_id}', name='{self.client_name}')>"

    # ========================================================================
    # Authlib Interface Methods
    # ========================================================================

    def get_client_id(self) -> str:
        """Get client identifier.

        Required by Authlib.

        Returns:
            Client ID string
        """
        return self.client_id

    def get_default_redirect_uri(self) -> str | None:
        """Get default redirect URI.

        Required by Authlib.

        Returns:
            First redirect URI or None
        """
        gate = deployment_check(self)
        if gate.governed:
            # #3262: a deployment client's URIs come from its settings entry.
            return gate.entry.redirect_uris[0] if gate.entry is not None else None
        if self.redirect_uris and len(self.redirect_uris) > 0:
            return self.redirect_uris[0]
        return None

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        """Validate redirect URI.

        Required by Authlib. Supports trailing ``/*`` wildcard patterns in
        registered ``redirect_uris`` to accommodate ChatGPT/Claude per-connector
        dynamic callback URLs (Issue #207). Exact matching is preserved for
        patterns without ``*``.

        A deployment-defined client (#3262) matches its settings entry's URIs
        character for character only: no wildcard, no loopback port relaxation.

        Args:
            redirect_uri: Redirect URI to validate

        Returns:
            True if redirect_uri matches any registered pattern
        """
        gate = deployment_check(self)
        if gate.governed:
            return gate.entry is not None and redirect_uri in gate.entry.redirect_uris
        return any_redirect_uri_matches(self.redirect_uris, redirect_uri)

    def has_client_secret(self) -> bool:
        """Check if client has a secret.

        Required by Authlib.

        Returns:
            True (always, since client_secret_hash is NOT NULL)
        """
        return True

    def check_client_secret(self, secret: str) -> bool:
        """Validate client secret.

        Required by Authlib.

        Args:
            secret: Client secret to validate

        Returns:
            True if secret matches stored hash (for a deployment-defined
            client, #3262: the digest in its settings entry; the row stores
            none)
        """
        import hashlib

        secret_hash = hashlib.sha256(secret.encode()).hexdigest()
        gate = deployment_check(self)
        if gate.governed:
            return gate.entry is not None and secrets.compare_digest(
                secret_hash, gate.entry.client_secret_sha256
            )
        return secrets.compare_digest(secret_hash, self.client_secret_hash)

    def check_token_endpoint_auth_method(self, method: str) -> bool:
        """Validate token endpoint authentication method.

        Required by Authlib.

        Args:
            method: Authentication method (e.g., "client_secret_post")

        Returns:
            True if method matches registered method (for a
            deployment-defined client, #3262: its settings entry's method)
        """
        gate = deployment_check(self)
        if gate.governed:
            return gate.entry is not None and method == gate.entry.token_endpoint_auth_method
        return method == self.token_endpoint_auth_method

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        """Validate endpoint authentication method.

        Required by Authlib 1.6.5+ for client authentication.

        Args:
            method: Authentication method (e.g., "client_secret_post")
            endpoint: Endpoint type (e.g., "token", "revocation")

        Returns:
            True if method matches registered method
        """
        if endpoint == "token" or deployment_check(self).governed:
            return self.check_token_endpoint_auth_method(method)
        # For other endpoints, allow if it matches token endpoint method
        return method == self.token_endpoint_auth_method

    def check_response_type(self, response_type: str) -> bool:
        """Validate response type.

        Required by Authlib.

        Args:
            response_type: Response type (e.g., "code")

        Returns:
            True if response_type is in registered response_types (for a
            deployment-defined client, #3262: the fixed ``code``)
        """
        gate = deployment_check(self)
        if gate.governed:
            return gate.entry is not None and response_type in DEPLOYMENT_RESPONSE_TYPES
        return response_type in self.response_types

    def check_grant_type(self, grant_type: str) -> bool:
        """Validate grant type.

        Required by Authlib.

        Args:
            grant_type: Grant type (e.g., "authorization_code")

        Returns:
            True if grant_type is in registered grant_types (for a
            deployment-defined client, #3262: the fixed code and refresh grants)
        """
        gate = deployment_check(self)
        if gate.governed:
            return gate.entry is not None and grant_type in DEPLOYMENT_GRANT_TYPES
        return grant_type in self.grant_types

    def get_allowed_scope(self, scope: str | None) -> str | None:
        """Get the scope granted for a request.

        Required by Authlib, which calls it while it validates an
        authorization request and uses the result as the request's scope.
        It applies the same rule as the authorization and device endpoints
        (``auth.oauth_scope.granted_scope`` on this client's registered
        scope), so both paths grant the same scope (#1686).

        Args:
            scope: Requested scope (space-separated), or ``None``.

        Returns:
            The granted scope, or ``None`` when nothing can be granted (Authlib
            answers ``invalid_scope``). A deployment-defined client (#3262)
            works from its settings entry's scope (``client_registered_scope``).
        """
        return granted_scope(scope, client_registered_scope(self)) or None

    def is_public_client(self) -> bool:
        """Whether the client authenticates by ``client_id`` alone (method ``none``).

        Never for a row the deployment rule governs (#3262): its method comes
        from the settings and is never ``none``.
        """
        if deployment_check(self).governed:
            return False
        return self.token_endpoint_auth_method == "none"  # noqa: S105 — not a credential


class OAuthGrantSetting(Base):
    """A user's settings for one OAuth client they authorized (#2129).

    ``oauth_tokens`` rows are per issuance, so a per-grant preference needs
    its own row: one per ``(user_id, client_id)``. Today it carries the MCP
    default context of the app's connection — a context-scoped tool called
    without ``context_id`` over a bearer token of this client runs in it
    (below ``?context=`` on the URL). Chosen on the consent page or set
    afterwards (``PUT /api/v1/me/oauth/grants/{client_id}/default-context``).

    Attributes:
        user_id: The authorizing user (OAuth2 sub, like ``oauth_tokens``).
        client_id: The client; the row goes with the client (CASCADE).
        default_context_id: The default context, ``None`` for none. SET NULL
            when the context is deleted.
        created_at: Naive UTC creation time (like the other OAuth tables).
        updated_at: Naive UTC time of the last change.
    """

    __tablename__ = "oauth_grant_settings"

    user_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    client_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"),
        primary_key=True,
    )
    default_context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="SET NULL"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    __table_args__ = (
        Index("idx_oauth_grant_settings_client_id", "client_id"),
        Index("idx_oauth_grant_settings_default_context_id", "default_context_id"),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<OAuthGrantSetting(user_id='{self.user_id}', client_id='{self.client_id}')>"


class OAuth2AuthorizationCode(Base):
    """OAuth2 Authorization Code model.

    Stores short-lived authorization codes issued during OAuth2 flow.
    Codes are single-use and expire after 10 minutes (RFC 6749 recommendation).

    Attributes:
        id: Primary key
        code: Authorization code (unique, random)
        client_id: Client that requested the code
        user_id: User who authorized (OAuth2 sub)
        redirect_uri: Redirect URI used in authorization request
        scope: Granted scope (space-separated)
        code_challenge: PKCE code challenge (optional, not used but kept for future)
        code_challenge_method: PKCE method ("S256" or "plain")
        auth_time: Authorization timestamp (when user consented)
        expires_at: Expiration timestamp (auth_time + 600s)

    Authlib Integration:
        Implements the required interface for Authlib's AuthorizationCodeGrant:
        - get_redirect_uri(): Returns redirect_uri
        - get_scope(): Returns scope
        - get_auth_time(): Returns auth_time
        - get_code_challenge(): Returns code_challenge
        - get_code_challenge_method(): Returns code_challenge_method
        - is_expired(): Checks if code is expired
    """

    __tablename__ = "oauth_authorization_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Authorization Code Data
    code: Mapped[str] = mapped_column(String(120), nullable=False, unique=True, index=True)
    client_id: Mapped[str] = mapped_column(String(48), nullable=False, index=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # OAuth2 Flow Data
    redirect_uri: Mapped[str] = mapped_column(String(512), nullable=False)
    scope: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # PKCE Support (RFC 7636 - not enforced but kept for future)
    code_challenge: Mapped[str | None] = mapped_column(String(128), nullable=True)
    code_challenge_method: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # RFC 8707 Resource Indicators (Issue #157)
    resource: Mapped[str | None] = mapped_column(String(512), nullable=True)  # Audience for token

    # Timestamps
    auth_time: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)

    #: #3405: the host profile the row belongs to; NULL is the default profile.
    host_profile: Mapped[str | None] = mapped_column("host_profile_id", String(64), nullable=True)
    #: #3405: the approval the row descends from; NULL for one made before the column existed.
    grant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    # Indexes
    __table_args__ = (
        Index("idx_oauth_codes_client_user", "client_id", "user_id"),
        Index("idx_oauth_codes_resource", "resource"),  # RFC 8707
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<OAuth2AuthorizationCode(code='{self.code[:8]}...', client='{self.client_id}')>"

    # ========================================================================
    # Authlib Interface Methods
    # ========================================================================

    def get_redirect_uri(self) -> str:
        """Get redirect URI.

        Required by Authlib.

        Returns:
            Redirect URI string
        """
        return self.redirect_uri

    def get_scope(self) -> str | None:
        """Get granted scope.

        Required by Authlib.

        Returns:
            Scope string or None
        """
        return self.scope

    def get_auth_time(self) -> int:
        """Get authorization timestamp.

        Required by Authlib.

        Returns:
            Unix timestamp (seconds since epoch)
        """
        return int(self.auth_time.timestamp())

    def get_code_challenge(self) -> str | None:
        """Get PKCE code challenge.

        Required by Authlib (PKCE extension).

        Returns:
            Code challenge string or None
        """
        return self.code_challenge

    def get_code_challenge_method(self) -> str | None:
        """Get PKCE code challenge method.

        Required by Authlib (PKCE extension).

        Returns:
            Method ("S256" or "plain") or None
        """
        return self.code_challenge_method

    def is_expired(self) -> bool:
        """Check if authorization code is expired.

        Required by Authlib.

        Returns:
            True if code is expired (current time > expires_at)
        """
        return utcnow() > self.expires_at


def generate_user_code(length: int = 8) -> str:
    """Generate a random user code for Device Authorization Grant.

    Returns an uppercase alphanumeric string of the given length.
    Used by the device authorization endpoint to create human-typable codes.

    Args:
        length: Code length (default 8, per RFC 8628 recommendations).

    Returns:
        Random uppercase alphanumeric string.
    """
    import string

    alphabet = string.ascii_uppercase + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


class OAuth2DeviceCode(Base):
    """OAuth2 Device Authorization Code model (RFC 8628, Issue #536).

    Stores pending device authorization requests. Created when a CLI client
    calls the device authorization endpoint; updated when the user approves
    or denies via the browser consent flow.

    Authlib Integration:
        Implements the required interface for Authlib's DeviceCodeGrant:
        - get_client_id(): Returns client_id
        - get_user_code(): Returns user_code
        - get_scope(): Returns scope
        - is_expired(): Checks if device code is expired
    """

    __tablename__ = "oauth_device_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    device_code: Mapped[str] = mapped_column(String(255), nullable=False, unique=True)
    user_code: Mapped[str] = mapped_column(String(8), nullable=False, unique=True)
    client_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Indexed for the password reset's purge by account (#1738).
    user_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    scope: Mapped[str | None] = mapped_column(String(255), nullable=True)

    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    denied_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    authorized_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    #: #3405: the host profile the row belongs to; NULL is the default profile.
    host_profile: Mapped[str | None] = mapped_column("host_profile_id", String(64), nullable=True)
    #: #3405: the approval of this device code; NULL while it is not approved, and for an
    #: approval made before the column existed.
    grant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    client: Mapped["OAuth2Client"] = relationship("OAuth2Client")

    def __repr__(self) -> str:
        return f"<OAuth2DeviceCode(device_code='{self.device_code[:8]}...', client='{self.client_id}')>"

    # ========================================================================
    # Authlib Interface Methods
    # ========================================================================

    def get_client_id(self) -> str:
        return self.client_id

    def get_user_code(self) -> str:
        return self.user_code

    def get_scope(self) -> str | None:
        return self.scope

    def is_expired(self) -> bool:
        return utcnow() > self.expires_at


class OAuthTokenStorage(Base):
    """Singleton issuance mode; only the explicit finalizer enables hashes."""

    __tablename__ = "oauth_token_storage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    __table_args__ = (
        CheckConstraint("id = 1", name="ck_oauth_token_storage_singleton"),
        CheckConstraint("mode IN ('bridge', 'hashed')", name="ck_oauth_token_storage_mode"),
    )


class OAuth2Token(Base):
    """OAuth2 Access Token model.

    Stores tagged SHA-256 digests after explicit finalization; bridge mode
    temporarily retains legacy plaintext for rolling-deployment compatibility.

    Attributes:
        id: Primary key
        client_id: Client that owns the token
        user_id: User who authorized (OAuth2 sub)
        token_type: Token type (always "Bearer")
        access_token: Tagged SHA-256 digest (legacy plaintext during bridge)
        refresh_token: Tagged SHA-256 digest (optional; plaintext during bridge)
        scope: Granted scope (space-separated)
        revoked: Revocation status (False = active)
        issued_at: Token issuance timestamp
        access_token_revoked_at: Access token revocation timestamp (NULL = active)
        refresh_token_revoked_at: Refresh token revocation timestamp (NULL = active)
        expires_in: Access token lifetime in seconds (default: 3600)

    Authlib Integration:
        Implements the required interface for Authlib's AuthorizationServer:
        - get_client_id(): Returns client_id
        - get_scope(): Returns scope
        - get_expires_in(): Returns expires_in
        - get_expires_at(): Returns issued_at + expires_in
        - is_expired(): Checks if access token is expired
        - is_revoked(): Checks if access token is revoked
        - is_refresh_token_active(): Checks if refresh token is valid
    """

    __tablename__ = "oauth_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    # Token Owner
    client_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("oauth_clients.client_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)

    # Token Data
    token_type: Mapped[str] = mapped_column(String(20), nullable=False, default="Bearer")
    access_token: Mapped[str] = mapped_column(String(255), nullable=False, unique=True, index=True)
    refresh_token: Mapped[str | None] = mapped_column(
        String(255), nullable=True, unique=True, index=True
    )
    scope: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Status
    revoked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, index=True)

    # Timestamps
    issued_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, server_default=func.now())
    access_token_revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    refresh_token_revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Expiration
    expires_in: Mapped[int] = mapped_column(Integer, nullable=False, default=3600)  # 1 hour

    # RFC 8707 Resource Indicators (Issue #157)
    resource: Mapped[str | None] = mapped_column(String(512), nullable=True)  # Audience claim (aud)

    #: #3405: the host profile the row belongs to; NULL is the default profile.
    host_profile: Mapped[str | None] = mapped_column("host_profile_id", String(64), nullable=True)
    #: #3405: the approval the row descends from; NULL for one made before the column existed.
    grant_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)

    # Relationships
    client: Mapped["OAuth2Client"] = relationship("OAuth2Client", back_populates="tokens")

    # Indexes
    __table_args__ = (
        Index("idx_oauth_tokens_client_user", "client_id", "user_id"),
        Index("idx_oauth_tokens_resource", "resource"),  # RFC 8707
        # #3410: the tokens of one grant. NULL (made before the column existed) is left out.
        Index(
            "ix_oauth_tokens_grant_id",
            "grant_id",
            postgresql_where=text("grant_id IS NOT NULL"),
        ),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<OAuth2Token(id={self.id!r}, client={self.client_id!r})>"

    # ========================================================================
    # Authlib Interface Methods
    # ========================================================================

    def get_client_id(self) -> str:
        """Get client identifier.

        Required by Authlib.

        Returns:
            Client ID string
        """
        return self.client_id

    def get_scope(self) -> str | None:
        """Get granted scope.

        Required by Authlib.

        Returns:
            Scope string or None
        """
        return self.scope

    def get_expires_in(self) -> int:
        """Get access token lifetime.

        Required by Authlib.

        Returns:
            Lifetime in seconds
        """
        return self.expires_in

    def get_expires_at(self) -> int:
        """Get access token expiration timestamp.

        Required by Authlib.

        Returns:
            Unix timestamp (seconds since epoch)
        """
        return int(self.issued_at.timestamp()) + self.expires_in

    def is_expired(self) -> bool:
        """Check if access token is expired.

        Required by Authlib.

        Returns:
            True if token is expired (current time > issued_at + expires_in)
        """
        # ====================================================================
        # BUG FIX #83-5: OAuth2 token timezone consistency
        # ====================================================================
        # Problem: time.time() (float, UTC timestamp) was compared with
        #          get_expires_at() which uses issued_at (timezone-aware datetime).
        #          This mixing of naive/aware datetimes could cause issues.
        #
        # Solution: Use utcnow().timestamp() for consistency with
        #           issued_at field (which is timezone-aware).
        #
        # Impact: More reliable token expiry checks, especially around DST
        #         transitions or timezone changes.
        # ====================================================================

        return utcnow().timestamp() > self.get_expires_at()

    def is_revoked(self) -> bool:
        """Check if access token is revoked.

        Required by Authlib.

        Returns:
            True if access_token_revoked_at is set or revoked flag is True
        """
        return self.revoked or self.access_token_revoked_at is not None

    def is_refresh_token_active(self) -> bool:
        """Check if refresh token is valid.

        Required by Authlib (for refresh token grant).

        Returns:
            True if refresh token exists and is not revoked (neither its own
            column nor the row's ``revoked`` flag)
        """
        if not self.refresh_token:
            return False
        if self.revoked or self.refresh_token_revoked_at is not None:
            return False
        return True

    def check_client(self, client: "OAuth2Client") -> bool:
        """Check if token belongs to the given client.

        Required by Authlib RefreshTokenGrant._validate_request_token().

        Args:
            client: OAuth2Client instance to check against

        Returns:
            True if token was issued to this client, False otherwise
        """
        return self.client_id == client.client_id


class UsageStats(Base):
    """API usage statistics for quota management.

    Tracks all API requests for billing and quota enforcement.
    Issue #48 - Usage Statistics - Plan Limits & Usage Tracking

    Attributes:
        id: Primary key
        user_id: OAuth2 user ID (sub claim)
        endpoint: API endpoint path
        method: HTTP method
        status_code: Response status code
        response_time_ms: Response time in milliseconds
        created_at: Request timestamp
        date: Request date (for daily aggregation)
    """

    __tablename__ = "usage_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    endpoint: Mapped[str] = mapped_column(String(255), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    status_code: Mapped[int] = mapped_column(Integer, nullable=False)
    response_time_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())
    date: Mapped[date_type] = mapped_column(Date, nullable=False, index=True)
    context_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contexts.id", ondelete="SET NULL"), nullable=True
    )
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="SET NULL"), nullable=True
    )
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), nullable=True
    )  # Deprecated, kept for backward compatibility

    # Issue #626: Soft reference to api_keys.id for per-key attribution on
    # public endpoints. Not an FK — attribution rows must survive key
    # deletion so billing/audit reports stay readable.
    api_key_id: Mapped[int | None] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("idx_usage_stats_user_date", "user_id", "date"),
        Index("idx_usage_stats_user_endpoint", "user_id", "endpoint", "date"),
        Index("idx_usage_stats_endpoint", "endpoint", "date"),
        Index("idx_usage_stats_context_date", "context_id", "date"),
        Index("idx_usage_stats_workspace_date", "workspace_id", "date"),
        Index("idx_usage_stats_project_date", "project_id", "date"),
        Index("idx_usage_stats_api_key_id", "api_key_id"),
    )


class ContextReadAttribution(Base):
    """Diagnostic read-attribution for cross-context recall (#1228).

    A cross-context ``recall(context_ids=[A, B, ...])`` bills ONE quota
    unit — the single ``UsageStats`` row logged under the primary context
    (A). Read activity on the other listed contexts is recorded here, one
    row per ADDITIONAL context, so per-context read visibility (the
    memory-health retrieval grading) sees them.

    Deliberately a separate table, not extra ``UsageStats`` rows: every
    ``UsageStats`` consumer counts rows for quota/billing/analytics, and a
    marker-based scheme would tax each of them (7 call sites today, every
    future one) with a "remember to exclude" filter. Attribution rows are
    structurally invisible to them by construction.

    ``context_id`` cascades on context deletion (unlike ``UsageStats``'
    SET NULL): an attribution row for a deleted context carries no
    diagnostic value, while billing rows must survive for audit.
    """

    __tablename__ = "context_read_attributions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("contexts.id", ondelete="CASCADE"), nullable=False
    )
    endpoint: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=func.now())

    __table_args__ = (
        # The memory-health usage window scans (user_id, created_at) and
        # groups by context_id — one covering index serves both shapes.
        Index("idx_context_read_attr_user_created", "user_id", "created_at"),
        Index("idx_context_read_attr_context", "context_id"),
    )


# ============================================================================
# Context-based Multi-Collection (Issue #82 → #160: renamed from Project)
# ============================================================================

# Issue #887: context-level trust tiers (server-authoritative). CHECK is
# derived from this ordered tuple (single quotes), byte-identical to the alembic
# migration literal; new values are APPENDED, never reordered.
CONTEXT_TRUST_TIER_TRUSTED = "trusted"
CONTEXT_TRUST_TIER_EXTERNAL = "external"

_ALL_CONTEXT_TRUST_TIERS: tuple[str, ...] = (
    CONTEXT_TRUST_TIER_TRUSTED,
    CONTEXT_TRUST_TIER_EXTERNAL,
)


class Context(Base):
    """Context model for multi-collection memory workspace.

    Allows workspaces to organize memories into separate namespaces (work, personal,
    context-specific, etc.). Each context maps to a separate Qdrant collection and
    can be shared among workspace members.

    Issue #82: Context-based Multi-Collection Support
    Issue #115 Phase B: Workspace-level Multi-tenancy
    Issue #160: Renamed from Project to Context
    Issue #165: Added privacy control (private vs shared contexts)

    Attributes:
        id: Primary key (UUID)
        workspace_id: Workspace ID (foreign key) - owner of this context
        name: Context name (lowercase alphanumeric + hyphen/underscore only, used for collection naming)
        display_name: Human-readable display name (can contain spaces, mixed case, special characters)
        description: Optional context description
        summary: LLM-oriented context summary (200-500 chars)
        usage_guide: LLM-oriented memory usage guidelines
        created_by: User ID who created this context
        is_private: Privacy flag (TRUE = creator only, FALSE = shared with workspace)
        created_at: Creation timestamp
        updated_at: Last modification timestamp
        deleted_at: Soft delete timestamp
        deleted_by: User ID who deleted this context
        is_locked: Lock flag (prevents deletion when TRUE)
        store_turns: Whether connected clients' conversation turns are stored
            here (Issue #3091, services.turn_store)
        store_turns_changed_at / store_turns_changed_by: last change of it
        turn_retention_days: the context's retention period for stored turns
            (NULL = the deployment default)

    Privacy (Issue #165):
        - is_private = TRUE: Only creator can access (default)
        - is_private = FALSE: Workspace members can access (Pro plan required)

    Collection Naming:
        Each context maps to a Qdrant collection named:
        kagura_workspace_{workspace_id}_context_{name}

    Constraints:
        - Context name must match pattern: ^[a-z0-9_-]+$
        - (workspace_id, name) is unique
        - "default" is reserved for auto-created context
    """

    __tablename__ = "contexts"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    display_name: Mapped[str | None] = mapped_column(
        String(200), nullable=True
    )  # Human-readable display name
    description: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Issue #160: LLM-oriented fields for get_context_info
    summary: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # 200-500 chars context overview
    usage_guide: Mapped[str | None] = mapped_column(
        Text, nullable=True
    )  # Memory usage guidelines for AI

    created_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    deleted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Issue #169: Last used timestamp for recent usage sorting in MCP
    last_used_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, server_default=func.now()
    )

    # Issue #165: Privacy control (private vs shared contexts)
    is_private: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")

    # Issue #238: Public REST API access flag
    is_public: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Issue #238: Resource linkage for public contexts
    resource_id: Mapped[str | None] = mapped_column(String(255), nullable=True)

    # Issue #85: Context lock to prevent accidental deletion
    is_locked: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")

    # Issue #887: server-authoritative trust tier. This is the PREFERRED trust
    # mechanism — trust is stamped on the context at provision time (connector
    # contexts = 'external'), so every memory in the context inherits it
    # server-side regardless of client-supplied per-row source_type (survives
    # BYOK key leakage). 'trusted' (default) = user-owned; 'external' =
    # connector-ingested / untrusted-origin. A recall(filters={'trust_tier':
    # 'trusted'}) read excludes external-origin contexts from behaviour-
    # influencing reads. CHECK is pinned by
    # test_valid_context_trust_tier_check_constraint_matches_migration_literal.
    trust_tier: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=CONTEXT_TRUST_TIER_TRUSTED
    )

    # Issue #101: Sleep Maintenance mode
    # 'full' = all phases (personal AI memory)
    # 'edges_only' = Edge Discovery + Reindex only (resource ingest contexts)
    # 'skip' = no sleep maintenance (large-scale / externally managed; default)
    sleep_mode: Mapped[str] = mapped_column(String(20), nullable=False, server_default="skip")

    # Issue #3091: stored conversation turns (services.turn_store). ``store_turns``
    # is the owner's setting; the two stamps record the last change in either
    # direction (``changed_by`` is a user sub, NULL after a hand-over turned it
    # off); ``turn_retention_days`` NULL means the deployment default. The CHECKs
    # below are byte-identical to migration f78_3091_store_turns.
    store_turns: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )
    store_turns_changed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    store_turns_changed_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    turn_retention_days: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # Constraints
    __table_args__ = (
        # Note: Index idx_contexts_workspace_name is created in migration with WHERE deleted_at IS NULL
        CheckConstraint("name ~ '^[a-z0-9_-]+$'", name="valid_context_name"),
        # Issue #3091: the retention period, NULL or 1..365 days.
        CheckConstraint(
            "turn_retention_days IS NULL OR (turn_retention_days >= 1 AND turn_retention_days <= 365)",
            name="ck_contexts_turn_retention_days",
        ),
        # Issue #3091: a context with store_turns on is private, not public, has
        # no resource_id and is trusted. A backstop: the guards in
        # services.turn_store refuse first.
        CheckConstraint(
            "NOT store_turns OR (is_private AND NOT is_public AND resource_id IS NULL "
            "AND trust_tier = 'trusted')",
            name="ck_contexts_store_turns_private",
        ),
        # Issue #887: CHECK derived from ``_ALL_CONTEXT_TRUST_TIERS`` (single
        # quotes), byte-identical to the alembic migration literal.
        CheckConstraint(
            f"trust_tier IN ({', '.join(repr(t) for t in _ALL_CONTEXT_TRUST_TIERS)})",
            name="valid_context_trust_tier",
        ),
        # Issue #238 / migration a96 — global partial UNIQUE on
        # ``contexts.resource_id`` excluding soft-deleted rows. Mirrored to
        # the ORM so ``Base.metadata.create_all`` matches the production schema.
        Index(
            "ux_contexts_resource_id_active",
            "resource_id",
            unique=True,
            postgresql_where=text("resource_id IS NOT NULL AND deleted_at IS NULL"),
        ),
        # #1963: the key ``fk_memories_workspace_context`` references, so a
        # memory's (workspace_id, context_id) must name its context's
        # workspace. Plain (not partial): an FK target needs a full unique
        # index. Built CONCURRENTLY in migration f14_1963_memories_ws_ctx_fk.
        Index("ux_contexts_workspace_id_id", "workspace_id", "id", unique=True),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<Context(name='{self.name}', workspace_id='{self.workspace_id}')>"

    @property
    def is_default(self) -> bool:
        """Check if this is the default context.

        Returns:
            True if context name is "default"
        """
        return self.name == "default"


def _zero_floor(base: int, addon: int | None) -> int:
    """Defense-in-depth quota helper (#569).

    A plan-tier ``base`` of 0 means the feature is excluded from the tier —
    no addon row can raise the effective limit above 0. Encoded in the data
    (``base == 0``) rather than by plan name so a future paid tier with
    ``base > 0`` automatically gets addon stacking (mirrors the rule from
    PR #568 / #560 for ``sleep_enabled_contexts_limit``).

    Callers that scale the addon to a different unit before stacking
    (e.g. ``effective_storage_limit_bytes`` converts MB→bytes) must pass
    the **scaled** value as ``addon`` so the zero-floor check happens on
    the final unit.
    """
    if base == 0:
        return 0
    return base + (addon or 0)


def stacked_limit(base: int, addon: int | None) -> int:
    """A tier base plus a bonus, under the #569 zero-floor rule (public form).

    For code outside this module that projects a limit for a tier the
    workspace is not on yet (the #1941 pre-expiry notice); the ``effective_*``
    properties stay the source for the workspace's current tier.
    """
    return _zero_floor(base, addon)


# Entitlement provenance (#1095). The values name WHO last set the entitlement, so
# the external billing reconciler can revert ONLY what it owns:
#   - external_billing → billing-owned: the external service set it via the internal
#     endpoint; the reconciler MAY reconcile/revert it against the billing source.
#   - admin_grant      → locally-owned: a human set it locally (admin/comp grant OR
#     owner self-service); the reconciler MUST NOT revert it. This is also the
#     protective default, so pre-column rows and never-touched workspaces are never
#     auto-reverted (an external-billing workspace self-heals to external_billing on
#     the next push). "No active billing linkage" is a separate signal the reconciler
#     derives from its own subscription data, not from this column.
ENTITLEMENT_SOURCE_EXTERNAL_BILLING = "external_billing"
ENTITLEMENT_SOURCE_ADMIN_GRANT = "admin_grant"
# Ordered (tuple) so the derived CHECK literal is deterministic and byte-identical
# to the alembic migration — the single-source-of-truth pattern used for
# ``_ALL_CONTEXT_TRUST_TIERS`` (#887). Append-only: a new value must be added to
# the END so the literal stays stable, and the migration literal updated to match.
ENTITLEMENT_SOURCES = (ENTITLEMENT_SOURCE_EXTERNAL_BILLING, ENTITLEMENT_SOURCE_ADMIN_GRANT)

# #3378: the two values of ``Workspace.kind``.
WORKSPACE_KIND_STANDARD = "standard"
WORKSPACE_KIND_PROFILE = "profile"


class Workspace(Base):
    """Workspace model for multi-user team management.

    Workspaces are the billing and grouping layer for users. Users can belong
    to multiple workspaces, and each workspace can have multiple contexts
    that are shared among members.

    Issue #115 Phase B: Workspace-level Multi-tenancy

    Attributes:
        id: Primary key (UUID)
        name: Workspace display name
        description: Optional description
        owner_user_id: Owner user ID (creator)
        host_profile_id: Host profile the workspace belongs to; NULL = standard kind
        plan_name: Billing plan (free/basic/pro/promax)
        daily_api_limit: Daily API call limit
        weekly_api_limit: Weekly API call limit
        created_at: Creation timestamp
        updated_at: Last modification timestamp
        deleted_at: Soft delete timestamp

    Relationships:
        members: Workspace members (many-to-many through workspace_members)
        contexts: Contexts owned by this workspace (one-to-many)

    Constraints:
        - plan_name must be in: free, basic, pro, promax
    """

    __tablename__ = "workspaces"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    # Issue #276: slug removed - not used for routing, caused UX issues
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    # Issue #1094: monotonic version bumped on every ownership transfer, so
    # external sessions / tokens bound to a *previous* owner can be invalidated
    # by a downstream consumer. The consumer (e.g. handoff-token epoch check) is
    # a separate follow-up — this column is the producer side of that contract.
    ownership_epoch: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # #3378: the id of the host profile (``config/host_profiles.py``) this
    # workspace belongs to. NULL is the standard kind: every workspace this
    # release creates. Read the kind from this column only, never from the
    # ``HOST_PROFILES`` setting: a row keeps its kind when its profile leaves
    # the setting. One live workspace per owner and profile
    # (``ux_workspaces_owner_host_profile``). The API returns ``kind``, never
    # this id.
    host_profile_id: Mapped[str | None] = mapped_column(String(64), nullable=True)

    # Billing & Plan
    plan_name: Mapped[str] = mapped_column(String(50), nullable=False, server_default="free")
    # #805: memory_limit column dropped — it was a vestigial denormalized mirror of
    # plan_tier.memory_limit with no live consumer (effective_memory_limit reads the
    # tier, not a column). SSoT is plan_tier.memory_limit. daily/weekly_api_limit are
    # a separate "legacy API limit" concern (see effective_daily_api_limit) — out of
    # #805 scope, intentionally left in place.
    daily_api_limit: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1000")
    weekly_api_limit: Mapped[int] = mapped_column(Integer, nullable=False, server_default="5000")

    # Issue #238: Addon bonus columns (Migration 048)
    addon_memory_bonus: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    addon_mcp_quota_bonus: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    addon_rest_quota_bonus: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    addon_public_quota_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    addon_member_bonus: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    addon_context_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Issue #15
    addon_analysis_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Issue #494
    addon_storage_bonus_mb: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Issue #485
    addon_sleep_contexts_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Issue #560: Sleep-enabled contexts addon (PRO-only)
    addon_connector_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Spec 2026-06-02: extra ai-worker connector seats addon
    addon_memories_per_day_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # #1975: extra memories created per UTC day addon
    addon_history_retention_days_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # #2739: days added to the 90-day operation history retention

    # Issue #1470: memory-quota bonus earned through the referral program.
    #
    # DO NOT add this column to any of the three addon collections:
    #   - ``config.billing_addons.ADDON_COLUMNS``
    #   - ``admin_plans._ADDON_FIELD_SPECS``
    #   - ``AddonCalculatorService.recalculate_workspace_bonuses``'s bonuses dict
    #
    # It is deliberately named WITHOUT the ``addon_`` prefix and kept outside
    # that machinery, because each of those paths would destroy it:
    #   1. The legacy plan push with ``addons`` and the ordered billing snapshot
    #      with non-null ``plan`` replace every column in
    #      ``config.billing_addons.ADDON_COLUMNS`` (full-replace semantics).
    #      Billing knows nothing about referrals, so the reward would silently
    #      evaporate at the exact moment a referred user converts to paid.
    #   2. ``addon_*`` columns are a CACHE of ``SUM(WorkspaceAddon.quantity x
    #      unit_value)`` and are rewritten with that absolute value on every
    #      recalc; a referral-written value with no backing ``WorkspaceAddon``
    #      row is reset to 0 and reported as drift by
    #      ``GET /admin/plans/addon-cache-consistency``. (#665 fixed exactly
    #      this bug for admin grants — see ``admin_plans.py`` cmd_deploy notes.)
    #   3. ``ADDON_UNIT_VALUES["extra_memory"]`` is 10000 and the admin quota
    #      PUT rejects non-multiples, so the reward amount is not even
    #      expressible through that path.
    #
    # This column's own source of truth is the ``referral_grants`` ledger; it is
    # recomputed as an absolute SUM over non-revoked rows, never incremented.
    # ``tests/api/test_referral_addon_isolation.py`` guards the three absences.
    referral_memory_bonus: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )  # Issue #1470

    # #3260: daily creation limit resets (``services.daily_limit_reset``). Not
    # an add-on: like ``referral_memory_bonus`` above these stay out of the
    # three add-on collections and carry no ``addon_`` prefix, or the billing
    # push and the add-on recalculation would overwrite them. The count of
    # resets used is the owner's (``User.daily_limit_resets_used``); these
    # two hold what the uses added to one UTC day of THIS workspace.
    # ``daily_limit_reset_extra``: creations the resets used on the UTC day of
    # ``daily_limit_reset_last_used_at`` added to that day's allowance; it
    # applies only while that day is today, so it never carries over.
    daily_limit_reset_extra: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default="0"
    )
    daily_limit_reset_last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Issue #1095: provenance of the current entitlement. ``admin_grant`` (default)
    # = locally-owned, protected from the external billing reconciler;
    # ``external_billing`` = billing-owned, reconcilable. See the module-level
    # ENTITLEMENT_SOURCE_* constants for the full contract.
    entitlement_source: Mapped[str] = mapped_column(
        String(32), nullable=False, server_default=ENTITLEMENT_SOURCE_ADMIN_GRANT
    )
    # #3114: whether a Max plan an administrator granted counts for
    # ``eligible_for=kagura-public`` (``api.routes.me_workspaces._eligibility``).
    # Set and cleared by a system administrator only; kept when the plan's
    # source changes and not consulted while the plan comes from billing.
    eligible_on_grant: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default="false", default=False
    )

    # #1969: when the daily capacity sweep first saw this Free, billing-managed
    # workspace over the Free capacity (naive UTC). Cleared by the same sweep
    # once it is within capacity again or no longer a lock candidate, so the
    # 30-day purge clock restarts after a cleanup or a re-subscription. NULL
    # for every paid, admin-managed or self-hosted workspace.
    capacity_locked_since: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # #1969: when the day-29 "1 day left" mail of the current lock went out
    # (or may have: delivery uncertain), naive UTC. The purge runs only on a
    # later calendar day, so no data is deleted without that final warning.
    # Cleared together with ``capacity_locked_since``.
    capacity_purge_final_notice_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # #1969: when the first countdown mail of the current lock went out (or
    # may have), naive UTC. The purge also needs it at least 7 calendar days
    # earlier, so a late-enabled notice flag never yields a one-day warning.
    # Cleared together with ``capacity_locked_since``.
    capacity_purge_first_notice_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Issue #709: Per-workspace embedding spend caps (USD, BYOK-only). NULL =
    # "inherit tier default from ``PlanTier.embedding_*_cap_usd``"; non-NULL =
    # admin-set override. These are **override** columns (REPLACE the tier
    # default), not addons (ADD to it) — the cap is a ceiling, not a quota
    # that addons expand. CHECK ``>= 0`` enforced in migration ``e16_709``.
    embedding_daily_cap_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)
    embedding_monthly_cap_usd: Mapped[Decimal | None] = mapped_column(Numeric(10, 6), nullable=True)

    # Issue #494: per-workspace default + quality model selection for
    # Memory Analysis. Both nullable — analysis is gated
    # by a separate allowlist; until a workspace is opted-in there's no
    # need for a model choice. SET NULL on llm_pricing delete so a
    # pricing row removal does not cascade into the workspace.
    analysis_default_model_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("llm_pricing.id", ondelete="SET NULL"),
        nullable=True,
    )
    analysis_quality_model_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey("llm_pricing.id", ondelete="SET NULL"),
        nullable=True,
    )

    @cached_property
    def _plan_tier(self):
        """Cached plan tier lookup (lazy import to avoid circular dependency)."""
        from config.plan_tiers import get_plan_tier

        return get_plan_tier(self.plan_name)

    @property
    def kind(self) -> str:
        """``"standard"``, or ``"profile"`` for a workspace of a host profile (#3378)."""
        return WORKSPACE_KIND_STANDARD if self.host_profile_id is None else WORKSPACE_KIND_PROFILE

    @property
    def has_active_billing_contract(self) -> bool:
        """Whether a paid subscription is still running for this workspace (#1940).

        True while the external billing service owns the entitlement and keeps
        it on a paid tier. Billing holds the paid tier through a scheduled
        cancellation and through the payment-failure grace period, and pushes
        ``free`` only once the contract has ended, so these two columns cover
        the whole window in which the workspace (or its owner's account) must
        not be deleted. A locally-owned paid tier (``admin_grant``, e.g. a comp
        grant) has no subscription behind it and does not count.
        """
        from config.plan_tiers import PlanName

        return (
            self.entitlement_source == ENTITLEMENT_SOURCE_EXTERNAL_BILLING
            and self.plan_name != PlanName.FREE
        )

    @property
    def effective_memory_limit(self) -> int:
        """Memory limit including addon bonus and the referral bonus (#1470).

        The two bonuses are summed *before* ``_zero_floor`` so the zero-base
        guard still applies to the total: a tier with ``memory_limit == 0``
        cannot be lifted above 0 by a referral any more than by an addon.

        Each operand is coalesced individually rather than relying on
        ``_zero_floor``'s single ``or 0``: both columns are ``nullable=False``
        with ``server_default="0"``, but a transient (unflushed) ORM object can
        still carry ``None``, and ``None + 0`` raises before the helper is ever
        reached.
        """
        return _zero_floor(
            self._plan_tier.memory_limit,
            (self.addon_memory_bonus or 0) + (self.referral_memory_bonus or 0),
        )

    @property
    def effective_referral_memory_bonus(self) -> int:
        """The part of :attr:`effective_memory_limit` that referrals add (#3310).

        For display only. ``0`` on a tier with ``memory_limit == 0``, where the
        zero floor drops every bonus.
        """
        added = max(0, self.effective_memory_limit - self._plan_tier.memory_limit)
        return min(added, max(0, self.referral_memory_bonus or 0))

    @property
    def effective_memories_per_day(self) -> int:
        """Memories that may be created per UTC day: plan tier base (#1549) +
        the ``extra_memories_per_day`` addon (#1975).

        ``AddonCalculatorService`` accumulates the addon into
        ``addon_memories_per_day_bonus`` (mirrors ``effective_max_connectors``).
        """
        return _zero_floor(self._plan_tier.memories_per_day, self.addon_memories_per_day_bonus)

    @property
    def effective_turn_memory_limit(self) -> int:
        """Live stored conversation turns allowed (#3091): the plan tier's
        ``turn_memory_limit``. No add-on and no referral bonus."""
        return _zero_floor(self._plan_tier.turn_memory_limit, 0)

    @property
    def effective_turns_per_day(self) -> int:
        """Stored conversation turns that may be created per UTC day (#3091):
        the plan tier's ``turns_per_day``. No add-on."""
        return _zero_floor(self._plan_tier.turns_per_day, 0)

    @property
    def effective_history_retention_days(self) -> int:
        """Operation history retention in days (#2739): the base
        (``OPERATION_HISTORY_RETENTION_DAYS``, default 90, #3166) plus the
        ``extra_history_retention_days`` add-on, capped (``config.retention``).

        Not tier-scaled: the base is the same on every tier. Whether anything is
        recorded or readable is the ``operation_history`` entitlement's call.
        """
        from config.retention import operation_history_retention_days

        return operation_history_retention_days(self.addon_history_retention_days_bonus)

    @property
    def effective_mcp_calls_per_day(self) -> int:
        """MCP API calls/day: plan tier base + addon (Issue #238)."""
        return _zero_floor(self._plan_tier.mcp_calls_per_day, self.addon_mcp_quota_bonus)

    @property
    def effective_mcp_calls_per_week(self) -> int:
        """Weekly MCP API call limit: plan tier base + addon (Issue #238)."""
        return _zero_floor(self._plan_tier.mcp_calls_per_week, self.addon_mcp_quota_bonus)

    @property
    def effective_rest_calls_per_day(self) -> int:
        """REST API calls/day: plan tier base + addon (Issue #238).

        The zero-base guard in ``_zero_floor`` ensures a manual addon row
        cannot grant REST access to a tier that excludes it (#569).
        """
        return _zero_floor(self._plan_tier.rest_calls_per_day, self.addon_rest_quota_bonus)

    @property
    def effective_rest_calls_per_week(self) -> int:
        """Weekly REST API call limit: plan tier base + addon (Issue #238)."""
        return _zero_floor(self._plan_tier.rest_calls_per_week, self.addon_rest_quota_bonus)

    @property
    def effective_public_calls_per_day(self) -> int:
        """Public REST API calls/day: plan tier base + addon (Issue #238).

        FREE and BASIC have ``public_calls_per_day == 0``. The public REST
        *serve* routes pause on exactly this value
        (``services.plan_suspension.ensure_public_serving_allowed``, #1939),
        so the zero-base guard here is what keeps a stray ``WorkspaceAddon``
        row from granting public-API access to a tier that excludes it
        (#569). The ``public_contexts`` feature flag gates only
        *making* a context public (#1551, XL-only): PRO keeps
        ``public_calls_per_day == 1000`` as a serve-only cap so contexts that
        are already public keep answering.
        """
        return _zero_floor(self._plan_tier.public_calls_per_day, self.addon_public_quota_bonus)

    @property
    def effective_public_calls_per_week(self) -> int:
        """Weekly Public REST API call limit: plan tier base + addon (Issue #238)."""
        return _zero_floor(self._plan_tier.public_calls_per_week, self.addon_public_quota_bonus)

    @property
    def effective_max_contexts(self) -> int:
        """Max contexts: plan tier base + addon."""
        return _zero_floor(self._plan_tier.max_contexts_per_workspace, self.addon_context_bonus)

    @property
    def effective_max_members(self) -> int:
        """Max members: plan tier base + addon (Issue #229)."""
        return _zero_floor(self._plan_tier.max_members_per_workspace, self.addon_member_bonus)

    @property
    def effective_analysis_runs_per_day(self) -> int:
        """Memory Analysis runs/day: plan tier base + addon (Issue #494).

        FREE and BASIC have ``analysis_runs_per_day == 0``. Access is also
        gated by ``auth.analysis_gates.require_pro_tier`` which checks the
        ``memory_analysis`` feature flag (``plan_tiers.py`` ``FEATURE_MIN_PLANS``);
        the zero-base guard here is defense-in-depth in case that feature
        gate is ever bypassed (#569).
        """
        return _zero_floor(self._plan_tier.analysis_runs_per_day, self.addon_analysis_bonus)

    @property
    def effective_storage_limit_bytes(self) -> int:
        """File-storage hard cap (bytes): plan tier base + addon (Issue #485).

        ``addon_storage_bonus_mb`` stores the bonus in MB to align with the
        ``ADDON_UNIT_VALUES["extra_storage"]`` unit; the conversion to bytes
        happens here so callers always see a single unit at the boundary.

        Addon bytes are computed first, then passed through ``_zero_floor``
        (#569): a tier with ``storage_limit_bytes == 0`` has no file storage
        and no storage add-on lifts it. ``0`` is a real limit everywhere it is
        read (#3112): the upload reservation refuses every upload, the usage
        API reports 0, and the capacity lock and downgrade eligibility count
        any stored byte as over. There is no "unlimited" value.
        """
        addon_bytes = (self.addon_storage_bonus_mb or 0) * 1024 * 1024
        return _zero_floor(self._plan_tier.storage_limit_bytes, addon_bytes)

    @property
    def effective_max_resource_tokens(self) -> int:
        """Max resource tokens: tier-fixed value (Issue #663).

        There is no addon for resource tokens — the cap is purely
        tier-determined. The property exists for API surface symmetry with
        the other ``effective_*`` quotas so ``EffectiveQuotaService`` can
        expose it through the same key shape; no ``_zero_floor`` is needed
        because there is no addon to clamp.
        """
        return self._plan_tier.max_resource_tokens

    @property
    def effective_max_connectors(self) -> int:
        """Max ai-worker connectors: plan tier base + ``extra_connectors`` addon.

        Tier bases are FREE=0 / BASIC=3 / PRO=10 / PROMAX=50 (Spec 2026-06-02,
        #1551). Admins can grant extra seats per workspace via the
        ``extra_connectors`` addon, which ``AddonCalculatorService`` accumulates
        into ``addon_connector_bonus`` (mirrors ``effective_max_members`` /
        sleep contexts). It is the *second* gate on connector creation, after
        the ``connectors`` feature flag (XL-only, #1551): on BASIC / PRO the
        positive base is serve-only — it keeps connectors that already exist
        listed and dispatched, and an addon there cannot unlock creation.
        """
        return _zero_floor(self._plan_tier.max_connectors, self.addon_connector_bonus)

    @property
    def effective_sleep_enabled_contexts_limit(self) -> int:
        """Sleep-enabled contexts cap: plan tier base + addon (Issue #560).

        FREE/BASIC are ``0 + 0 = 0`` — sleep_mode cannot be set to anything
        other than ``skip`` for these tiers. PRO is ``3 + N`` where N comes
        from the ``extra_sleep_contexts`` addon, sold per-unit and accumulated
        into ``addon_sleep_contexts_bonus`` by ``AddonCalculatorService``.

        Defense-in-depth: when the plan tier base is ``0`` (FREE/BASIC), we
        return ``0`` unconditionally — addon rows on a zero-base tier would
        otherwise let a misconfigured Stripe SKU or a manual ``WorkspaceAddon``
        INSERT bypass the tier gate. The rule "zero-base tiers do not stack
        addons" is encoded in the data (``sleep_enabled_contexts_limit == 0``)
        rather than by hard-coding plan names so a future paid tier with
        ``sleep_enabled_contexts_limit > 0`` automatically gets addon stacking.

        Now routed through ``_zero_floor`` to share the rule with every other
        ``effective_*_limit`` property (#569).
        """
        return _zero_floor(
            self._plan_tier.sleep_enabled_contexts_limit,
            self.addon_sleep_contexts_bonus,
        )

    @property
    def effective_embedding_daily_cap_usd(self) -> Decimal | None:
        """Daily embedding spend cap (USD, BYOK-only): override or tier default.

        Resolution order (#709):

        1. If ``Workspace.embedding_daily_cap_usd`` is set (admin override),
           use that value verbatim.
        2. Else if ``PlanTier.embedding_daily_cap_usd`` is set, use that.
        3. Else return ``None`` — no cap configured, pass-through.

        Unlike addon quotas, this is an **override** not an addition: an
        admin lowering the cap for a single workspace REPLACES the tier
        default rather than stacking with it. ``None`` means "uncapped" —
        distinct from ``0`` which would mean "no embedding spend allowed"
        and is rejected at the ``CHECK (... >= 0)`` constraint anyway only
        when the value is explicitly written (NULL bypasses the check).
        """
        # The Workspace column is ``Mapped[Decimal | None]`` (NUMERIC(10,6)),
        # so the override value is already Decimal — no str round-trip.
        # The PlanTier field is ``float | None``, so the tier-default branch
        # uses ``Decimal(str(...))`` to avoid float-repr precision loss.
        if self.embedding_daily_cap_usd is not None:
            return self.embedding_daily_cap_usd
        tier_cap = self._plan_tier.embedding_daily_cap_usd
        return Decimal(str(tier_cap)) if tier_cap is not None else None

    @property
    def effective_embedding_monthly_cap_usd(self) -> Decimal | None:
        """Monthly embedding spend cap (USD, BYOK-only): override or tier default.

        Same resolution order and semantics as
        ``effective_embedding_daily_cap_usd`` — workspace override beats
        tier default; ``None`` means uncapped. (#709)
        """
        if self.embedding_monthly_cap_usd is not None:
            return self.embedding_monthly_cap_usd
        tier_cap = self._plan_tier.embedding_monthly_cap_usd
        return Decimal(str(tier_cap)) if tier_cap is not None else None

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Constraints
    __table_args__ = (
        CheckConstraint("plan_name IN ('free', 'basic', 'pro', 'promax')", name="valid_plan_name"),
        # #1095: CHECK derived from ``ENTITLEMENT_SOURCES`` (single quotes),
        # byte-identical to the alembic migration literal.
        CheckConstraint(
            f"entitlement_source IN ({', '.join(repr(s) for s in ENTITLEMENT_SOURCES)})",
            name="valid_entitlement_source",
        ),
        # Issue #1470: keep the ORM CHECK in lockstep with alembic e76_1470 so
        # ``Base.metadata.create_all()``-built schemas (used by some tests)
        # reject a negative referral bonus too. Mirrors the
        # ``workspace_slot_bonus_nonneg`` precedent; tests/test_schema_drift.py
        # verifies the SQL text matches the migration's ADD CONSTRAINT.
        CheckConstraint("referral_memory_bonus >= 0", name="referral_memory_bonus_nonneg"),
        # #3260: kept in lockstep with alembic f91_3260_daily_limit_resets.
        CheckConstraint("daily_limit_reset_extra >= 0", name="daily_limit_reset_extra_nonneg"),
        # #1969: the capacity-purge sweep reads stamped rows only; kept in
        # lockstep with alembic e96_1969_ws_cap_locked_since.
        Index(
            "ix_workspaces_capacity_locked_since",
            "capacity_locked_since",
            postgresql_where=text("capacity_locked_since IS NOT NULL"),
        ),
        # #3378: the CHECK and the index are kept in lockstep with alembic
        # f99_3378_workspace_kind. An id of the form HOST_PROFILES accepts,
        # never its reserved ``default`` (NULL is the standard kind); one live
        # workspace per owner and profile. ``~`` is PostgreSQL's; tests that
        # create this table on SQLite get it without the CHECK.
        CheckConstraint(
            "host_profile_id IS NULL OR (host_profile_id ~ '^[a-z0-9][a-z0-9._-]{0,63}$' "
            "AND host_profile_id <> 'default')",
            name="valid_workspace_host_profile_id",
        ).ddl_if(dialect="postgresql"),
        Index(
            "ux_workspaces_owner_host_profile",
            "owner_user_id",
            "host_profile_id",
            unique=True,
            postgresql_where=text("host_profile_id IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<Workspace(id='{self.id}', name='{self.name}')>"


class WorkspaceMember(Base):
    """Workspace membership model for user-workspace relationships.

    Manages which users belong to which workspaces and their roles within
    the workspace. Users can belong to multiple workspaces.

    Issue #115 Phase B: Workspace-level Multi-tenancy
    Issue #234: Context access restriction via allowed_context_ids

    Attributes:
        id: Primary key
        workspace_id: Workspace ID (foreign key)
        user_id: User ID (OAuth2 sub claim)
        role: User's role in workspace (owner/admin/member/viewer)
        allowed_context_ids: Whitelist of accessible context IDs (member/viewer only)
        invited_by: User ID who invited this member
        invited_at: Invitation timestamp
        joined_at: When user accepted invitation
        created_at: Record creation timestamp
        updated_at: Last modification timestamp

    Roles:
        - owner: Full access, billing management, can delete workspace
        - admin: Manage members and contexts, bypass context permissions
        - member: Access assigned contexts only
        - viewer: Read-only access to the contexts it reaches

    Context Access (allowed_context_ids), see auth.workspace_roles.reaches_context:
        - NULL: Not set — a member reaches no context; a viewer reaches every
          shared context
        - []: No context access
        - [uuid, ...]: Only these contexts accessible
        - Note: owner/admin roles always have full access (field is ignored)
        - A private context stays open only to its creator (and accounts
          linked to it), whatever the list says
        - The value is kept across role changes

    Constraints:
        - (workspace_id, user_id) must be unique
        - role must be in: owner, admin, member, viewer
    """

    __tablename__ = "workspace_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role: Mapped[WorkspaceRole] = mapped_column(
        SAEnum(
            WorkspaceRole,
            native_enum=False,
            length=50,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        server_default=WorkspaceRole.MEMBER.value,
    )

    # Context access restriction (Issue #234, Migration 042)
    # NULL = not set (member: no context, viewer: every shared context),
    # [] = no access, [uuid, ...] = exactly these contexts.
    # Only applies to member/viewer roles (owner/admin always have full access)
    allowed_context_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=True, default=None
    )

    # Invitation tracking
    invited_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    invited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    joined_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )

    # Constraints
    __table_args__ = (
        Index("idx_workspace_members_org", "workspace_id"),
        Index("idx_workspace_members_user", "user_id"),
        Index("idx_workspace_members_role", "workspace_id", "role"),
        CheckConstraint(WORKSPACE_ROLE_CHECK_SQL, name="valid_workspace_member_role"),
        # #1101: a user is a member of a workspace at most once. This was always
        # assumed (check-then-insert everywhere + the docstring) but never enforced
        # at the DB level; the break-glass force-transfer ADD path made the gap
        # reachable under concurrency, so the invariant is now structural.
        UniqueConstraint("workspace_id", "user_id", name="uq_workspace_members_workspace_user"),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<WorkspaceMember(workspace_id='{self.workspace_id}', user='{self.user_id}', role='{self.role}')>"


class WorkspaceInvitation(Base):
    """Workspace invitation model for team onboarding.

    Issue #165: Team Collaboration Features - Workspace Invitation System

    Provides token-based invitation system with secure URLs, optional email
    restrictions, and configurable expiration. Allows workspace owners/admins
    to invite new members via unique invitation links.

    Attributes:
        id: Primary key
        workspace_id: Workspace ID (CASCADE delete on workspace deletion)
        token: Unique invitation token (URL-safe random string, min 20 chars)
        email: Optional email restriction (only this email can accept)
        role: Role to assign upon acceptance (owner/admin/member/viewer)
        invited_by: User ID who created the invitation
        expires_at: Expiration timestamp (NULL = never expires)
        accepted_at: Acceptance timestamp (NULL = pending)
        accepted_by: User ID who accepted
        created_at: Creation timestamp
        updated_at: Last modification timestamp

    Security:
        - Token: 32-byte URL-safe random string (cryptographically secure)
        - Email: Case-insensitive matching on acceptance
        - Expiration: Configurable (7/30/90/365 days or never)
        - Single-use: Cannot be reused after acceptance

    Invitation Flow:
        1. Owner/Admin creates invitation → token generated
        2. Invitation URL shared: https://your-domain.com/invite/{token}
        3. User clicks link → validates token, email, expiration
        4. User accepts → WorkspaceMember created, invitation marked accepted
    """

    __tablename__ = "workspace_invitations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # #1008: the id that leaves the server; ``id`` stays internal.
    public_id: Mapped[str] = public_id_column(PublicIdPrefix.INVITATION)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("workspaces.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token: Mapped[str] = mapped_column(String(100), nullable=False, unique=True, index=True)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    role: Mapped[WorkspaceRole] = mapped_column(
        SAEnum(
            WorkspaceRole,
            native_enum=False,
            length=50,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        server_default=WorkspaceRole.MEMBER.value,
    )
    invited_by: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    accepted_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Migration 042: Context access selection on invitation
    allowed_context_ids: Mapped[list[uuid.UUID] | None] = mapped_column(
        ARRAY(UUID(as_uuid=True)), nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )

    # Constraints
    __table_args__ = (
        CheckConstraint(WORKSPACE_ROLE_CHECK_SQL, name="valid_invitation_role"),
        CheckConstraint("length(token) >= 20", name="valid_invitation_token"),
    )

    @classmethod
    def addressed_to(cls, email: str) -> ColumnElement[bool]:
        """SQL predicate: the invitation is addressed to ``email``.

        Invitation emails are stored as typed and matched case-insensitively.
        An invitation without an email (link-only) never matches.

        Args:
            email: The address to match, in any casing.

        Returns:
            A boolean SQL expression for use in ``where()``.
        """
        return func.lower(cls.email) == email.lower()

    def is_expired(self) -> bool:
        """Check if invitation is expired.

        Returns:
            True if invitation has expired, False otherwise.
            Never-expiring invitations (expires_at=NULL) return False.
        """
        if self.expires_at is None:
            return False

        return utcnow() > self.expires_at

    def is_accepted(self) -> bool:
        """Check if invitation has been accepted.

        Returns:
            True if invitation has been accepted (accepted_at is set), False otherwise.
        """
        return self.accepted_at is not None

    def __repr__(self) -> str:
        """String representation."""
        status = (
            "accepted" if self.is_accepted() else ("expired" if self.is_expired() else "pending")
        )
        return f"<WorkspaceInvitation(id={self.id}, workspace='{self.workspace_id}', status='{status}')>"


class ContextMember(Base):
    """Context membership model for user-context access control.

    Manages which users have access to which contexts and their permissions.
    Workspace owners and admins automatically have access to all contexts
    (bypassing this table).

    Issue #115 Phase B: Workspace-level Multi-tenancy
    Issue #160: Renamed from ProjectMember to ContextMember

    Attributes:
        id: Primary key
        context_id: Context ID (foreign key)
        user_id: User ID (OAuth2 sub claim)
        role: User's role in context (owner/editor/viewer)
        invited_by: User ID who added this member
        invited_at: When member was added
        created_at: Record creation timestamp
        updated_at: Last modification timestamp

    Roles:
        - owner: Full context access, can manage settings and delete
        - editor: Read/write memories
        - viewer: Read-only access

    Constraints:
        - (context_id, user_id) must be unique
        - role must be in: owner, editor, viewer
    """

    __tablename__ = "context_members"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    context_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("contexts.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user_id: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    role: Mapped[ContextRole] = mapped_column(
        SAEnum(
            ContextRole,
            native_enum=False,
            length=50,
            values_callable=lambda enum: [e.value for e in enum],
        ),
        nullable=False,
        server_default=ContextRole.EDITOR.value,
    )

    # Invitation tracking
    invited_by: Mapped[str | None] = mapped_column(String(255), nullable=True)
    invited_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )

    # Constraints
    __table_args__ = (
        Index("idx_context_members_context", "context_id"),
        Index("idx_context_members_user", "user_id"),
        CheckConstraint(CONTEXT_ROLE_CHECK_SQL, name="valid_context_member_role"),
        # #2639: documented above but only enforced since migration f22. The
        # add route checks then inserts, so two concurrent adds of one user
        # could both insert; the second now fails at commit.
        UniqueConstraint("context_id", "user_id", name=CONTEXT_MEMBERS_CONTEXT_USER_UNIQUE),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<ContextMember(context_id='{self.context_id}', user='{self.user_id}', role='{self.role}')>"


# ============================================================================
# Plan Change Audit Model (Issue #149)
# ============================================================================


class PlanChange(Base):
    """Plan change audit log.

    Issue #149: Track workspace plan tier changes for audit purposes.

    Attributes:
        id: Primary key
        workspace_id: Workspace that was changed
        old_plan: Previous plan tier name
        new_plan: New plan tier name
        changed_by: User ID (admin) who made the change
        changed_at: Timestamp of the change
        reason: Optional reason for the change
        old_*: Previous quota limits (for audit)
        new_*: New quota limits (for audit)
    """

    __tablename__ = "plan_changes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    workspace_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("workspaces.id", ondelete="CASCADE"), nullable=False
    )
    old_plan: Mapped[str | None] = mapped_column(String(20), nullable=True)
    new_plan: Mapped[str] = mapped_column(String(20), nullable=False)
    changed_by: Mapped[str] = mapped_column(String(255), nullable=False)
    changed_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)

    # Old limits (for audit)
    old_memory_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    old_daily_api_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    old_weekly_api_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # New limits (for audit)
    new_memory_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_daily_api_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)
    new_weekly_api_limit: Mapped[int | None] = mapped_column(Integer, nullable=True)

    # #3114: a change of ``Workspace.eligible_on_grant`` (plan unchanged);
    # NULL on a plan change row.
    old_eligible_on_grant: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    new_eligible_on_grant: Mapped[bool | None] = mapped_column(Boolean, nullable=True)

    __table_args__ = (
        Index("idx_plan_changes_workspace", "workspace_id"),
        Index("idx_plan_changes_date", "changed_at", postgresql_ops={"changed_at": "DESC"}),
        Index("idx_plan_changes_changed_by", "changed_by"),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<PlanChange(workspace_id='{self.workspace_id}', {self.old_plan} -> {self.new_plan}, by='{self.changed_by}')>"


# ============================================================================
# MCP Tool Descriptions (Issue #160 - i18n support)
# ============================================================================


class MCPToolDescription(Base):
    """MCP Tool description model with i18n support.

    Stores localized descriptions for MCP tools (remember, recall, forget,
    reference, explore, get_context_info). Admins can edit descriptions
    via the Web UI.

    Issue #160: MCP Tool i18n Support

    Attributes:
        id: Primary key
        tool_name: Tool name (remember, recall, etc.)
        locale: Locale code (en, ja, etc.)
        description: Tool description in the specified locale
        created_at: Creation timestamp
        updated_at: Last modification timestamp

    Constraints:
        - (tool_name, locale) must be unique
    """

    __tablename__ = "mcp_tool_descriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    tool_name: Mapped[str] = mapped_column(String(50), nullable=False, index=True)
    locale: Mapped[str] = mapped_column(String(10), nullable=False, server_default="en")
    description: Mapped[str] = mapped_column(Text, nullable=False)

    # Timestamps
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now()
    )

    # Constraints
    __table_args__ = (
        Index("idx_mcp_tool_descriptions_tool_locale", "tool_name", "locale", unique=True),
    )

    def __repr__(self) -> str:
        """String representation."""
        return f"<MCPToolDescription(tool='{self.tool_name}', locale='{self.locale}')>"


# Force-transfer dual-control lifecycle statuses (#1113).
FORCE_TRANSFER_STATUS_PENDING = "pending"
FORCE_TRANSFER_STATUS_APPROVED = "approved"
FORCE_TRANSFER_STATUS_CANCELLED = "cancelled"
FORCE_TRANSFER_STATUS_SUPERSEDED = "superseded"


class WorkspaceOwnershipForceTransferRequest(Base):
    """Pending dual-control approval for a break-glass ownership force-transfer (#1113).

    When ``require_dual_control_force_transfer`` is enabled, a break-glass
    force-transfer (#1101) does NOT commit immediately: the initiating system
    admin creates a ``pending`` request here, and a *second, distinct* system
    admin must approve it before the transfer applies. The mandatory #1101
    ``AuditLog`` row written at approval records BOTH identities. With the default
    config the immediate single-control behavior is unchanged and this table is
    unused.

    ``ownership_epoch_at_initiation`` snapshots the workspace's epoch when the
    request was filed. Approval re-reads the epoch under the workspace row lock
    and refuses if it changed (a concurrent voluntary transfer / erasure /
    another force-transfer moved ownership), so the second approver always
    approves the *current* reality rather than a stale snapshot — closing a
    confused-deputy gap.

    A partial-unique index forbids more than one ``pending`` request per
    workspace; a fresh ``initiate`` supersedes any existing pending one (marks it
    ``superseded``), which doubles as the unblock path for an abandoned request.

    Attributes:
        id: Primary key (UUID).
        workspace_id: Workspace whose ownership the request would seize.
        target_user_id: User to be installed as owner on approval.
        reason: Required justification (audited at approval).
        ownership_epoch_at_initiation: Workspace epoch snapshot for staleness check.
        initiated_by_user_id / initiated_by_email: The first admin (initiator).
        status: pending | approved | cancelled | superseded.
        decided_by_user_id / decided_by_email / decided_at: The deciding admin
            (approver or canceller); NULL while pending.
        created_at: Filing timestamp.
    """

    __tablename__ = "workspace_ownership_force_transfer_requests"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=func.gen_random_uuid()
    )
    workspace_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    target_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    ownership_epoch_at_initiation: Mapped[int] = mapped_column(Integer, nullable=False)

    # Initiator (first admin)
    initiated_by_user_id: Mapped[str] = mapped_column(String(255), nullable=False)
    initiated_by_email: Mapped[str] = mapped_column(String(255), nullable=False)

    # Lifecycle: pending -> approved | cancelled | superseded
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, server_default=FORCE_TRANSFER_STATUS_PENDING
    )

    # Decider (approver or canceller) — NULL while pending
    decided_by_user_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_by_email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    # Indexes are declared explicitly (not via column-level ``index=True``) so the
    # names match the alembic migration e48 verbatim — column-level index=True
    # would auto-generate the long NAMING_CONVENTION names (db/base.py), drifting
    # from the migration's hand-coded names and causing autogenerate churn (#613).
    __table_args__ = (
        Index("ix_force_transfer_request_workspace_id", "workspace_id"),
        Index("ix_force_transfer_request_created_at", "created_at"),
        # At most one PENDING request per workspace (the supersede/unblock invariant).
        Index(
            "uq_force_transfer_request_one_pending_per_workspace",
            "workspace_id",
            unique=True,
            postgresql_where=text("status = 'pending'"),
        ),
    )

    def __repr__(self) -> str:
        """String representation."""
        return (
            "<WorkspaceOwnershipForceTransferRequest("
            f"id={self.id}, workspace_id={self.workspace_id}, status='{self.status}')>"
        )
