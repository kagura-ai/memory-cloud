"""List live credentials whose secret was handed to someone other than their holder.

Until this release, a workspace owner or admin who regenerated another
member's API key or OAuth app secret received the new secret, an admin who
rotated a connector's write key received the key of its owner, and a
departing member's connector key moved to the workspace's owner with the
secret the provisioning admin had been shown. Those secrets keep working
after the upgrade until they are replaced. This command lists them, read
only. Runs where the API runs (same env), e.g. inside the API container, from
``backend/``::

    python -m src.cli.delegated_credentials
    python -m src.cli.delegated_credentials --workspace <uuid>
    python -m src.cli.delegated_credentials --before 2026-12-06T00:00:00

Each line is one credential, with the reason it is listed:

- ``issued_by_other``: an API key (a member's key, or a connector's write
  key) whose issue was recorded with an actor other than its holder. The
  holder replaces it: a member regenerates their own key; for a connector key
  the key's owner calls ``rotate-kmc-key`` (the new key goes to the worker).
- ``connector_key_moved``: a connector's write key that was never rotated or
  re-keyed and is now held by someone other than the account that provisioned
  the connector (moved on that account's departure before this release). The
  key's owner rotates it.
- ``oauth_secret_issued_by_other``: a member's OAuth app whose current secret
  was issued by someone else. The member regenerates the secret (or an
  administrator revokes it, which now issues nothing).

The operation history these reasons read exists from v0.154.0 on; a secret
handed over before that is not listed. Run it once after the upgrade; pass
``--before`` (the upgrade time, UTC when no offset) so rows issued later by a
connector rotation, which no longer returns the key to another member, are
left out. A key minted for a member with an owner API key (service
identities and agent workloads) is not listed: that is a provisioning the
owner asked for.

Since migration f80 an API key issued by someone other than its holder is
marked (``api_keys.issued_by_user_id``) and never reaches the holder's
private contexts; the upgrade marks the keys this command lists as
``issued_by_other`` or ``connector_key_moved`` and the keys an owner
provisioned for a member. ``--mark`` marks again what the records name
(``db.key_issuer_backfill.MARK_STATEMENTS``: owner-provisioned keys and keys
whose latest issue was recorded before ``--before`` by another account): run it once
after the new code is up, with ``--before`` set to the time the new code went
live, for a key provisioned or regenerated between the migration and the new
code. ``--mark`` requires ``--before``: from the new code on, a connector
rotation by someone other than the key's owner records its actor but hands
the key to nobody, and must not mark it. A connector key moved between the
migration and the new code is not marked; it is listed as
``connector_key_moved`` and its owner rotates it. ``--mark`` only fills
unmarked keys and prints how many it marked.

Exit codes: 0 nothing listed · 1 credentials listed · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import sys
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

sys.path.insert(0, str(Path(__file__).parent.parent))

from sqlalchemy import and_, func, or_, select  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession  # noqa: E402

from models.auth import APIKey, OAuth2Client  # noqa: E402
from models.operation_history import OperationHistory  # noqa: E402
from models.resource import WorkspaceConnector  # noqa: E402
from utils.datetime import utcnow  # noqa: E402

ISSUED = "credential.issued"
REVOKED = "credential.revoked"


@dataclasses.dataclass(frozen=True)
class DelegatedCredential:
    """One listed credential (ids only, never a secret)."""

    reason: str
    workspace_id: UUID | None
    holder: str | None
    issued_by: str | None
    credential: str  # api key prefix + public id, or the OAuth client id
    connector_id: UUID | None = None


def _latest(operations: tuple[str, ...], before: datetime | None):
    """Per ``target_id``, its credential events numbered newest first (``n``)."""
    return (
        select(
            OperationHistory.target_id,
            OperationHistory.operation,
            OperationHistory.actor_user_id,
            func.row_number()
            .over(
                partition_by=OperationHistory.target_id,
                order_by=OperationHistory.occurred_at.desc(),
            )
            .label("n"),
        )
        .where(
            OperationHistory.operation.in_(operations),
            *([OperationHistory.occurred_at < before] if before is not None else []),
        )
        .subquery()
    )


def _live_key_preds(workspace_id: UUID | None) -> list:
    preds = [
        APIKey.revoked_at.is_(None),
        or_(APIKey.expires_at.is_(None), APIKey.expires_at > utcnow()),
    ]
    if workspace_id is not None:
        preds.append(APIKey.workspace_id == workspace_id)
    return preds


async def find_delegated_credentials(
    db: AsyncSession, *, before: datetime | None = None, workspace_id: UUID | None = None
) -> list[DelegatedCredential]:
    """The live credentials whose secret someone other than the holder was
    given (see the module docstring). Read only."""
    found: list[DelegatedCredential] = []
    # API keys (member and connector keys) whose latest issue was by another
    # account (a departure's re-key is an issue by nobody and ends it).
    issue = _latest((ISSUED,), before)
    rows = await db.execute(
        select(
            APIKey.workspace_id,
            APIKey.user_id,
            issue.c.actor_user_id,
            APIKey.key_prefix,
            APIKey.public_id,
            APIKey.connector_id,
        )
        .join(issue, issue.c.target_id == APIKey.public_id)
        .where(
            *_live_key_preds(workspace_id),
            issue.c.n == 1,
            issue.c.actor_user_id.is_not(None),
            issue.c.actor_user_id != APIKey.user_id,
        )
        .order_by(APIKey.workspace_id, APIKey.public_id)
    )
    for ws, holder, actor, prefix, public_id, connector_id in rows.all():
        found.append(
            DelegatedCredential(
                "issued_by_other", ws, holder, actor, f"{prefix}… ({public_id})", connector_id
            )
        )

    # Connector keys never rotated or re-keyed (no issue row at all) and held
    # by someone other than the connector's provisioner.
    any_issue = (
        select(OperationHistory.id)
        .where(OperationHistory.target_id == APIKey.public_id, OperationHistory.operation == ISSUED)
        .exists()
    )
    rows = await db.execute(
        select(
            APIKey.workspace_id,
            APIKey.user_id,
            WorkspaceConnector.created_by,
            APIKey.key_prefix,
            APIKey.public_id,
            APIKey.connector_id,
        )
        .join(WorkspaceConnector, WorkspaceConnector.id == APIKey.connector_id)
        .where(
            *_live_key_preds(workspace_id),
            WorkspaceConnector.created_by.is_not(None),
            WorkspaceConnector.created_by != APIKey.user_id,
            ~any_issue,
        )
        .order_by(APIKey.workspace_id, APIKey.public_id)
    )
    for ws, holder, provisioner, prefix, public_id, connector_id in rows.all():
        found.append(
            DelegatedCredential(
                "connector_key_moved",
                ws,
                holder,
                provisioner,
                f"{prefix}… ({public_id})",
                connector_id,
            )
        )

    # OAuth apps whose latest secret event is an issue by another account.
    latest = _latest((ISSUED, REVOKED), before)
    client_preds = [OAuth2Client.owner_id.is_not(None)]
    if workspace_id is not None:
        client_preds.append(OAuth2Client.workspace_id == workspace_id)
    rows = await db.execute(
        select(
            OAuth2Client.workspace_id,
            OAuth2Client.owner_id,
            latest.c.actor_user_id,
            OAuth2Client.client_id,
        )
        .join(latest, latest.c.target_id == OAuth2Client.client_id)
        .where(
            *client_preds,
            latest.c.n == 1,
            latest.c.operation == ISSUED,
            and_(
                latest.c.actor_user_id.is_not(None),
                latest.c.actor_user_id != OAuth2Client.owner_id,
            ),
        )
        .order_by(OAuth2Client.workspace_id, OAuth2Client.client_id)
    )
    for ws, holder, actor, client_id in rows.all():
        found.append(
            DelegatedCredential("oauth_secret_issued_by_other", ws, holder, actor, client_id)
        )
    return found


async def mark_key_issuers(db: AsyncSession, *, before: datetime) -> int:
    """Mark the keys the records name as issued by someone else
    (``db.key_issuer_backfill.MARK_STATEMENTS``), reading issues recorded
    before ``before`` only; returns the number of keys it marked. The caller
    commits."""
    from sqlalchemy import bindparam, text
    from sqlalchemy.types import DateTime

    from db.key_issuer_backfill import MARK_STATEMENTS

    if before.tzinfo is None:
        before = before.replace(tzinfo=UTC)  # occurred_at is timestamptz
    cutoff = bindparam("before", before, type_=DateTime(timezone=True))
    marked = 0
    for statement in MARK_STATEMENTS:
        clause = text(statement)
        if ":before" in statement:
            clause = clause.bindparams(cutoff)
        result = await db.execute(clause)
        marked += int(getattr(result, "rowcount", 0) or 0)
    return marked


def _print(found: list[DelegatedCredential]) -> None:
    for c in found:
        connector = f" connector={c.connector_id}" if c.connector_id else ""
        print(
            f"{c.reason} workspace={c.workspace_id} holder={c.holder} "
            f"issued_by={c.issued_by} credential={c.credential}{connector}"
        )
    print(f"credentials listed: {len(found)}")


def _parse(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m src.cli.delegated_credentials",
        description="List live credentials whose secret was handed to someone else (read only).",
    )
    parser.add_argument("--workspace", type=UUID, default=None, help="only this workspace")
    parser.add_argument(
        "--mark",
        action="store_true",
        help="mark the keys issued by someone other than their holder first (needs --before)",
    )
    parser.add_argument(
        "--before",
        type=datetime.fromisoformat,
        default=None,
        help="only issues recorded before this ISO-8601 instant (UTC when no offset)",
    )
    return parser.parse_args(argv)


async def _main(args: argparse.Namespace) -> int:
    from cli._env_guard import require_settings
    from db.base import get_db

    if args.mark and args.before is None:
        print("--mark needs --before <time the new code went live, ISO-8601>", file=sys.stderr)
        return 2
    require_settings()
    before = args.before
    if before is not None and before.tzinfo is None:
        before = before.replace(tzinfo=UTC)  # occurred_at is timestamptz
    async for db in get_db():
        if args.mark and before is not None:  # --mark without --before refused above
            marked = await mark_key_issuers(db, before=before)
            await db.commit()
            print(f"keys marked: {marked}")
        found = await find_delegated_credentials(db, before=before, workspace_id=args.workspace)
        _print(found)
        return 1 if found else 0
    return 0


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(_main(_parse(argv)))


if __name__ == "__main__":
    sys.exit(main())
