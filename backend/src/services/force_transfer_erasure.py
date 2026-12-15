"""Account erasure of dual-control force-transfer requests (#3176).

``workspace_ownership_force_transfer_requests`` (#1113) outlives the accounts
it names: the admin who initiated a request (``initiated_by_user_id`` and the
address they acted under, ``initiated_by_email``), the admin who decided it
(``decided_by_user_id`` / ``decided_by_email``: the approver, the canceller,
or the admin whose later request superseded it) and the target account
(``target_user_id``). None of these columns has a foreign key.

An erasure rewrites the subject's values to their pseudonyms
(``erasure_details.erasure_pseudonym``): each id column that holds the
subject's account id, and the address beside an id that names the subject.
The address follows the id, not a time window: both come from the same admin
session (``api/routes/admin.py``: ``admin.get("email") or admin_id``), so the
row says whose address it is whenever it was written — the rule
``erasure_details._address_identified`` applies to the same address at the
``initiated_by_email`` key of the approval's audit row (#3168). Where the
session had no address the account id stands in its place and becomes the
subject's pseudonym. An address beside another admin's id is that admin's
and stays, even when it equals one the subject held at some other time; a
service-mode operator (``operator:<address>``) is never an account.

A request still pending when its initiator is erased is cancelled by that
erasure (``cancels_request``: status ``cancelled``, ``decided_at`` the
erasure's time, no decider). The four-eyes check of the approval compares the
approver with the stored initiator by account id and bare address (#2767);
behind the pseudonyms it could no longer recognise the same person approving
under another principal (the operator console, or an account signed up again
with the same IdP subject), so no request outlives its initiator's account.
An admin who still wants the transfer files it again.

Callers: the live erasure (``AccountErasureService._delete_postgres``, by
the raw account id), ``cli.reprocess_erasures`` (the erasures that ran
before this fix: by the raw account id found here among the orphaned values,
and by the pseudonym; an account id with a user row again when the
request's transaction writes is the new account's and stays,
``live_account_ids_stay``), and ``cli.rekey_erasure_pseudonyms`` re-keys the
pseudonyms after a salt rotation. The rows are locked in id order before
they are rewritten; the approval locks the request row under its workspace
lock (``WorkspaceOwnershipService.approve_force_transfer``), so it reads
either the values from before an erasure that has not reached the row (and
the erasure's audit step, later in its transaction, rewrites the audit row
the approval wrote) or, once the erasure of its initiator committed, a
cancelled request it refuses. ``initiate_force_transfer`` key-share-locks
the target's user row, which the erasure holds FOR UPDATE, so no request
for an account being erased is filed with its raw id. Initiate, approve and
cancel key-share-lock the acting admin's user row as well (approve also the
initiator's), before the workspace and the request: users first, the
erasure's order. An admin being erased waits for that erasure and is then
refused, and an approval never holds the request row while the initiator's
erasure, holding the memberships it rewrote (``invited_by``), waits for it.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from typing import Any, cast

from sqlalchemy import exists, or_, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute

from models.auth import (
    FORCE_TRANSFER_STATUS_CANCELLED,
    FORCE_TRANSFER_STATUS_PENDING,
    User,
)
from models.auth import WorkspaceOwnershipForceTransferRequest as ForceTransferRequest
from services.erasure_details import erasure_pseudonym, is_pseudonym
from utils.datetime import utcnow

# The account-id columns, and each admin's (id, address) pair.
FORCE_TRANSFER_ID_COLUMNS: tuple[InstrumentedAttribute[Any], ...] = (
    ForceTransferRequest.target_user_id,
    ForceTransferRequest.initiated_by_user_id,
    ForceTransferRequest.decided_by_user_id,
)
FORCE_TRANSFER_ACTOR_COLUMNS: tuple[
    tuple[InstrumentedAttribute[Any], InstrumentedAttribute[Any]], ...
] = (
    (ForceTransferRequest.initiated_by_user_id, ForceTransferRequest.initiated_by_email),
    (ForceTransferRequest.decided_by_user_id, ForceTransferRequest.decided_by_email),
)
FORCE_TRANSFER_EMAIL_COLUMNS: tuple[InstrumentedAttribute[Any], ...] = tuple(
    email for _actor, email in FORCE_TRANSFER_ACTOR_COLUMNS
)
_READ_COLUMNS = (
    ForceTransferRequest.id,
    ForceTransferRequest.status,
    *FORCE_TRANSFER_ID_COLUMNS,
    *FORCE_TRANSFER_EMAIL_COLUMNS,
)


def subject_ids(sub: str | None, pseudonym: str | None = None) -> dict[str, str]:
    """The values that name the subject, each mapped to the subject's
    pseudonym: the raw account id (when known) and the pseudonym itself (a
    row an erasure already reached keeps it)."""
    p = pseudonym if pseudonym is not None else erasure_pseudonym(cast(str, sub))
    ids = {p: p}
    if sub is not None:
        ids[sub] = p
    return ids


def _address_pseudonym(value: str, actor: str, pseudonym: str) -> str:
    """The value an address column beside the subject's id gets."""
    if value in (actor, pseudonym):
        # the account id in place of the address (``or admin_id``)
        return pseudonym
    if is_pseudonym(value):
        # rewritten already (an address has an ``@``: never 64 hex)
        return value
    return erasure_pseudonym(value)


def _column(row: Any, key: str) -> Any:
    return row[key] if isinstance(row, Mapping) else getattr(row, key)


def cancels_request(row: Any, subjects: Mapping[str, str]) -> bool:
    """The request ``row`` is still pending and the subject initiated it:
    the erasure cancels it (see the module docstring). A request that only
    targets the subject stays: its approval finds no account and is refused."""
    return (
        _column(row, "status") == FORCE_TRANSFER_STATUS_PENDING
        and _column(row, ForceTransferRequest.initiated_by_user_id.key) in subjects
    )


def force_transfer_changes(row: Any, subjects: Mapping[str, str]) -> dict[str, str]:
    """The columns of one request ``row`` (a mapping or an object with the
    columns as attributes) that change, with their new values. ``subjects``
    maps each value naming the subject to its pseudonym (``subject_ids``)."""

    def value(key: str) -> Any:
        return _column(row, key)

    changes: dict[str, str] = {}
    for column in FORCE_TRANSFER_ID_COLUMNS:
        current = value(column.key)
        if current in subjects and subjects[current] != current:
            changes[column.key] = subjects[current]
    for actor_column, email_column in FORCE_TRANSFER_ACTOR_COLUMNS:
        actor = value(actor_column.key)
        email = value(email_column.key)
        if actor not in subjects or email is None:
            continue
        rewritten = _address_pseudonym(email, actor, subjects[actor])
        if rewritten != email:
            changes[email_column.key] = rewritten
    return changes


async def erase_force_transfer_requests(
    db: AsyncSession,
    subjects: Mapping[str, str],
    *,
    dry_run: bool = False,
    live_account_ids_stay: bool = False,
) -> int:
    """Rewrite the subject's values on every request that names them, and
    cancel the pending requests the subject initiated (``cancels_request``),
    in the caller's transaction. The rows are locked in id order first (not
    on a dry run, which only counts).

    Args:
        db: The session.
        subjects: ``subject_ids``' map.
        dry_run: Count the rows that would change; write and lock nothing.
        live_account_ids_stay: The re-run (``cli.reprocess_erasures``): a raw
            account id in ``subjects`` that a user row has now is left out
            (the account signed up again after the run read the orphaned ids
            at its start: the rows are the new account's). Checked here, in
            the transaction that writes, like the audit rows' re-check, after
            the rows are locked. Never for the live erasure, whose subject's
            user row is deleted later in the same transaction.

    Returns:
        The rows changed (would change).
    """
    if not subjects:
        return 0
    values = sorted(subjects)
    stmt = (
        select(*_READ_COLUMNS)
        .where(or_(*(column.in_(values) for column in FORCE_TRANSFER_ID_COLUMNS)))
        .order_by(ForceTransferRequest.id)
    )
    if not dry_run:
        stmt = stmt.with_for_update()
    rows = (await db.execute(stmt)).all()
    if live_account_ids_stay:
        # After the row locks: a request that names an account id signed up
        # again was committed after that account's user row (the target and
        # the acting admin are key-share-locked and must exist when a request
        # is filed or decided, ``WorkspaceOwnershipService``), so every
        # locked row naming the new account finds it in use here.
        raw = [value for value, pseudonym in subjects.items() if value != pseudonym]
        if raw:
            live = set((await db.scalars(select(User.user_id).where(User.user_id.in_(raw)))).all())
            subjects = {value: p for value, p in subjects.items() if value not in live}
    changed = 0
    for row in rows:
        changes: dict[str, Any] = dict(force_transfer_changes(row, subjects))
        if cancels_request(row, subjects):
            changes["status"] = FORCE_TRANSFER_STATUS_CANCELLED
            changes["decided_at"] = utcnow()
        if not changes:
            continue
        changed += 1
        if not dry_run:
            await db.execute(
                update(ForceTransferRequest)
                .where(ForceTransferRequest.id == row.id)
                .values(changes)
                .execution_options(synchronize_session=False)
            )
    return changed


async def orphaned_force_transfer_subs(
    db: AsyncSession, pseudonyms: Collection[str]
) -> dict[str, str]:
    """The raw account ids among the id columns whose pseudonym is one of
    ``pseudonyms`` and that no user row has, by pseudonym (the re-run's
    lookup, ``cli.reprocess_erasures``). A value that is itself one of
    ``pseudonyms`` is not hashed again (a raw IdP subject may be 64 hex too,
    so shape alone does not exclude it); an account id in use again is the
    new account's and never returned."""
    if not pseudonyms:
        return {}
    candidates = union(
        *(
            select(column.label("sub")).where(column.is_not(None))
            for column in FORCE_TRANSFER_ID_COLUMNS
        )
    ).subquery()
    rows = await db.execute(
        select(candidates.c.sub).where(~exists().where(User.user_id == candidates.c.sub))
    )
    found: dict[str, str] = {}
    for (sub,) in rows:
        if not sub or sub in pseudonyms:
            continue
        pseudonym = erasure_pseudonym(sub)
        if pseudonym in pseudonyms:
            found[pseudonym] = sub
    return found
