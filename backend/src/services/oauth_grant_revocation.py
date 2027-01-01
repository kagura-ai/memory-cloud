"""Revoke every OAuth2 / MCP grant of an account, in the one lock order.

Three flows end a user's OAuth grants at once — a password reset (#1738, by
emailed link or by the operator CLI, #1866), the set-up of a first password
and account erasure — and three flows write new ones while a user is signed
in: the ``/authorize`` consent (``save_authorization_code``), the device-flow
approval (``device_confirm``) and the refresh grant. They all meet on the
owner's ``users`` row, so the order below is the one every one of them
follows (#1770):

    users → oauth_authorization_codes → oauth_device_codes → oauth_tokens → oidc_grants

- The revoker takes ``users FOR UPDATE`` first, then touches the grant
  tables in that order.
- A grant writer takes ``users FOR KEY SHARE`` (conflicts with FOR UPDATE
  and nothing else) before it locks or writes any grant row, and only
  then re-checks the browser session it is acting for. A reset deletes the
  sessions before it commits, so a writer that waited on the user lock
  finds no session and writes nothing; a writer that got there first
  commits before the reset's statements run, which then cover its grant.
  A set-up does the same and keeps the session it is completed in; a
  consent that session writes afterwards is a new grant.
- The code and device-code exchanges lock their own grant row and never
  the user, so they cannot form a cycle with any of the above. That holds
  because ``oauth_authorization_codes``, ``oauth_device_codes`` and
  ``oauth_tokens`` have no foreign key to ``users``: an INSERT into them
  takes no implicit KEY SHARE on the user row. Adding such a key would put
  the exchanges into this order too — give them the user lock first.

One grant of an additional host profile is ended by its id in the same order,
without the device codes: such a profile offers no device grant
(:func:`grant_end_statements`, #3410). A caller that holds the owner's
``FOR KEY SHARE`` ends its transaction first and starts another one for it: two
requests that both hold the share would wait for each other's ``FOR UPDATE``.

Nothing here commits: the caller owns the transaction.

The isolated OIDC provider also takes the user lock before its grant/code/token
locks. Revoking its family refuses pending codes and every access/refresh pair;
erasure deletes that family and cascades the children (#2781).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Result, delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.sql.expression import Executable

from auth.host_profile import stored_profile
from config.host_profiles import DEFAULT_PROFILE_ID
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthGrantSetting,
    User,
)
from models.oidc import OIDCGrant
from utils.datetime import utcnow


@dataclass(frozen=True)
class RevokedGrants:
    """What one revocation removed or revoked, per table."""

    authorization_codes: int
    device_codes: int
    tokens: int
    identity_grants: int = 0


def grant_revocation_statements(
    user_id: str, *, delete_tokens: bool = False
) -> Iterator[Executable]:
    """Yield the revocation's statements in the one lock order.

    ``users FOR UPDATE``, then the DELETE of the pending authorization codes,
    the DELETE of the pending device codes and last the token statement (an
    UPDATE that revokes, or a DELETE with ``delete_tokens=True``). The async
    service and the synchronous operator CLI both execute exactly this
    sequence, so the order cannot drift between them. Covers the rows of every
    host profile.

    Lazy on purpose: execute each statement before asking for the next. The
    token UPDATE takes its revocation time when it is built, i.e. after the
    DELETEs returned — which may have waited for an exchange in flight.
    """
    yield select(User.user_id).where(User.user_id == user_id).with_for_update()
    yield delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.user_id == user_id)
    yield delete(OAuth2DeviceCode).where(OAuth2DeviceCode.user_id == user_id)
    if delete_tokens:
        yield delete(OAuth2Token).where(OAuth2Token.user_id == user_id)
        yield delete(OIDCGrant).where(OIDCGrant.user_id == user_id)
        return
    now = utcnow()
    yield (
        update(OAuth2Token)
        .where(
            OAuth2Token.user_id == user_id,
            or_(
                OAuth2Token.access_token_revoked_at.is_(None),
                OAuth2Token.refresh_token_revoked_at.is_(None),
            ),
        )
        .values(
            revoked=True,
            access_token_revoked_at=func.coalesce(OAuth2Token.access_token_revoked_at, now),
            refresh_token_revoked_at=func.coalesce(OAuth2Token.refresh_token_revoked_at, now),
        )
    )
    # Identity writers also lock users first, then the identity grant and its
    # code/token. Updating the family invalidates both pending and issued
    # credentials atomically with the reset. Erasure cascades its children.
    yield (
        update(OIDCGrant)
        .where(OIDCGrant.user_id == user_id, OIDCGrant.revoked_at.is_(None))
        .values(revoked_at=utcnow())
    )


async def revoke_oauth_grants(
    db: AsyncSession, user_id: str, *, delete_tokens: bool = False
) -> RevokedGrants:
    """Lock the owner, drop the pending codes, revoke (or delete) the tokens.

    Runs inside the caller's transaction and locks the ``users`` row
    ``FOR UPDATE`` (a no-op for a caller that already holds it) so grant
    writers serialize on it. Pending authorization and device codes are
    deleted: an exchange that starts later finds no code, and one already
    under way holds its code row until it has stored its token, so the
    DELETE waits for it and the token statement below — a later statement
    with a fresh snapshot — then covers that token too. A reset or a set-up
    revokes the tokens and keeps the rows (timestamps already set on a
    rotated or revoked pair are preserved, so the history survives); an erasure passes
    ``delete_tokens=True`` and the rows go in the same lock order.

    Returns:
        The rows deleted (codes) and revoked or deleted (tokens), per table.
    """
    results = [
        await db.execute(statement)
        for statement in grant_revocation_statements(user_id, delete_tokens=delete_tokens)
    ]
    return _revoked(results)


def revoke_oauth_grants_sync(
    db: Session, user_id: str, *, delete_tokens: bool = False
) -> RevokedGrants:
    """``revoke_oauth_grants`` for a synchronous session (the operator CLI).

    Same statements, same order, same transaction rules: nothing commits here.

    Returns:
        The rows deleted (codes) and revoked or deleted (tokens), per table.
    """
    results = [
        db.execute(statement)
        for statement in grant_revocation_statements(user_id, delete_tokens=delete_tokens)
    ]
    return _revoked(results)


def _revoked(results: Sequence[Result[Any]]) -> RevokedGrants:
    _lock, codes, devices, tokens, identity = results
    return RevokedGrants(
        authorization_codes=_rowcount(codes),
        device_codes=_rowcount(devices),
        tokens=_rowcount(tokens),
        identity_grants=_rowcount(identity),
    )


def _rowcount(result: object) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


def grant_end_statements(
    user_id: str, *, host_profile: str, grant_id: uuid.UUID | None
) -> Iterator[Executable]:
    """Yield the statements that end one grant of an additional host profile (#3410).

    ``users FOR UPDATE``, then the DELETE of the grant's pending authorization
    code, then the UPDATE that revokes its tokens. The grant is named by the
    account, the host profile and the grant id; the account's other grants,
    also those of the same client, are not touched. As in
    :func:`grant_revocation_statements` a pair that has both stamps is left as
    it is, so the UPDATE counts the rows that were still usable in some way:
    zero for an unknown, a foreign or an already ended grant.

    Lazy for the same reason: execute each statement before asking for the
    next.

    Raises:
        ValueError: On the first ``next()``, before a statement: ``grant_id``
            is None, which names no single grant, or ``host_profile`` is the
            default profile, where a grant can also hold a device code that
            these statements do not cover.
    """
    stored = stored_profile(host_profile)
    if stored is None or grant_id is None:
        raise ValueError("A grant is ended by its id on an additional host profile")
    yield select(User.user_id).where(User.user_id == user_id).with_for_update()
    # No synchronization with the session: a caller may have a row loaded, and
    # it reads none of them afterwards.
    yield (
        delete(OAuth2AuthorizationCode)
        .where(
            OAuth2AuthorizationCode.user_id == user_id,
            OAuth2AuthorizationCode.host_profile == stored,
            OAuth2AuthorizationCode.grant_id == grant_id,
        )
        .execution_options(synchronize_session=False)
    )
    now = utcnow()
    yield (
        update(OAuth2Token)
        .where(
            OAuth2Token.user_id == user_id,
            OAuth2Token.host_profile == stored,
            OAuth2Token.grant_id == grant_id,
            or_(
                OAuth2Token.access_token_revoked_at.is_(None),
                OAuth2Token.refresh_token_revoked_at.is_(None),
            ),
        )
        .values(
            revoked=True,
            access_token_revoked_at=func.coalesce(OAuth2Token.access_token_revoked_at, now),
            refresh_token_revoked_at=func.coalesce(OAuth2Token.refresh_token_revoked_at, now),
        )
        .execution_options(synchronize_session=False)
    )


async def revoke_grant(
    db: AsyncSession, user_id: str, *, host_profile: str, grant_id: uuid.UUID
) -> int:
    """End one grant of an additional host profile (:func:`grant_end_statements`).

    Runs in the caller's transaction; nothing commits here and no lock timeout
    is set.

    Returns:
        The token rows revoked: zero when the account has no such grant on the
        profile or it was already ended.
    """
    tokens = 0
    for statement in grant_end_statements(user_id, host_profile=host_profile, grant_id=grant_id):
        tokens = _rowcount(await db.execute(statement))
    return tokens


def revoke_grant_sync(db: Session, user_id: str, *, host_profile: str, grant_id: uuid.UUID) -> int:
    """``revoke_grant`` for a synchronous session (the authorization server).

    Same statements, same order, same transaction rules: nothing commits here.

    Returns:
        The token rows revoked, as in :func:`revoke_grant`.
    """
    tokens = 0
    for statement in grant_end_statements(user_id, host_profile=host_profile, grant_id=grant_id):
        tokens = _rowcount(db.execute(statement))
    return tokens


def grant_revoked_since_sync(
    db: Session, *, user_id: str, client_id: str, row_profile: str | None, since: datetime
) -> bool:
    """Whether a connection of the account to the client was revoked at ``since`` or later.

    For an approval on an additional host profile (#3413): the page it answers
    was opened at ``since``. A revocation is ``revoked`` with a stamp; a rotation
    leaves ``revoked`` false and does not count. Both stamps are read, because a
    revocation keeps the older one of a pair that was half ended.

    One SELECT without a lock. The caller holds the owner's row, so a revocation
    it waited for is seen.

    Args:
        db: The session of the approval.
        user_id: The approving account.
        client_id: The client that is approved.
        row_profile: The profile as the rows store it.
        since: Naive UTC, whole seconds: a revocation in that second counts.

    Returns:
        True when there is such a row.
    """
    return (
        db.execute(
            select(OAuth2Token.id)
            .where(
                OAuth2Token.user_id == user_id,
                OAuth2Token.client_id == client_id,
                OAuth2Token.host_profile.is_not_distinct_from(row_profile),
                OAuth2Token.revoked.is_(True),
                or_(
                    OAuth2Token.access_token_revoked_at >= since,
                    OAuth2Token.refresh_token_revoked_at >= since,
                ),
            )
            .limit(1)
        ).first()
        is not None
    )


async def revoke_client_grants(db: AsyncSession, client_id: str) -> RevokedGrants:
    """End every grant of one OAuth app: its pending authorization and device
    codes are deleted and its issued access and refresh tokens revoked (the
    rows stay, as in a reset).

    Same lock order as :func:`revoke_oauth_grants`: the ``users`` rows of every
    account holding a code or a token of the app, ``FOR UPDATE`` in user id
    order, then the codes, the device codes and the tokens. A refresh grant
    or a consent in flight holds its user ``FOR KEY SHARE``, so the user lock
    waits for it and the token statement that follows sees what it wrote.
    Runs in the caller's transaction (nothing commits here), so it is atomic
    with whatever the caller changes on the app (its secret). Covers the rows
    of every host profile.

    Returns:
        The rows deleted (codes) and revoked (tokens), per table.
    """
    holders = (
        select(OAuth2AuthorizationCode.user_id)
        .where(OAuth2AuthorizationCode.client_id == client_id)
        .union(
            select(OAuth2DeviceCode.user_id).where(
                OAuth2DeviceCode.client_id == client_id, OAuth2DeviceCode.user_id.is_not(None)
            ),
            select(OAuth2Token.user_id).where(OAuth2Token.client_id == client_id),
        )
        .subquery()
    )
    await db.execute(
        select(User.user_id)
        .where(User.user_id.in_(select(holders.c.user_id)))
        .order_by(User.user_id)
        .with_for_update()
    )
    codes = await db.execute(
        delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.client_id == client_id)
    )
    devices = await db.execute(
        delete(OAuth2DeviceCode).where(OAuth2DeviceCode.client_id == client_id)
    )
    now = utcnow()
    tokens = await db.execute(
        update(OAuth2Token)
        .where(
            OAuth2Token.client_id == client_id,
            or_(
                OAuth2Token.access_token_revoked_at.is_(None),
                OAuth2Token.refresh_token_revoked_at.is_(None),
            ),
        )
        .values(
            revoked=True,
            access_token_revoked_at=func.coalesce(OAuth2Token.access_token_revoked_at, now),
            refresh_token_revoked_at=func.coalesce(OAuth2Token.refresh_token_revoked_at, now),
        )
    )
    return RevokedGrants(
        authorization_codes=_rowcount(codes),
        device_codes=_rowcount(devices),
        tokens=_rowcount(tokens),
    )


@dataclass(frozen=True)
class DisconnectedGrant:
    """What ending one user's grant of one app removed."""

    authorization_codes: int
    device_codes: int
    tokens: int
    grant_settings: int


async def has_pending_approval(db: AsyncSession, user_id: str, client_id: str) -> bool:
    """Whether the user approved the app on the default host profile and it has
    not collected its token yet.

    True for an unexpired authorization code of the pair (consented, not yet
    exchanged) or an unexpired device code the user approved (not yet
    polled). Neither shows in the user's grant list, which counts tokens and
    settings rows only, yet both are ended by :func:`revoke_user_client_grants`.
    """
    now = utcnow()
    default = stored_profile(DEFAULT_PROFILE_ID)
    code = (
        select(OAuth2AuthorizationCode.id)
        .where(
            OAuth2AuthorizationCode.user_id == user_id,
            OAuth2AuthorizationCode.client_id == client_id,
            OAuth2AuthorizationCode.host_profile.is_not_distinct_from(default),
            OAuth2AuthorizationCode.expires_at > now,
        )
        .exists()
    )
    device = (
        select(OAuth2DeviceCode.id)
        .where(
            OAuth2DeviceCode.user_id == user_id,
            OAuth2DeviceCode.client_id == client_id,
            OAuth2DeviceCode.host_profile.is_not_distinct_from(default),
            OAuth2DeviceCode.authorized_at.is_not(None),
            OAuth2DeviceCode.expires_at > now,
        )
        .exists()
    )
    return bool(await db.scalar(select(or_(code, device))))


async def revoke_user_client_grants(
    db: AsyncSession, user_id: str, client_id: str
) -> DisconnectedGrant:
    """End one user's grant of one OAuth app on the default host profile (the
    user's Disconnect, #3262).

    The user's pending authorization and device codes for the app, the
    access and refresh tokens it was issued for the user and the user's
    settings row for the app (its default context) are deleted. Other users'
    grants of the app and the user's grants of other apps are untouched; so
    is the app itself.

    Codes and tokens of an additional host profile stay and go on working: a
    connection there is ended by its grant id (:func:`grant_end_statements`,
    #3424). The settings row belongs to the default profile.

    The token rows are deleted rather than revoked (a reset or an
    administrator's revocation keeps them): nothing of the pair is left on the
    default profile, so a later consent to the app there counts as a new
    authorization
    (:func:`services.security_notification_service.is_new_client_authorization`)
    and its notice is sent again.

    Same lock order as :func:`revoke_oauth_grants`: ``users FOR UPDATE`` (the
    one user), then the codes, the device codes and the tokens, so a consent
    or refresh in flight for this user either lands first and is covered or
    waits and is covered by the next statement. Nothing commits here.

    Returns:
        The rows deleted, per table.
    """
    default = stored_profile(DEFAULT_PROFILE_ID)
    await db.execute(select(User.user_id).where(User.user_id == user_id).with_for_update())
    # No synchronization with the session: it cannot evaluate the comparison of
    # the profile and would fetch the keys; nothing reads a row afterwards.
    codes = await db.execute(
        delete(OAuth2AuthorizationCode)
        .where(
            OAuth2AuthorizationCode.user_id == user_id,
            OAuth2AuthorizationCode.client_id == client_id,
            OAuth2AuthorizationCode.host_profile.is_not_distinct_from(default),
        )
        .execution_options(synchronize_session=False)
    )
    devices = await db.execute(
        delete(OAuth2DeviceCode)
        .where(
            OAuth2DeviceCode.user_id == user_id,
            OAuth2DeviceCode.client_id == client_id,
            OAuth2DeviceCode.host_profile.is_not_distinct_from(default),
        )
        .execution_options(synchronize_session=False)
    )
    tokens = await db.execute(
        delete(OAuth2Token)
        .where(
            OAuth2Token.user_id == user_id,
            OAuth2Token.client_id == client_id,
            OAuth2Token.host_profile.is_not_distinct_from(default),
        )
        .execution_options(synchronize_session=False)
    )
    settings = await db.execute(
        delete(OAuthGrantSetting).where(
            OAuthGrantSetting.user_id == user_id, OAuthGrantSetting.client_id == client_id
        )
    )
    return DisconnectedGrant(
        authorization_codes=_rowcount(codes),
        device_codes=_rowcount(devices),
        tokens=_rowcount(tokens),
        grant_settings=_rowcount(settings),
    )
