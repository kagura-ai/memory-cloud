"""OAuth clients within a host profile (#3406).

A client belongs to one host profile. A deployment-defined client belongs to
the profile its settings entry names (``host_profile``; the default profile
when the key is absent). Every other client belongs to the profile its row
stores, and a row that stores none to the default profile.

A request reaches the clients of its own profile only: a client of another
profile is answered exactly like an id that does not exist. Every read of a
client by id that decides a protocol answer goes through
:func:`load_client_sync`; the registered scope of a token's client is read
through :func:`load_registered_scope`.
``tests/auth/test_oauth_client_reads.py`` lists the direct reads that remain
and fails on a new one.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from auth.deployment_clients import deployment_check
from auth.host_profile import record_profile_id
from models.auth import OAuth2Client


def client_profile(client: Any) -> str:
    """The id of the host profile ``client`` belongs to.

    A deployment-defined client checked against its settings entry: the
    entry's ``host_profile``, whatever the row stores. Every other row, also a
    marked row that fails the deployment rule: the stored value (none: the
    default profile; a value that is no string: no profile).
    """
    gate = deployment_check(client)
    if gate.entry is not None:
        return gate.entry.host_profile
    return record_profile_id(client.host_profile)


def load_client_sync(session: Session, client_id: str, *, host_profile: str) -> OAuth2Client | None:
    """The client ``client_id`` when it belongs to ``host_profile``, else None.

    One statement, the same for a client of another profile as for an id that
    does not exist; nothing is logged and no secret is compared here.
    """
    client = session.query(OAuth2Client).filter_by(client_id=client_id).first()
    if client is None or client_profile(client) != host_profile:
        return None
    return client


async def load_registered_scope(
    db: AsyncSession, client_id: str, *, host_profile: str
) -> str | None:
    """The scope the client ``client_id`` registered, read within ``host_profile``.

    None for an id that has no row and for a client that registered no scope:
    the caller then applies the default scope of a registration. A client of
    another profile is not such a client: its registration says nothing about
    this profile, so the read fails and the caller grants no scope from it.

    Raises:
        LookupError: The client belongs to another host profile.
    """
    result = await db.execute(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
    client = result.scalar_one_or_none()
    if client is None:
        return None
    if client_profile(client) != host_profile:
        raise LookupError("the client belongs to another host profile")
    return client.scope
