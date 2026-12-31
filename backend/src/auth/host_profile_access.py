"""Which host profiles an account may use (#3385).

One decision table, one reader in two forms (async, and sync for code that runs
in a worker thread) and one writer of ``account_host_profiles``.
The reader is asked through ``auth/session_grant.py`` only, and the writer is
called at the sites ``tests/auth/test_session_store_ratchet.py`` pins (#3388).
A profile is enabled only outside production (``HOST_PROFILES_ALLOW_ENABLED``,
``config/settings.py``); with none listed the reader answers from the settings
alone.

The table, first match decides ("additional" is any profile but ``default``):

1. ``default`` and no profile is configured: ``allow``;
2. an additional profile that is not the id of an enabled entry (unknown,
   listed but not enabled, not a string): ``refuse``;
3. a new account, ``default``: ``allow``;
4. a new account, an additional profile: ``allow`` when the entry has
   ``self_signup``, else ``refuse``;
5. the account has an ``active`` row for the profile: ``allow``;
6. the account has a row for the profile in any other state: ``refuse``;
7. the account has no row at all, ``default``: ``allow``;
8. the account has rows, none for ``default``: ``refuse`` for ``default``;
9. no row for the additional profile: ``start`` when the entry has
   ``self_start``, else ``refuse``;
10. the read failed: ``unavailable``.

The settings alone decide rows 1 to 4, so nothing is read for them.
"Configured" means listed, enabled or not: turning a profile off keeps the
restrictions of the accounts created on it. Every row of an account counts,
also one of a profile that is no longer configured. ``start`` is an outcome
only: the password sign-in and the start confirmation act on it (#3401),
every other caller refuses it.

Removing entries from the setting therefore has two different effects on an
account that only has rows of removed profiles. While another profile stays
listed it may use no host: its own profile is refused by row 2 and ``default``
by row 8. With no profile listed, row 1 answers before any row is read and the
account may use ``default``: emptying the setting opens the default profile to
every account. Both are pinned in the table test; ``docs/deployment.md`` tells
the operator.

The reader writes nothing of its own and the writer never commits. The rows:

- an account created on the default profile has no row; one created on an
  additional profile has that row (``signup``);
- when an account without rows gets an additional profile later, the
  ``default`` row (``implicit``) is written with it, in one statement, so "no
  row means the default profile only" stays true;
- an existing row is never changed: an ``ended`` one stays ended.
"""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import asynccontextmanager
from typing import Any, Literal

from sqlalchemy import Select, String, literal, select, union_all
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from auth.host_profile import configured_profiles
from config.host_profiles import DEFAULT_PROFILE_ID, HostProfile
from db.base import get_db
from models.account_host_profile import PROFILE_ACCESS_ACTIVE, AccountHostProfile, StartedVia
from utils.logger import get_logger

logger = get_logger(__name__)

AccessOutcome = Literal["allow", "start", "refuse", "unavailable"]

# ``implicit`` is written by the writer itself, never asked for.
_WRITABLE_VIA = ("signup", "start", "operator")


def _enabled_entry(profile_id: object, profiles: tuple[HostProfile, ...]) -> HostProfile | None:
    """The configured entry with this id, when it is enabled."""
    for profile in profiles:
        if profile.id == profile_id:
            return profile if profile.enabled else None
    return None


def _settled_by_settings(
    profile_id: object, profiles: tuple[HostProfile, ...], *, new_account: bool
) -> AccessOutcome | None:
    """Rows 1 to 4: what the settings alone decide; None when the rows decide."""
    if profile_id == DEFAULT_PROFILE_ID:
        return "allow" if not profiles or new_account else None
    entry = _enabled_entry(profile_id, profiles)
    if entry is None:
        return "refuse"
    if new_account:
        return "allow" if entry.self_signup else "refuse"
    return None


def _settled_by_rows(
    profile_id: str, profiles: tuple[HostProfile, ...], rows: Mapping[str, str]
) -> AccessOutcome:
    """Rows 5 to 9; ``rows`` maps the profile ids of the account's rows to their state."""
    if profile_id in rows:
        return "allow" if rows[profile_id] == PROFILE_ACCESS_ACTIVE else "refuse"
    if profile_id == DEFAULT_PROFILE_ID:
        return "refuse" if rows else "allow"
    entry = _enabled_entry(profile_id, profiles)
    return "start" if entry is not None and entry.self_start else "refuse"


def decide_host_profile_access(
    profile_id: str,
    profiles: tuple[HostProfile, ...],
    account_rows: Mapping[str, str] | None,
) -> AccessOutcome:
    """The decision table, pure (see the module docstring).

    Args:
        profile_id: The host profile asked for.
        profiles: The configured profiles, enabled or not.
        account_rows: Profile id -> state of every row of the account; None
            for a new account (there is no account yet).

    Returns:
        ``allow``, ``start`` or ``refuse``; never ``unavailable``, which is a
        failed read.
    """
    settled = _settled_by_settings(profile_id, profiles, new_account=account_rows is None)
    if settled is not None or account_rows is None:
        return settled or "refuse"
    return _settled_by_rows(profile_id, profiles, account_rows)


def _access_db() -> Any:
    """A short session of its own. Its own function: a test replaces it."""
    return asynccontextmanager(get_db)()


def _rows_statement(user_id: str) -> Select[str, str]:
    """The read of every row of the account: one statement for both readers."""
    return select(AccountHostProfile.host_profile, AccountHostProfile.state).where(
        AccountHostProfile.user_id == user_id
    )


async def _account_rows(db: AsyncSession, user_id: str) -> dict[str, str]:
    """Profile id -> state of every row of the account."""
    result = await db.execute(_rows_statement(user_id))
    return {row.host_profile: row.state for row in result.all()}


async def _read_rows(db: AsyncSession | None, user_id: str) -> dict[str, str]:
    if db is None:
        async with _access_db() as own:
            return await _account_rows(own, user_id)
    # A SAVEPOINT: a failed read must not poison the caller's transaction.
    async with db.begin_nested():
        return await _account_rows(db, user_id)


async def host_profile_access(
    user_id: str | None, host_profile: str, *, db: AsyncSession | None = None
) -> AccessOutcome:
    """Whether the account may use the host profile.

    Reads the account's rows only when the settings alone do not decide.

    Args:
        user_id: The account; None for a new one (there is no account yet).
        host_profile: The id of the host profile asked for.
        db: The caller's session, read inside a SAVEPOINT so a failed read
            leaves its transaction usable. What the caller has pending is
            flushed before that. Without it the read takes a short session of
            its own, closed before this returns.

    Returns:
        The outcome of the decision table; ``unavailable`` when the read
        failed. An account id that is empty or not a string is an existing
        account to rows 1 and 2, and ``refuse`` where its rows would decide.

    Raises:
        Exception: The flush of what the caller has pending failed. It is the
            caller's own error, and as after any failed flush its transaction
            has to be rolled back.
    """
    profiles = configured_profiles()
    settled = _settled_by_settings(host_profile, profiles, new_account=user_id is None)
    if settled is not None:
        return settled
    if not isinstance(user_id, str) or not user_id:
        return "refuse"
    if db is not None:
        # ``begin_nested`` would flush first anyway, but inside the ``try``:
        # the caller's failed write would then be answered as a failed read.
        await db.flush()
    try:
        rows = await _read_rows(db, user_id)
    except Exception as exc:
        logger.error("host_profile_access_read_failed", error_type=type(exc).__name__)
        return "unavailable"
    return _settled_by_rows(host_profile, profiles, rows)


def host_profile_access_sync(user_id: str, host_profile: str, *, db: Session) -> AccessOutcome:
    """The sync form of :func:`host_profile_access` for an existing account.

    For code that runs in a worker thread on a synchronous session (#3407).
    The same decision table and the same read, inside a SAVEPOINT on ``db`` so
    a failed read leaves the caller's transaction usable; what the caller has
    pending is flushed before that. It never opens a session of its own.

    Returns:
        The outcome of the decision table; ``unavailable`` when the read failed.

    Raises:
        Exception: The flush of what the caller has pending failed.
    """
    profiles = configured_profiles()
    settled = _settled_by_settings(host_profile, profiles, new_account=False)
    if settled is not None:
        return settled
    if not isinstance(user_id, str) or not user_id:
        return "refuse"
    db.flush()
    try:
        with db.begin_nested():
            result = db.execute(_rows_statement(user_id))
            rows = {row.host_profile: row.state for row in result.all()}
    except Exception as exc:
        logger.error("host_profile_access_read_failed", error_type=type(exc).__name__)
        return "unavailable"
    return _settled_by_rows(host_profile, profiles, rows)


def _row(user_id: str, profile_id: str, via: str) -> Any:
    # Typed literals: the driver cannot infer the type of a bare parameter in
    # a SELECT list.
    return select(
        literal(user_id, String(255)),
        literal(profile_id, String(64)),
        literal(PROFILE_ACCESS_ACTIVE, String(16)),
        literal(via, String(16)),
    )


def _insert_statement(user_id: str, profile_id: str, via: str) -> Any:
    """The writer's one statement; returns the profile ids it wrote."""
    rows = _row(user_id, profile_id, via)
    if profile_id != DEFAULT_PROFILE_ID and via != "signup":
        no_row_yet = ~(
            select(AccountHostProfile.id).where(AccountHostProfile.user_id == user_id).exists()
        )
        rows = union_all(_row(user_id, DEFAULT_PROFILE_ID, "implicit").where(no_row_yet), rows)
    return (
        pg_insert(AccountHostProfile)
        .from_select(["user_id", "host_profile", "state", "started_via"], rows)
        .on_conflict_do_nothing(index_elements=["user_id", "host_profile"])
        .returning(AccountHostProfile.host_profile)
    )


async def add_account_host_profile(
    db: AsyncSession, user_id: str, host_profile: str, *, via: StartedVia
) -> bool:
    """Write the account's row for the host profile. The only writer.

    Never commits: the caller commits the row together with what it belongs
    to. For ``start`` and ``operator`` toward an additional profile, an account
    without any row gets the ``default`` row (``implicit``) in the same
    statement. An existing row is left as it is, whatever its state.

    Args:
        db: The caller's session.
        user_id: The account. The foreign key refuses one that does not
            exist (the caller's ``IntegrityError``).
        host_profile: ``default`` or the id of a configured entry, enabled or
            not.
        via: ``signup`` (the account is created on the profile), ``start``
            (the account starts it itself) or ``operator``; the ``default``
            profile takes ``operator`` only.

    Returns:
        True when this call wrote the row; False when there was one already.

    Raises:
        ValueError: ``via``, the account id or the profile is not accepted.
            Raised before any statement.
    """
    if via not in _WRITABLE_VIA:
        raise ValueError("via must be one of: " + ", ".join(_WRITABLE_VIA))
    if not isinstance(user_id, str) or not user_id:
        raise ValueError("An account id is required")
    if host_profile == DEFAULT_PROFILE_ID:
        if via != "operator":
            raise ValueError("Only an operator adds the default profile to an account")
    elif not any(profile.id == host_profile for profile in configured_profiles()):
        raise ValueError("Unknown host profile")
    result = await db.execute(_insert_statement(user_id, host_profile, via))
    return host_profile in set(result.scalars().all())
