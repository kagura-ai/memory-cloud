"""What a departing user's workspace credentials become (#2305, #2352, #2373).

Every path that deletes a user's ``api_keys`` rows — account erasure, member
removal, the admin user delete and ``cli.delete_admin`` — runs
:func:`settle_departing_credentials` first, inside its own transaction, right
before that delete. In each workspace someone else owns:

- the user's live connector write keys move to the workspace's owner (#2305,
  #2352) under a NEW secret: deleting the row would silently stop the
  connector, and keeping the old secret would let anyone who kept a copy of
  it (the provisioning admin is shown it once) act as the owner from then on.
  The moved row gets a fresh key (hash and prefix replaced, at-rest copy
  dropped), the connector stores it and its ``config_version`` is bumped, so
  the worker picks it up on its next config poll; the old secret stops
  verifying at once;
- the user's agent-bound keys are deleted with the rest, never moved (#2373):
  an agent key is minted for a member/viewer service identity only
  (``_require_downgrade_target`` in ``api/routes/member_credentials.py``), and
  moving it to the owner would give the agent the owner's scope; deletion
  never widens (invariant 4 of ``docs/design/agent-registry-and-bindings.md``).
  An active agent left without a live key is suspended, so its owner sees that
  it needs a new credential: re-activate it, then mint a key for another
  service member (``create_key`` refuses an agent that is not active);
- the agents the user registered name the workspace's owner instead
  (``agents.owner_user_id`` is display only: agent management is gated on the
  workspace role, nothing authorizes on it).

A workspace the user still owns is left alone: it is deleted with everything in
it (a sole-owned workspace on erasure and in ``cli.delete_admin``), or the
removal is refused (an owner cannot be removed); the admin API transfers every
owned workspace before reaching this helper. Each workspace owner gets one
``departed_member_credentials`` audit row per workspace in which anything
happened.

Lock order: the agents (id order, ``FOR NO KEY UPDATE``), then the connectors
whose keys move (id order, ``FOR NO KEY UPDATE``; ``delete_connector`` reaches
the connector row before its key through the resource cascade), then the
user's keys (id order) — the order ``verify_key`` takes (the agent's ``last_seen_at``, then
the key's ``last_used_at``) and an agent delete's ``api_keys.agent_id``
cascade. ``NO KEY``: a member-key rotation holds its old key row while it
inserts the new one, whose foreign key share-locks the agent; under a plain
``FOR UPDATE`` that insert would wait here while this transaction waits on the
old key row.
"""

from __future__ import annotations

import dataclasses
from collections import Counter
from collections.abc import Iterable
from typing import Any, Literal, cast
from uuid import UUID

from sqlalchemy import ColumnElement, Select, Update, and_, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from config.settings import get_settings
from models.agent import AGENT_STATUS_ACTIVE, AGENT_STATUS_SUSPENDED, Agent
from models.auth import APIKey, AuditLog, User, Workspace
from models.resource import WorkspaceConnector
from services.erasure_details import locked_ids
from utils.datetime import utcnow
from utils.hashing import hmac_sha256_hex

DEPARTED_MEMBER_CREDENTIALS_ACTION = "departed_member_credentials"

# Which deletion it was (``user_metadata.path`` of the audit row); the admin
# API and ``cli.delete_admin`` are both ``user_deletion``.
DeparturePath = Literal["erasure", "member_removal", "user_deletion"]


def _scoped(
    preds: tuple[ColumnElement[bool], ...], row: Any, workspace_id: UUID | None
) -> tuple[ColumnElement[bool], ...]:
    """``preds``, narrowed to one workspace when ``workspace_id`` is given
    (member removal leaves the user's rows in other workspaces alone)."""
    if workspace_id is None:
        return preds
    return (*preds, row.workspace_id == workspace_id)


def _not_owned_by(user_id: str, workspace_column: Any) -> tuple[ColumnElement[bool], ...]:
    """The row's workspace is someone else's (joined through ``workspaces``)."""
    return (workspace_column == Workspace.id, Workspace.owner_user_id != user_id)


def reown_connector_keys_stmt(user_id: str, *, workspace_id: UUID | None = None) -> Update:
    """The UPDATE that hands ``user_id``'s live connector keys to each key's
    workspace owner; ``workspace_id`` narrows it to one workspace (member
    removal leaves the user's keys in other workspaces alone).

    Only ``user_id`` changes here — name, ``connector_id``, ``workspace_id``
    and expiry stay; :func:`settle_departing_credentials` then replaces each
    moved row's secret (:func:`_rekey_moved_connector_keys`), so a copy of
    the old one never acts as the owner. ``rotate_kmc_key`` /
    ``delete_connector`` need no change (they key on the connector's stored
    key / ``connector_id``); the next rotation mints under the owner.

    Scope: the user's rows with ``connector_id`` set and ``revoked_at IS NULL``
    (an expired, unrevoked key is still rotatable, so it moves too); revoked
    connector keys are dead rows and the caller deletes them with the rest.
    The ``owner_user_id <> user`` guard keeps a key of a workspace the user
    still owns where it is — that workspace is deleted with its keys by the
    caller (a sole-owned workspace on erasure and in ``cli.delete_admin``),
    or the removal is refused (an owner cannot be removed). The admin API
    transfers every owned workspace before reaching this helper.
    The UPDATE bypasses ``create_key``'s per-owner active-name check; an owner
    already holding an active ``connector:<same id>`` key cannot happen (one
    active key per connector; rotation revokes before it mints).

    Lock order: the rows are the user's alone, locked in id order
    (``locked_ids``) — the same rows the caller's following DELETE locks, so
    no new order. The lock sub-select has no owner predicate, so it also locks
    the user's live connector keys in workspaces they own, which the guard
    then leaves alone; harmless, since that DELETE locks those rows anyway.
    The other writers of one of them, ``rotate_kmc_key`` (by
    ``key_hash``) and ``delete_connector`` (by ``connector_id``), queue on
    them.
    """

    def live(k: Any) -> tuple[ColumnElement[bool], ...]:
        return _scoped(
            (k.user_id == user_id, k.connector_id.is_not(None), k.revoked_at.is_(None)),
            k,
            workspace_id,
        )

    return (
        update(APIKey)
        .where(
            APIKey.id.in_(locked_ids(APIKey, live)),
            *live(APIKey),
            *_not_owned_by(user_id, APIKey.workspace_id),
        )
        .values(user_id=Workspace.owner_user_id)
        .execution_options(synchronize_session=False)
    )


def _live_agent_keys(
    k: Any, user_id: str, workspace_id: UUID | None
) -> tuple[ColumnElement[bool], ...]:
    """``k`` is one of ``user_id``'s live agent-bound keys (in scope)."""
    return _scoped(
        (k.user_id == user_id, k.agent_id.is_not(None), k.revoked_at.is_(None)),
        k,
        workspace_id,
    )


def _registered_by(a: Any, user_id: str, workspace_id: UUID | None) -> ColumnElement[bool]:
    """``a`` is an agent ``user_id`` registered (in scope)."""
    return and_(*_scoped((a.owner_user_id == user_id,), a, workspace_id))


def _losing_its_last_key(a: Any, user_id: str, workspace_id: UUID | None) -> ColumnElement[bool]:
    """``a`` is active, bound to a live key of ``user_id`` (in scope), and no
    other account holds a usable key bound to it: the caller's delete leaves
    it without a credential. An agent another member still holds a key for
    keeps working (suspending it would stop that member's key too). Usable =
    neither revoked nor expired: ``verify_key`` refuses an expired key and the
    member-key regenerate does not select one, so it is no credential.

    Every departure path takes the ``identity_links`` advisory lock before it
    settles, so two departures that share an agent see each other's deletes.
    A single key's revoke or mint is not serialized with this read: at worst
    an agent stays active with no key (as a newly registered one is), or is
    suspended next to a fresh key the kill switch then refuses (fail-closed).
    """
    mine = aliased(APIKey)
    others = aliased(APIKey)
    return and_(
        a.status == AGENT_STATUS_ACTIVE,
        a.id.in_(select(mine.agent_id).where(*_live_agent_keys(mine, user_id, workspace_id))),
        ~select(others.id)
        .where(
            others.agent_id == a.id,
            others.user_id != user_id,
            others.revoked_at.is_(None),
            or_(others.expires_at.is_(None), others.expires_at > utcnow()),
        )
        .exists(),
    )


def lock_agents_stmt(user_id: str, *, workspace_id: UUID | None = None) -> Select[Any]:
    """Lock, in id order, every agent :func:`reown_agents_stmt` and
    :func:`suspend_agents_stmt` may write: one phase, before any key row.

    ``FOR NO KEY UPDATE`` (see the module docstring). No workspace predicate,
    like the connector-key lock: a join would lock the ``workspaces`` rows too.
    The agents of a workspace the user owns are locked and then left alone.
    """
    a = aliased(Agent)
    return (
        select(a.id)
        .where(
            or_(
                _registered_by(a, user_id, workspace_id),
                _losing_its_last_key(a, user_id, workspace_id),
            )
        )
        .order_by(a.id)
        .with_for_update(key_share=True)
    )


def reown_agents_stmt(user_id: str, *, workspace_id: UUID | None = None) -> Update:
    """The UPDATE that names each workspace's owner on the agents ``user_id``
    registered there, whatever their status; nothing else of the agent
    changes. Returns ``(workspace_id, owner, agent id)`` per agent. Run after
    :func:`lock_agents_stmt`."""
    return (
        update(Agent)
        .where(
            _registered_by(Agent, user_id, workspace_id),
            *_not_owned_by(user_id, Agent.workspace_id),
        )
        .values(owner_user_id=Workspace.owner_user_id)
        .returning(Agent.workspace_id, Workspace.owner_user_id, Agent.id)
        .execution_options(synchronize_session=False)
    )


def suspend_agents_stmt(user_id: str, *, workspace_id: UUID | None = None) -> Update:
    """The UPDATE that suspends the agents the caller's key delete leaves
    without a credential (``_losing_its_last_key``). Bindings, enforcement
    mode and owner stay. Returns ``(workspace_id, owner, agent id)`` per
    agent. Run after :func:`lock_agents_stmt`."""
    return (
        update(Agent)
        .where(
            _losing_its_last_key(Agent, user_id, workspace_id),
            *_not_owned_by(user_id, Agent.workspace_id),
        )
        .values(status=AGENT_STATUS_SUSPENDED)
        .returning(Agent.workspace_id, Workspace.owner_user_id, Agent.id)
        .execution_options(synchronize_session=False)
    )


def count_agent_keys_stmt(
    user_id: str, *, workspace_id: UUID | None = None
) -> Select[UUID | None, str, int]:
    """``(workspace_id, owner, n)``: ``user_id``'s live agent-bound keys in
    the workspaces someone else owns, which the caller's following DELETE
    removes. The rows are locked in id order first, so the count is the one
    that DELETE sees (it re-locks them for free)."""
    return (
        select(APIKey.workspace_id, Workspace.owner_user_id, func.count())
        .where(
            APIKey.id.in_(locked_ids(APIKey, lambda k: _live_agent_keys(k, user_id, workspace_id))),
            *_not_owned_by(user_id, APIKey.workspace_id),
        )
        .group_by(APIKey.workspace_id, Workspace.owner_user_id)
    )


def lock_connectors_stmt(user_id: str, *, workspace_id: UUID | None = None) -> Select[Any]:
    """Lock, in id order, the connectors whose key :func:`reown_connector_keys_stmt`
    moves, before any key row (``FOR NO KEY UPDATE``): the re-key writes the
    connector's stored key and ``config_version``, and ``delete_connector``
    locks the connector (resource cascade) before its key. The key sub-select
    takes no lock; the keys are locked by the UPDATE that follows."""
    k = aliased(APIKey)
    return (
        select(WorkspaceConnector)
        .where(
            WorkspaceConnector.id.in_(
                select(k.connector_id).where(
                    *_scoped(
                        (k.user_id == user_id, k.connector_id.is_not(None), k.revoked_at.is_(None)),
                        k,
                        workspace_id,
                    )
                )
            )
        )
        .order_by(WorkspaceConnector.id)
        .with_for_update(key_share=True, of=WorkspaceConnector)
        .execution_options(populate_existing=True)
    )


async def _rekey_moved_connector_keys(
    db: AsyncSession,
    moved: list[Any],
    connectors: dict[UUID, WorkspaceConnector],
) -> None:
    """Give each moved connector key a new secret and hand it to its connector.

    ``moved`` rows are ``(workspace_id, owner, key id, public_id, connector_id,
    old key_hash)``. The row keeps its id, name, owner (now the workspace's
    owner) and expiry; its hash and prefix are replaced and its at-rest copy
    is dropped, so the old secret stops verifying and nobody can read the new
    one back. The connector stores the new secret (Fernet) and bumps
    ``config_version`` when the key it stored is the moved one; a connector
    whose stored key is another one (drift) is left as it was, which a
    rotation already reports as needing a re-register.
    """
    from auth.api_keys import APIKeyManager
    from services.operation_history_writer import record_operation
    from utils.hashing import sha256_hex

    now = utcnow()
    for ws_id, owner, key_id, public_id, connector_id, old_hash in moved:
        plaintext = APIKeyManager._generate_key()
        await db.execute(
            update(APIKey)
            .where(APIKey.id == key_id)
            .values(
                key_hash=sha256_hex(plaintext),
                key_prefix=plaintext[:16],
                plaintext_encrypted=None,
                hidden_at=func.coalesce(APIKey.hidden_at, now),
                visibility_expires_at=None,
                # Nobody else holds the new secret: the key is its new
                # holder's own, whoever had been shown the old one.
                issued_by_user_id=None,
            )
            .execution_options(synchronize_session=False)
        )
        # The new secret's issue, by nobody (the departure): the listing of
        # secrets handed to someone else (``cli.delegated_credentials``) sees
        # this row was issued afresh to its holder.
        record_operation(
            db,
            operation="credential.issued",
            actor_user_id=None,
            subject_user_id=owner,
            workspace_id=ws_id,
            target_id=public_id,
            changed_fields=["credential"],
            event_key=f"api-key:{public_id}:credential.issued:rekey:{sha256_hex(plaintext)[:16]}",
        )
        connector = connectors.get(connector_id)
        if connector is None or connector.workspace_id != ws_id:
            continue
        try:
            stored = connector.get_kmc_api_key()
        except Exception:  # noqa: BLE001 - an undecryptable copy is drift too
            stored = None
        if not stored or sha256_hex(stored) != old_hash:
            continue
        connector.set_kmc_api_key(plaintext)
        connector.config_version = connector.config_version + 1
        record_operation(
            db,
            operation="integration.updated",
            actor_user_id=None,
            workspace_id=ws_id,
            context_id=connector.context_id,
            target_id=connector.id,
            changed_fields=["credential"],
            event_key=f"connector-update:{connector.id}:{connector.config_version}",
        )
    if moved:
        await db.flush()


async def reown_connector_keys(
    db: AsyncSession, user_id: str, *, workspace_id: UUID | None = None
) -> int:
    """Run :func:`reown_connector_keys_stmt` alone; returns how many keys
    moved. The deletion paths call :func:`settle_departing_credentials`."""
    result = cast(
        CursorResult[Any],
        await db.execute(reown_connector_keys_stmt(user_id, workspace_id=workspace_id)),
    )
    return result.rowcount or 0


@dataclasses.dataclass(frozen=True)
class SettledCredentials:
    """What :func:`settle_departing_credentials` did, over every workspace
    someone else owns (the field names are the summary / response keys)."""

    connector_api_keys_reowned: int = 0
    # counted here, deleted by the caller's following DELETE
    agent_api_keys_deleted: int = 0
    agents_suspended: int = 0
    agents_reowned: int = 0

    def counts(self) -> dict[str, int]:
        return dataclasses.asdict(self)


async def settle_departing_credentials(
    db: AsyncSession,
    user_id: str,
    *,
    path: DeparturePath,
    workspace_id: UUID | None = None,
) -> SettledCredentials:
    """Settle ``user_id``'s agents and keys before the caller deletes its keys
    (see the module docstring); ``workspace_id`` narrows everything to one
    workspace (member removal).

    Stages one ``departed_member_credentials`` audit row per workspace owner
    and workspace in which anything happened, on the owner's trail:
    ``user_id`` / ``user_email`` are the owner's (the ``users`` row is read,
    not locked), the departing user is only ``new_value_hash`` = its HMAC
    under ``audit_hmac_key`` (the audit log's no-plaintext rule, as the
    ``identity_link`` rows), and ``user_metadata`` carries ``workspace_id``,
    ``path``, the four counts and, in id order, the ids of the agents
    suspended and re-owned there (``suspended_agent_ids`` /
    ``reowned_agent_ids``): the trail names the agents the owner has to
    re-provision. The INSERT is flushed here, before the caller's deletes.
    """
    tally: dict[tuple[str, UUID], Counter[str]] = {}
    agent_ids: dict[tuple[str, UUID], dict[str, list[UUID]]] = {}

    def add(rows: Iterable[Any], key: str) -> int:
        """Key rows: ``(workspace_id, owner)`` each, or ``(…, n)`` grouped."""
        total = 0
        for ws_id, owner, *n in rows:
            count = n[0] if n else 1
            tally.setdefault((owner, ws_id), Counter())[key] += count
            total += count
        return total

    def add_agents(rows: Iterable[Any], key: str, ids_key: str) -> int:
        """Agent rows: ``(workspace_id, owner, agent id)`` each."""
        total = 0
        for ws_id, owner, agent_id in rows:
            tally.setdefault((owner, ws_id), Counter())[key] += 1
            agent_ids.setdefault((owner, ws_id), {}).setdefault(ids_key, []).append(agent_id)
            total += 1
        return total

    await db.execute(lock_agents_stmt(user_id, workspace_id=workspace_id))
    agents_reowned = add_agents(
        (await db.execute(reown_agents_stmt(user_id, workspace_id=workspace_id))).all(),
        "agents_reowned",
        "reowned_agent_ids",
    )
    agents_suspended = add_agents(
        (await db.execute(suspend_agents_stmt(user_id, workspace_id=workspace_id))).all(),
        "agents_suspended",
        "suspended_agent_ids",
    )
    connectors = {
        c.id: c
        for c in (
            await db.execute(lock_connectors_stmt(user_id, workspace_id=workspace_id))
        ).scalars()
    }
    moved = list(
        (
            await db.execute(
                reown_connector_keys_stmt(user_id, workspace_id=workspace_id).returning(
                    APIKey.workspace_id,
                    APIKey.user_id,
                    APIKey.id,
                    APIKey.public_id,
                    APIKey.connector_id,
                    APIKey.key_hash,
                )
            )
        ).all()
    )
    connector_keys = add(((row[0], row[1]) for row in moved), "connector_api_keys_reowned")
    await _rekey_moved_connector_keys(db, moved, connectors)
    agent_keys = add(
        (await db.execute(count_agent_keys_stmt(user_id, workspace_id=workspace_id))).all(),
        "agent_api_keys_deleted",
    )
    if tally:
        await _audit(db, user_id, path, tally, agent_ids)
    return SettledCredentials(
        connector_api_keys_reowned=connector_keys,
        agent_api_keys_deleted=agent_keys,
        agents_suspended=agents_suspended,
        agents_reowned=agents_reowned,
    )


async def _audit(
    db: AsyncSession,
    user_id: str,
    path: DeparturePath,
    tally: dict[tuple[str, UUID], Counter[str]],
    agent_ids: dict[tuple[str, UUID], dict[str, list[UUID]]],
) -> None:
    owners = sorted({owner for owner, _ in tally})
    emails: dict[str, str] = dict(
        (await db.execute(select(User.user_id, User.email).where(User.user_id.in_(owners)))).all()
    )
    departing = hmac_sha256_hex(user_id, get_settings().audit_hmac_key)
    fields = [f.name for f in dataclasses.fields(SettledCredentials)]

    def ids(owner: str, ws_id: UUID, key: str) -> list[str]:
        return [str(i) for i in sorted(agent_ids.get((owner, ws_id), {}).get(key, []))]

    db.add_all(
        [
            AuditLog(
                user_email=emails.get(owner, ""),
                user_id=owner,
                action=DEPARTED_MEMBER_CREDENTIALS_ACTION,
                resource="api_key",
                new_value_hash=departing,
                user_metadata={
                    "workspace_id": str(ws_id),
                    "path": path,
                    **{name: tally[owner, ws_id][name] for name in fields},
                    "suspended_agent_ids": ids(owner, ws_id, "suspended_agent_ids"),
                    "reowned_agent_ids": ids(owner, ws_id, "reowned_agent_ids"),
                },
            )
            for owner, ws_id in sorted(tally, key=lambda k: (k[0], str(k[1])))
        ]
    )
    await db.flush()
