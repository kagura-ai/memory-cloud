"""Admin CRUD of the dynamic client registration allowlist's entries (#3298).

The rules of an entry's fields are in ``auth.oauth_registration_clients``; the
routes (``api.routes.admin_oauth_registration_clients``) apply them, and refuse
a collision with a built-in client, before they call this service.

Every write takes one transaction-level advisory lock after the acting admin's
``users`` row, so writes run one after the other: the duplicate checks read what
the previous write committed, and two entries may swap a URI without a
deadlock. The unique constraints still decide for a writer outside this module;
a violation answers the same 409.

Nothing here commits: the route commits the change with its audit row.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from sqlalchemy import delete, func, insert, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.oauth_registration_clients import registration_client_name_key
from db.constraint_names import (
    OAUTH_REGISTRATION_CLIENT_NAME_UNIQUE,
    OAUTH_REGISTRATION_CLIENT_URI_UNIQUE,
    integrity_error_constraint_name,
)
from models.auth import AuditLog
from models.oauth_registration_client import (
    OAuthRegistrationClient,
    OAuthRegistrationClientUri,
)
from services.audit_log_catalog import (
    REGISTRATION_CLIENT_CREATED_ACTION,
    REGISTRATION_CLIENT_DELETED_ACTION,
    REGISTRATION_CLIENT_UPDATED_ACTION,
)
from utils.exceptions import ConflictError, NotFoundException

ConflictReason = Literal["duplicate_name", "duplicate_redirect_uri", "builtin_collision"]
EntryField = Literal["name", "redirect_uris"]

_WRITE_LOCK_SQL = text(
    "SELECT pg_advisory_xact_lock(hashtextextended('oauth_registration_clients_write', 0))"
)


@dataclass(frozen=True)
class RegistrationClientActor:
    """Who writes: the admin principal and the request it came with."""

    user_id: str
    email: str
    ip_address: str | None = None
    user_agent: str | None = None


@dataclass(frozen=True)
class RegistrationClientView:
    """One entry with its redirect URIs in order."""

    id: uuid.UUID
    name: str
    redirect_uris: list[str]
    enabled: bool
    created_by: str | None
    updated_by: str | None
    created_at: datetime
    updated_at: datetime


def registration_client_conflict(
    reason: ConflictReason, field: EntryField, message: str
) -> ConflictError:
    """The 409 of an entry write: ``details.reason`` and ``details.field``."""
    return ConflictError(message, reason=reason, field=field)


def _duplicate_name() -> ConflictError:
    return registration_client_conflict(
        "duplicate_name", "name", "name: another entry already has this name"
    )


def _duplicate_redirect_uri() -> ConflictError:
    return registration_client_conflict(
        "duplicate_redirect_uri",
        "redirect_uris",
        "redirect_uris: another entry already lists one of these redirect URIs",
    )


def _view(entry: OAuthRegistrationClient, redirect_uris: Sequence[str]) -> RegistrationClientView:
    return RegistrationClientView(
        id=entry.id,
        name=entry.name,
        redirect_uris=list(redirect_uris),
        enabled=entry.enabled,
        created_by=entry.created_by,
        updated_by=entry.updated_by,
        created_at=entry.created_at,
        updated_at=entry.updated_at,
    )


class OAuthRegistrationClientService:
    """List, create, change and delete entries on one session."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def list_entries(
        self, *, limit: int, offset: int
    ) -> tuple[list[RegistrationClientView], int]:
        """One page, newest first (then by id), and the count of every entry."""
        total = (
            await self.db.execute(select(func.count()).select_from(OAuthRegistrationClient))
        ).scalar_one()
        entries = (
            (
                await self.db.execute(
                    select(OAuthRegistrationClient)
                    .order_by(OAuthRegistrationClient.created_at.desc(), OAuthRegistrationClient.id)
                    .limit(limit)
                    .offset(offset)
                )
            )
            .scalars()
            .all()
        )
        uris = await self._redirect_uris([entry.id for entry in entries])
        return [_view(entry, uris[entry.id]) for entry in entries], int(total)

    async def begin_write(self, actor: RegistrationClientActor) -> None:
        """Hold the acting admin's account and the write lock to the commit.

        Raises:
            ActingAdminGoneError: The actor's account is gone (401).
        """
        from services.erasure_write_guard import hold_acting_admin

        await hold_acting_admin(self.db, actor.user_id)
        await self.db.execute(_WRITE_LOCK_SQL)

    async def get(self, entry_id: uuid.UUID) -> RegistrationClientView:
        """The entry.

        Raises:
            NotFoundException: No entry has this id (404 ``RES-001``).
        """
        entry = await self._entry(entry_id)
        return _view(entry, (await self._redirect_uris([entry.id]))[entry.id])

    async def create(
        self,
        *,
        name: str,
        redirect_uris: Sequence[str],
        enabled: bool,
        actor: RegistrationClientActor,
    ) -> RegistrationClientView:
        """Insert an entry with its audit row, after :meth:`begin_write`.

        Raises:
            ConflictError: Another entry has the name or lists a URI (409).
        """
        key = registration_client_name_key(name)
        await self._refuse_duplicates(None, name_key=key, redirect_uris=redirect_uris)
        entry = OAuthRegistrationClient(
            id=uuid.uuid4(),
            name=name,
            name_key=key,
            enabled=enabled,
            created_by=actor.user_id,
            updated_by=actor.user_id,
        )
        self.db.add(entry)
        try:
            await self.db.flush()
            await self._insert_redirect_uris(entry.id, redirect_uris)
        except IntegrityError as exc:
            raise await self._conflict_of(exc) from exc
        await self.db.refresh(entry)
        self._add_audit_row(actor, REGISTRATION_CLIENT_CREATED_ACTION, entry, redirect_uris)
        return _view(entry, redirect_uris)

    async def update(
        self,
        entry_id: uuid.UUID,
        *,
        name: str | None = None,
        redirect_uris: Sequence[str] | None = None,
        enabled: bool | None = None,
        actor: RegistrationClientActor,
    ) -> tuple[RegistrationClientView, list[str]]:
        """Change the given fields, after :meth:`begin_write`; ``None`` keeps a field.

        Returns:
            The entry and the names of the fields whose value changed. When
            none did, nothing is written: no new ``updated_at``, no audit row.

        Raises:
            NotFoundException: No entry has this id (404).
            ConflictError: Another entry has the name or lists a URI (409).
        """
        entry = await self._entry(entry_id)
        current_uris = (await self._redirect_uris([entry.id]))[entry.id]
        new_uris = (
            list(redirect_uris)
            if redirect_uris is not None and list(redirect_uris) != current_uris
            else None
        )
        changed: list[str] = []
        if name is not None and name != entry.name:
            changed.append("name")
        if new_uris is not None:
            changed.append("redirect_uris")
        if enabled is not None and enabled != entry.enabled:
            changed.append("enabled")
        if not changed:
            return _view(entry, current_uris), []

        key = registration_client_name_key(name) if name is not None else None
        await self._refuse_duplicates(entry.id, name_key=key, redirect_uris=new_uris or [])
        if name is not None and key is not None:
            entry.name, entry.name_key = name, key
        if enabled is not None:
            entry.enabled = enabled
        entry.updated_by = actor.user_id
        entry.updated_at = func.now()  # type: ignore[assignment]
        try:
            await self.db.flush()
            if new_uris is not None:
                await self.db.execute(
                    delete(OAuthRegistrationClientUri).where(
                        OAuthRegistrationClientUri.client_id == entry.id
                    )
                )
                await self._insert_redirect_uris(entry.id, new_uris)
        except IntegrityError as exc:
            raise await self._conflict_of(exc) from exc
        await self.db.refresh(entry)
        stored_uris = current_uris if new_uris is None else new_uris
        self._add_audit_row(
            actor, REGISTRATION_CLIENT_UPDATED_ACTION, entry, stored_uris, changed_fields=changed
        )
        return _view(entry, stored_uris), changed

    async def delete(self, entry_id: uuid.UUID, *, actor: RegistrationClientActor) -> str:
        """Delete the entry, after :meth:`begin_write`, and return its name.

        Clients registered through it are ``oauth_clients`` rows and stay.

        Raises:
            NotFoundException: No entry has this id (404).
        """
        entry = await self._entry(entry_id)
        name = entry.name
        uris = (await self._redirect_uris([entry.id]))[entry.id]
        self._add_audit_row(actor, REGISTRATION_CLIENT_DELETED_ACTION, entry, uris)
        # The redirect URIs go with it (ON DELETE CASCADE).
        await self.db.delete(entry)
        await self.db.flush()
        return name

    async def _entry(self, entry_id: uuid.UUID) -> OAuthRegistrationClient:
        entry = (
            await self.db.execute(
                select(OAuthRegistrationClient)
                .where(OAuthRegistrationClient.id == entry_id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if entry is None:
            raise NotFoundException("OAuth registration client", str(entry_id))
        return entry

    async def _redirect_uris(self, entry_ids: Sequence[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
        found: dict[uuid.UUID, list[str]] = {entry_id: [] for entry_id in entry_ids}
        if not found:
            return found
        rows = await self.db.execute(
            select(OAuthRegistrationClientUri.client_id, OAuthRegistrationClientUri.redirect_uri)
            .where(OAuthRegistrationClientUri.client_id.in_(entry_ids))
            .order_by(OAuthRegistrationClientUri.client_id, OAuthRegistrationClientUri.position)
        )
        for client_id, redirect_uri in rows:
            found[client_id].append(redirect_uri)
        return found

    async def _insert_redirect_uris(
        self, entry_id: uuid.UUID, redirect_uris: Sequence[str]
    ) -> None:
        await self.db.execute(
            insert(OAuthRegistrationClientUri),
            [
                {"client_id": entry_id, "redirect_uri": uri, "position": position}
                for position, uri in enumerate(redirect_uris)
            ],
        )

    async def _refuse_duplicates(
        self, entry_id: uuid.UUID | None, *, name_key: str | None, redirect_uris: Sequence[str]
    ) -> None:
        """409 when an entry other than ``entry_id`` has the name or lists a URI."""
        if name_key is not None:
            holder = (
                await self.db.execute(
                    select(OAuthRegistrationClient.id).where(
                        OAuthRegistrationClient.name_key == name_key
                    )
                )
            ).scalar_one_or_none()
            if holder is not None and holder != entry_id:
                raise _duplicate_name()
        if redirect_uris:
            holders = (
                await self.db.execute(
                    select(OAuthRegistrationClientUri.client_id).where(
                        OAuthRegistrationClientUri.redirect_uri.in_(redirect_uris)
                    )
                )
            ).scalars()
            if any(holder != entry_id for holder in holders):
                raise _duplicate_redirect_uri()

    async def _conflict_of(self, exc: IntegrityError) -> Exception:
        """The 409 of a violated unique constraint; any other error unchanged."""
        constraint = integrity_error_constraint_name(exc)
        await self.db.rollback()
        if constraint == OAUTH_REGISTRATION_CLIENT_NAME_UNIQUE:
            return _duplicate_name()
        if constraint == OAUTH_REGISTRATION_CLIENT_URI_UNIQUE:
            return _duplicate_redirect_uri()
        return exc

    def _add_audit_row(
        self,
        actor: RegistrationClientActor,
        action: str,
        entry: OAuthRegistrationClient,
        redirect_uris: Sequence[str],
        **metadata: Any,
    ) -> None:
        """Record the write with the entry's URIs: a change or a delete removes them."""
        self.db.add(
            AuditLog(
                user_email=actor.email,
                user_id=actor.user_id,
                action=action,
                resource=f"oauth_registration_client:{entry.id}",
                user_metadata={
                    "name": entry.name,
                    "enabled": entry.enabled,
                    "redirect_uris": list(redirect_uris),
                    **metadata,
                },
                ip_address=actor.ip_address[:45] if actor.ip_address else None,
                user_agent=actor.user_agent[:512] if actor.user_agent else None,
            )
        )
