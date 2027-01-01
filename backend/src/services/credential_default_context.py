"""The default context bound to a credential (#2129): reads and writes.

A user API key (``api_keys.default_context_id``) and an OAuth grant
(``oauth_grant_settings``) can name the context an MCP call without
``context_id`` runs in. The MCP side only reads the stored id
(``mcp_server.tools._default_context``); this module serves the places that
set it — key management, the consent page and the connected-apps routes.

A default is a preference, not a grant. Setting one checks that the user can
read the context now (the same read chokepoint the MCP read tools use, so a
deny is the uniform "not found"); every call made under it is authorized
again by the tool's own resolver, so a context the user loses later only
makes the defaulted calls fail ``context_not_found``.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.deployment_clients import is_deployment_system_row
from auth.host_profile import stored_profile
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import (
    APIKey,
    Context,
    OAuth2Client,
    OAuth2Token,
    OAuthGrantSetting,
    Workspace,
    WorkspaceMember,
)
from services.capacity_lock import CapacityPolicy
from services.memory_source import ClientSource, own_oauth_client_sources
from utils.datetime import utcnow
from utils.logger import get_logger

logger = get_logger(__name__)

# The consent page lists at most this many contexts (name only).
CONSENT_CONTEXT_CAP = 200


async def readable_context(
    db: AsyncSession,
    *,
    user_id: str,
    context_id: UUID,
    key_workspace_id: UUID | None = None,
) -> Context | None:
    """The context if ``user_id`` can read it as viewer now, else ``None``.

    Read through ``resolve_context_for_workspace_read`` (capacity ALLOWED:
    naming a context reads no memory). Every deny — unknown, deleted, other
    workspace, outside ``key_workspace_id``, private non-creator, whitelist
    miss, no seat, a slot-suspended workspace (#2918) — is ``None``, with
    nothing that tells them apart.

    Args:
        db: The request's session.
        user_id: The credential's owner.
        context_id: The context to check.
        key_workspace_id: The workspace a workspace-scoped key is confined
            to; ``None`` for a global key, a session or an OAuth grant.

    Returns:
        The ``Context`` row, or ``None`` when the user cannot read it.
    """
    from services.permission_service import PermissionService
    from utils.exceptions import (
        AuthorizationError,
        FeatureNotAvailableError,
        NotFoundException,
        WorkspaceSlotSuspendedError,
    )

    try:
        return await PermissionService(db).resolve_context_for_workspace_read(
            user_id=user_id,
            context_id=context_id,
            required_role="viewer",
            key_workspace_id=key_workspace_id,
            capacity=CapacityPolicy.ALLOWED,
        )
    except (
        NotFoundException,
        FeatureNotAvailableError,
        AuthorizationError,
        WorkspaceSlotSuspendedError,
    ):
        logger.debug("credential_default_context_unreadable")
        return None


async def readable_context_name(
    db: AsyncSession,
    *,
    user_id: str,
    context_id: UUID | None,
    key_workspace_id: UUID | None = None,
) -> str | None:
    """The context's name when it is set and readable, else ``None``."""
    if context_id is None:
        return None
    context = await readable_context(
        db, user_id=user_id, context_id=context_id, key_workspace_id=key_workspace_id
    )
    return context.name if context is not None else None


async def default_context_names(
    db: AsyncSession, *, user_id: str, keys: Sequence[APIKey]
) -> dict[int, str | None]:
    """``{key.id: name}`` for the keys with a default context (#2129).

    Each name is read through the read resolver as ``user_id`` in the key's
    own workspace scope, so a default that user can no longer read shows no
    name. One read per distinct ``(context, key workspace)`` pair. Shared by
    ``GET /config/api-keys`` and the member credentials list (#2188).
    """
    seen: dict[tuple[UUID, UUID | None], str | None] = {}
    names: dict[int, str | None] = {}
    for key in keys:
        if key.default_context_id is None:
            continue
        pair = (key.default_context_id, key.workspace_id)
        if pair not in seen:
            seen[pair] = await readable_context_name(
                db, user_id=user_id, context_id=pair[0], key_workspace_id=pair[1]
            )
        names[key.id] = seen[pair]
    return names


@dataclass(frozen=True)
class ContextOption:
    """One entry of the consent page's default-context picker."""

    context_id: UUID
    name: str
    workspace_name: str
    workspace_id: UUID


async def readable_context_options(
    db: AsyncSession, *, user_id: str, limit: int = CONSENT_CONTEXT_CAP
) -> list[ContextOption]:
    """The contexts ``user_id`` can read, across the workspaces they belong to.

    One membership query, then the permission-scoped listing per workspace
    (``PermissionService.get_accessible_contexts`` — the rules
    ``list_contexts`` applies: privacy, whitelists, seats). A workspace the
    user cannot list (no seat) contributes nothing. Ordered by workspace
    name, then context name; capped at ``limit``.
    """
    from services.permission_service import PermissionService
    from utils.exceptions import (
        AuthorizationError,
        FeatureNotAvailableError,
        NotFoundException,
        WorkspaceSlotSuspendedError,
    )

    rows = (
        await db.execute(
            select(Workspace.id, Workspace.name)
            .join(WorkspaceMember, WorkspaceMember.workspace_id == Workspace.id)
            .where(WorkspaceMember.user_id == user_id)
            .order_by(Workspace.name, Workspace.id)
        )
    ).all()
    permissions = PermissionService(db)
    options: list[ContextOption] = []
    for workspace_id, workspace_name in rows:
        try:
            contexts = await permissions.get_accessible_contexts(user_id, workspace_id)
        except (
            AuthorizationError,
            FeatureNotAvailableError,
            NotFoundException,
            # #2918: a slot-suspended workspace offers no default context.
            WorkspaceSlotSuspendedError,
        ):
            continue
        for context in sorted(contexts, key=lambda c: (c.name or "").lower()):
            options.append(ContextOption(context.id, context.name, workspace_name, workspace_id))
            if len(options) >= limit:
                return options
    return options


async def grant_default_context_id(
    db: AsyncSession, *, user_id: str, client_id: str
) -> UUID | None:
    """The stored default of the user's grant to ``client_id`` (no read check)."""
    return (
        await db.execute(
            select(OAuthGrantSetting.default_context_id).where(
                OAuthGrantSetting.user_id == user_id,
                OAuthGrantSetting.client_id == client_id,
            )
        )
    ).scalar_one_or_none()


async def set_grant_default_context(
    db: AsyncSession, *, user_id: str, client_id: str, context_id: UUID | None
) -> None:
    """Store the grant's default (``None`` clears it). Does not commit.

    Clearing without a row writes nothing; setting creates the row when
    there is none. The caller has checked the context is readable.
    """
    row = await db.get(OAuthGrantSetting, (user_id, client_id))
    if row is None:
        if context_id is None:
            return
        db.add(
            OAuthGrantSetting(
                user_id=user_id,
                client_id=client_id,
                default_context_id=context_id,
                updated_at=utcnow(),
            )
        )
        await db.flush()
        return
    row.default_context_id = context_id
    row.updated_at = utcnow()
    await db.flush()


# Whether a listed grant still works (#3364); see ``list_grants``.
GrantState = Literal["active", "reconnect_required", "settings_only"]

# Where a listed client's name comes from (#3381); see ``list_grants``.
ClientNameSource = Literal["deployment", "self_declared"]


def _client_name_source(client: Any) -> ClientNameSource:
    """``deployment`` for a deployment-defined client's system row, else ``self_declared``.

    Only the startup sync writes a name from the operator's configuration.
    Every other name was given with the client's registration: sent by the
    client itself (dynamic registration, also from an operator-added entry,
    which allows a redirect URI and not a name) or typed by the user who
    created the client. Nothing checked it.
    """
    return "deployment" if is_deployment_system_row(client) else "self_declared"


@dataclass(frozen=True)
class GrantSummary:
    """One OAuth client the user has authorized, with its settings."""

    client_id: str
    client_name: str
    scopes: list[str]
    default_context_id: UUID | None
    last_issued_at: datetime | None
    state: GrantState
    client_name_source: ClientNameSource
    sources: list[ClientSource] = field(default_factory=list)
    sources_available: bool = True


async def client_sources_or_none(
    db: AsyncSession,
    user_id: str,
    client_ids: Collection[str],
    *,
    workspace_id: UUID | None = None,
) -> dict[str, list[ClientSource]] | None:
    """``own_oauth_client_sources``, or ``None`` when that read fails.

    The routes that disconnect an app or clear its default find the grant
    through ``list_grants`` too, and must work without the memory tables. The
    savepoint keeps the transaction usable after a failed statement.
    ``workspace_id`` limits the sources to one workspace; None is every one.
    """
    try:
        async with db.begin_nested():
            return await own_oauth_client_sources(
                db, user_id=user_id, client_ids=client_ids, workspace_id=workspace_id
            )
    except Exception as exc:
        logger.warning("oauth_grant_sources_unavailable", error_type=type(exc).__name__)
        return None


def usable_token() -> ColumnElement[bool]:
    """Whether a token row still works: ``OAuth2Token.is_expired`` and
    ``is_refresh_token_active`` as SQL, at the time of the call. ``revoked`` is
    not part of it.
    """
    return or_(
        and_(
            OAuth2Token.access_token_revoked_at.is_(None),
            OAuth2Token.issued_at + func.make_interval(0, 0, 0, 0, 0, 0, OAuth2Token.expires_in)
            >= utcnow(),
        ),
        and_(
            OAuth2Token.refresh_token.is_not(None),
            OAuth2Token.refresh_token != "",
            OAuth2Token.refresh_token_revoked_at.is_(None),
        ),
    )


async def list_grants(
    db: AsyncSession, *, user_id: str, client_id: str | None = None
) -> list[GrantSummary]:
    """The user's OAuth grants on the default host profile: clients with a live
    token, plus settings rows.

    Tokens of an additional host profile are not counted; they are listed per
    connection (``services.oauth_connections``, #3414). A settings row belongs
    to the default profile.

    A live token is not ``revoked``, and either its access token is not
    revoked or it carries a refresh token that is not (refresh rotation and
    RFC 7009 revocation set the per-token ``*_revoked_at`` stamps, not
    ``revoked``). A live token is usable when that access token has not
    expired or that refresh token exists (a refresh token has no time limit).
    ``state`` (#3364) is

    - ``active``: the client has a usable token;
    - ``reconnect_required``: it has live tokens and none is usable;
    - ``settings_only``: it has a settings row and no live token. It is
      listed so that its default can still be cleared.

    ``scopes`` is the union of the usable tokens' scopes; ``last_issued_at``
    the newest issuance of a live token, usable or not. It is not the time
    the app last made a request. ``sources`` (#3365) are the references the
    user's own memories from the app carry, per workspace; empty when there is
    none; when that read failed they are empty too and ``sources_available``
    is False. ``client_name_source`` (#3381) is ``deployment`` when the client
    row is a deployment-defined client's system row, whose name comes from the
    operator's configuration, else ``self_declared``. Newest first.
    ``client_id`` narrows the answer to that one client.
    """
    live_filter = [
        OAuth2Token.user_id == user_id,
        OAuth2Token.host_profile.is_not_distinct_from(stored_profile(DEFAULT_PROFILE_ID)),
        OAuth2Token.revoked.is_(False),
        or_(
            OAuth2Token.access_token_revoked_at.is_(None),
            and_(
                OAuth2Token.refresh_token.is_not(None),
                OAuth2Token.refresh_token_revoked_at.is_(None),
            ),
        ),
    ]
    settings_filter = [OAuthGrantSetting.user_id == user_id]
    if client_id is not None:
        live_filter.append(OAuth2Token.client_id == client_id)
        settings_filter.append(OAuthGrantSetting.client_id == client_id)
    # Not part of the WHERE clause: a grant that needs reconnecting is listed.
    usable = usable_token()
    live = (
        await db.execute(
            select(
                OAuth2Token.client_id,
                func.max(OAuth2Token.issued_at),
                func.array_agg(func.distinct(OAuth2Token.scope)).filter(usable),
                func.bool_or(usable),
            )
            .where(*live_filter)
            .group_by(OAuth2Token.client_id)
        )
    ).all()
    settings = dict(
        (
            await db.execute(
                select(OAuthGrantSetting.client_id, OAuthGrantSetting.default_context_id).where(
                    *settings_filter
                )
            )
        ).all()
    )
    issued: dict[str, tuple[datetime | None, list[str], GrantState]] = {}
    for granted_client, last_issued_at, scope_values, any_usable in live:
        scopes = sorted({s for value in scope_values or [] if value for s in value.split()})
        state: GrantState = "active" if any_usable else "reconnect_required"
        issued[granted_client] = (last_issued_at, scopes, state)
    no_live_token: tuple[None, list[str], GrantState] = (None, [], "settings_only")
    client_ids = set(issued) | set(settings)
    if not client_ids:
        return []
    clients = {
        row.client_id: row
        for row in (
            await db.execute(
                select(
                    OAuth2Client.client_id,
                    OAuth2Client.client_name,
                    OAuth2Client.provider,
                    OAuth2Client.owner_id,
                    OAuth2Client.workspace_id,
                ).where(OAuth2Client.client_id.in_(client_ids))
            )
        ).all()
    }
    sources = await client_sources_or_none(db, user_id, clients.keys())
    grants = []
    for cid, client in clients.items():
        last_issued_at, scopes, state = issued.get(cid, no_live_token)
        grants.append(
            GrantSummary(
                client_id=cid,
                client_name=client.client_name,
                scopes=scopes,
                default_context_id=settings.get(cid),
                last_issued_at=last_issued_at,
                state=state,
                client_name_source=_client_name_source(client),
                sources=sources.get(cid, []) if sources is not None else [],
                sources_available=sources is not None,
            )
        )
    # Newest issuance first; grants without a live token last, by client id.
    grants.sort(key=lambda g: g.client_id)
    grants.sort(key=lambda g: (g.last_issued_at is not None, g.last_issued_at or 0), reverse=True)
    return grants
