"""Hold the live author before quota/context locks; reject stale erased auth."""

from collections.abc import Collection, Sequence
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.system_admin_mode import OPERATOR_PRINCIPAL_PREFIX
from models.auth import User
from services.erasure_details import erasure_pseudonym, erasure_request_pseudonyms
from utils.exceptions import ActingAdminGoneError, NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)


async def hold_remember_author(db: AsyncSession, user_id: str) -> None:
    # FOR KEY SHARE conflicts with erasure's user FOR UPDATE/DELETE. Inserts
    # finish before erasure captures UUID scopes, or see the user gone.
    live = await db.scalar(
        select(User.id).where(User.user_id == user_id).with_for_update(read=True, key_share=True)
    )
    if live is not None:
        return
    # Existing internal/non-user writers remain supported. A pseudonym is an
    # intentional workspace-content author; it must never be mistaken for the
    # raw subject whose hash happens to have the same 64-hex shape.
    subjects = frozenset((await erasure_request_pseudonyms(db)).values())
    erased = erasure_pseudonym(user_id) in subjects
    if erased:
        raise NotFoundException("User")


def account_ids(*user_ids: str | None) -> set[str]:
    """The values among ``user_ids`` that name an account. A service-mode
    operator (``operator:<address>``, #2767) has no user row, and no account
    may carry that prefix (``RESERVED_USER_ID_PREFIXES``)."""
    return {u for u in user_ids if u and not u.startswith(OPERATOR_PRINCIPAL_PREFIX)}


async def key_share_accounts(db: AsyncSession, user_ids: Collection[str]) -> set[str]:
    """Key-share-lock the user rows of ``user_ids`` in id order, in one
    statement; returns the ones that exist.

    Users first (#3176, #3198): an account erasure holds its subject's row
    ``FOR UPDATE`` from its first step to its commit, and rewrites
    ``audit_logs`` in that transaction; ``FOR KEY SHARE`` conflicts with it
    (and with the ``DELETE`` of the row). A caller that takes these before
    its other locks either waits for that erasure's commit, holding nothing
    it needs, and then finds the row gone, or makes the erasure wait for its
    own commit, after which the erasure rewrites what it wrote.
    """
    if not user_ids:
        return set()
    return set(
        (
            await db.execute(
                select(User.user_id)
                .where(User.user_id.in_(set(user_ids)))
                .order_by(User.user_id)
                .with_for_update(read=True, key_share=True)
            )
        ).scalars()
    )


def refuse_gone_actor(
    actor: str | None, locked: Collection[str], *, error_code: str = "SYSADMIN-005"
) -> None:
    """Refuse an acting admin whose account is gone (#3176, #3198).

    The admin passed ``require_admin`` before their account erasure
    committed; their user row, locked by the caller in this transaction
    (``locked``: the user ids that lock returned), is gone now. Writing
    their raw id and address into an audit row after the erasure rewrote
    ``audit_logs`` would leave them there. An operator principal has no
    account and is never refused here.

    Raises:
        ActingAdminGoneError: 401 ``error_code`` (``SYSADMIN-005``; the
            force-transfer routes ``WS-OWNER-003``).
    """
    if account_ids(actor) - set(locked):
        logger.warning("acting_admin_account_gone", error_code=error_code)
        raise ActingAdminGoneError(error_code=error_code)


async def hold_recorded_account(db: AsyncSession, user_id: str) -> str:
    """The value to record for ``user_id`` in a row written now: the id,
    its user row key-share-locked to the commit, or the erasure pseudonym
    of an account erased meanwhile (#3206).

    For a write that must not be refused when the account it names is gone
    (an erasure's own audit row naming the admin who filed it). The lock is
    the transaction's first, as in ``key_share_accounts``: an erasure of
    the account either committed before it (the row is gone and its
    request records the erasure: the pseudonym, the derivation that
    erasure used) or waits for this commit and then rewrites the value
    (``AUDIT_SUBJECT_METADATA_KEYS``). An id with no user row and no
    erasure (never an account, or deleted without erasure, whose other
    rows keep the raw id too) and an ``operator:`` principal are recorded
    as they are.
    """
    if not account_ids(user_id) or await key_share_accounts(db, {user_id}):
        return user_id
    pseudonym = erasure_pseudonym(user_id)
    # Read after the lock: the erasure deletes the row and marks its request
    # (``deleted_data_summary.postgres``) in one transaction.
    if pseudonym in set((await erasure_request_pseudonyms(db)).values()):
        return pseudonym
    return user_id


async def hold_acting_admin(
    db: AsyncSession, actor: str | None, *, error_code: str = "SYSADMIN-005"
) -> None:
    """Key-share-lock the acting admin's user row to the commit, or refuse.

    For an admin write that records its actor (``audit_logs.user_id`` /
    ``user_email``, or another actor column): call it in the transaction
    that writes the row, before it commits. Where it goes in that
    transaction follows the global lock order
    (``tests/integration/test_erasure_lock_order_db.py``): before the other
    row locks, except after a live workspace row the transaction waits on
    and after a waited owner slot lock (a transaction holding a ``users`` row
    waits on neither). A path whose first lock statement already takes
    ``users`` rows takes the actor in that statement instead and calls
    ``refuse_gone_actor`` (``SystemAdminService``, the force transfers, the
    workspace slot bonus).

    Erasure holds its subject's row ``FOR UPDATE`` from its first step: the
    caller either waits for that commit and is refused, or holds the row
    first and the erasure waits, then rewrites the row the caller wrote.

    Raises:
        ActingAdminGoneError: The actor's account is gone (401).
    """
    refuse_gone_actor(
        actor, await key_share_accounts(db, account_ids(actor)), error_code=error_code
    )


async def lock_merge_contexts(db: AsyncSession, context_ids: Sequence[UUID]) -> None:
    from models.auth import Context

    # NO KEY UPDATE lets erasure's child FK checks take KEY SHARE while a
    # merge waits for its source rows. Contexts always precede memory locks.
    await db.execute(
        select(Context)
        .where(Context.id.in_(context_ids))
        .order_by(Context.id)
        .with_for_update(key_share=True)
        .execution_options(populate_existing=True)
    )
