"""Write the deployment-defined OAuth clients into ``oauth_clients`` (#3262).

``OAUTH_DEPLOYMENT_CLIENTS`` defines the clients; the API startup writes one
marked system row per client (provider ``deployment``, no owner, no
workspace, a placeholder instead of a secret hash) so that tokens, grant
settings and device codes, which hold a foreign key to the client, and the
joins that read its name work as for any other client. The security checks
read the settings entry, not the row (``auth.deployment_clients``).

One transaction per start, under a transaction advisory lock so that workers
and instances starting together run one after the other:

- no row: INSERT;
- a marked, ownerless, workspace-less row: UPDATE of the fields that differ,
  and no write at all when none does (``updated_at`` then stays, so users get
  no "new authorization" notice from a plain restart or a secret rotation);
- any other row with that id: :class:`DeploymentClientCollision`, the whole
  transaction rolls back and the process does not start.

Rows of clients no longer configured are left as they are; they fail every
check from then on. With nothing configured no session is opened. The host
profile of an entry is written like any other field; the row of an entry that
is no longer configured keeps the one it has.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from auth.deployment_clients import (
    DEPLOYMENT_PROVIDER,
    DEPLOYMENT_SECRET_PLACEHOLDER,
    is_deployment_system_row,
)
from auth.host_profile import stored_profile
from config.oauth_deployment_clients import (
    DEPLOYMENT_GRANT_TYPES,
    DEPLOYMENT_RESPONSE_TYPES,
    ENV_NAME,
    DeploymentClient,
)
from config.settings import get_settings
from models.auth import OAuth2Client
from utils.logger import get_logger

logger = get_logger(__name__)

_LOCK_SQL = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))").bindparams(
    key="oauth_deployment_clients:sync"
)


class DeploymentClientCollision(RuntimeError):
    """A configured client id belongs to a client the deployment does not define."""


@dataclass(frozen=True)
class DeploymentClientSync:
    """What one sync wrote: created ids, and per updated id the changed fields."""

    created: tuple[str, ...] = ()
    updated: dict[str, tuple[str, ...]] = field(default_factory=dict)


def _desired(entry: DeploymentClient) -> dict[str, Any]:
    """The row's columns for ``entry`` (no owner, no workspace, no secret; the host
    profile as the row stores it, #3406)."""
    return {
        "client_name": entry.client_name,
        "redirect_uris": list(entry.redirect_uris),
        "grant_types": list(DEPLOYMENT_GRANT_TYPES),
        "response_types": list(DEPLOYMENT_RESPONSE_TYPES),
        "scope": entry.scope,
        "token_endpoint_auth_method": entry.token_endpoint_auth_method,
        "client_secret_hash": DEPLOYMENT_SECRET_PLACEHOLDER,
        "hidden_at": None,
        "visibility_expires_at": None,
        "plaintext_secret_encrypted": None,
        "host_profile": stored_profile(entry.host_profile),
    }


def _is_system_row(row: OAuth2Client) -> bool:
    return is_deployment_system_row(row)


async def sync_deployment_clients(
    db: AsyncSession, entries: Sequence[DeploymentClient]
) -> DeploymentClientSync:
    """Create or refresh the system row of every configured client.

    Runs in the caller's transaction and does not commit.

    Raises:
        DeploymentClientCollision: A configured id is held by a client that is
            not a deployment system row (an account's client, a registered
            client, the built-in CLI client). Nothing of this run is to be
            committed then.
    """
    if not entries:
        return DeploymentClientSync()
    await db.execute(_LOCK_SQL)
    ids = [entry.client_id for entry in entries]
    rows = {
        row.client_id: row
        for row in (
            await db.execute(select(OAuth2Client).where(OAuth2Client.client_id.in_(ids)))
        ).scalars()
    }
    created: list[str] = []
    updated: dict[str, tuple[str, ...]] = {}
    for position, entry in enumerate(entries, start=1):
        desired = _desired(entry)
        row = rows.get(entry.client_id)
        if row is None:
            db.add(
                OAuth2Client(
                    client_id=entry.client_id,
                    owner_id=None,
                    workspace_id=None,
                    provider=DEPLOYMENT_PROVIDER,
                    **desired,
                )
            )
            created.append(entry.client_id)
            continue
        if not _is_system_row(row):
            raise DeploymentClientCollision(
                f"{ENV_NAME}: entry {position} (client_id {entry.client_id!r}) collides with "
                "an OAuth client stored in the database that the deployment does not define; "
                "choose another client_id"
            )
        changed = tuple(name for name, value in desired.items() if getattr(row, name) != value)
        for name in changed:
            setattr(row, name, desired[name])
        if changed:
            updated[entry.client_id] = changed
    await db.flush()
    for client_id in created:
        logger.info("oauth_deployment_client_created", client_id=client_id)
    for client_id, fields in updated.items():
        logger.info("oauth_deployment_client_updated", client_id=client_id, fields=list(fields))
    return DeploymentClientSync(created=tuple(created), updated=updated)


async def sync_deployment_clients_at_startup(
    session_factory: Callable[[], AsyncSession] | None = None,
) -> None:
    """The API startup step: sync the configured clients, or do nothing.

    No database access when ``OAUTH_DEPLOYMENT_CLIENTS`` is empty. A collision
    or a database error propagates, so the process does not start with a
    client missing, stale or shadowed.
    """
    entries = get_settings().oauth_deployment_client_list
    if not entries:
        return
    if session_factory is None:
        from db.base import _get_session_factory

        session_factory = _get_session_factory()
    async with session_factory() as db, db.begin():
        await sync_deployment_clients(db, entries)
