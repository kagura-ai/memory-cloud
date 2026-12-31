"""Terms-of-service acceptance (Issue #1665).

One setting, ``TERMS_VERSION``, names the current terms version. Empty means the
feature is off: :func:`current_terms_version` returns ``None`` and every caller
treats that as "nothing to enforce, nothing to record" — sign-in behaves exactly
as it did before #1665.

With a version set:

- a new OAuth account is created only when the sign-up carries that version
  (enforced in ``api/routes/auth.py`` before the signup gate runs);
- every sign-in that carries it, and the in-app re-acceptance, records a row in
  ``terms_acceptances`` plus a ``terms.accepted`` audit row — but only when the
  user's latest accepted version is not already the current one, so repeated
  sign-ins do not pile up identical rows;
- ``GET /auth/me`` reports ``terms_acceptance_required`` for a user whose latest
  accepted version differs, and the web UI asks them to accept.

An acceptance belongs to one terms document (#3385): the deployment's own
(``host_profile`` NULL) or that of a host profile. A call that passes no
profile reads and writes the deployment's own;
:meth:`TermsService.acceptance_required` asks about the document of the profile
it is given, and about that one without a profile.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.host_profile import profile_entry, stored_profile
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from models.auth import AuditLog, User
from models.terms import TermsAcceptance, TermsAcceptanceSource
from utils.exceptions import NotFoundException
from utils.logger import get_logger

logger = get_logger(__name__)

TERMS_ACCEPTED_ACTION = "terms.accepted"


def current_terms_version() -> str | None:
    """The configured terms version, or ``None`` when the feature is off."""
    return get_settings().terms_version or None


def profile_terms_version(host_profile: str | None) -> str | None:
    """The terms version of a host profile's own document, or None when it has none.

    The deployment's ``TERMS_VERSION`` for None or the default profile; for an
    additional profile the ``terms_version`` of its enabled entry (empty: None).
    No I/O.
    """
    if host_profile is None or host_profile == DEFAULT_PROFILE_ID:
        return current_terms_version()
    entry = profile_entry(host_profile)
    return (entry.terms_version or None) if entry is not None else None


@dataclass(frozen=True)
class RecordResult:
    """What :meth:`TermsService.record` did.

    Attributes:
        version: The version now on the user's newest row.
        recorded: False when that version was already the newest one, so no
            row (and no audit row) was written.
    """

    version: str
    recorded: bool


class TermsService:
    """Read and append a user's terms-acceptance history."""

    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def latest_version(self, user_id: str, host_profile: str | None = None) -> str | None:
        """The version on the user's newest acceptance of one terms document.

        Args:
            user_id: The user.
            host_profile: The host profile whose document is asked about;
                None or ``default`` is the deployment's own document (rows
                whose ``host_profile`` is NULL).

        Returns:
            The version, or None when the user accepted no version of it.

        Raises:
            ValueError: ``host_profile`` is not a profile id.
        """
        result = await self.db.execute(
            select(TermsAcceptance.version)
            .where(
                TermsAcceptance.user_id == user_id,
                TermsAcceptance.host_profile.is_not_distinct_from(stored_profile(host_profile)),
            )
            .order_by(TermsAcceptance.accepted_at.desc(), TermsAcceptance.id.desc())
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def _lock_user(self, user_id: str, *, stored: str | None) -> None:
        """Row-lock the user for the rest of the transaction.

        Raises:
            NotFoundException: No ``users`` row (e.g. a session whose account is
                gone) — the acceptance would violate the foreign key anyway.
                With a ``stored`` profile it does not name the account: an
                additional host profile never answers the account id (#3402).
        """
        locked = await self.db.scalar(
            select(User.user_id).where(User.user_id == user_id).with_for_update()
        )
        if locked is None:
            raise NotFoundException("User", user_id if stored is None else None)

    async def acceptance_required(self, user_id: str, host_profile: str | None = None) -> bool:
        """True when the profile's document has a version and the user has not accepted it."""
        current = profile_terms_version(host_profile)
        if current is None:
            return False
        return await self.latest_version(user_id, host_profile) != current

    async def record(
        self,
        *,
        user_id: str,
        user_email: str,
        version: str,
        source: TermsAcceptanceSource,
        ip_address: str | None = None,
        user_agent: str | None = None,
        host_profile: str | None = None,
    ) -> RecordResult:
        """Append an acceptance of ``version`` and its audit row, then commit.

        Idempotent per version and terms document: when ``version`` is already
        the user's newest accepted version of the document of ``host_profile``
        (None or ``default``: the deployment's own) nothing is written. The
        caller decides whether ``version`` is acceptable (it must be the current
        one); this method does not read the setting.

        The check and the insert are serialized per user by a row lock on the
        ``users`` row (``SELECT ... FOR UPDATE``, the beta-invite pattern), so two
        concurrent sign-ins cannot both see "not yet accepted" and append two
        rows and two audit rows. The loser waits for the winner's commit, then
        re-reads and finds the version already recorded.

        The audit row names the version only — ``user_metadata`` never carries
        anything the browser sent besides it.

        Raises:
            ValueError: ``host_profile`` is not a profile id (before the lock).
            NotFoundException: No ``users`` row.
        """
        stored = stored_profile(host_profile)
        await self._lock_user(user_id, stored=stored)
        if await self.latest_version(user_id, host_profile) == version:
            # Release the row lock (ends the transaction; nothing was written).
            await self.db.commit()
            return RecordResult(version=version, recorded=False)

        # Client-side id so the audit row can name the acceptance before flush.
        acceptance = TermsAcceptance(
            id=uuid.uuid4(), user_id=user_id, version=version, source=source
        )
        acceptance.host_profile = stored
        self.db.add(acceptance)
        self.db.add(
            AuditLog(
                user_email=user_email,
                user_id=user_id,
                action=TERMS_ACCEPTED_ACTION,
                resource=f"terms_acceptance:{acceptance.id}",
                user_metadata={"version": version},
                ip_address=ip_address,
                user_agent=user_agent,
            )
        )
        await self.db.commit()
        logger.info("terms_accepted", user_id=user_id, version=version, source=source)
        return RecordResult(version=version, recorded=True)

    def stage_initial_acceptance(
        self,
        *,
        user_id: str,
        user_email: str,
        version: str,
        source: TermsAcceptanceSource,
        ip_address: str | None = None,
        user_agent: str | None = None,
        host_profile: str | None = None,
    ) -> None:
        """Stage an acceptance the caller commits with its own writes (#1734).

        For a path that creates the ``users`` row and must commit it together
        with the acceptance, the gate's writes and the audit row, or not at
        all: the email sign-up completion, and a provider sign-in that creates
        the account on an additional host profile (#3389). Also the acceptance
        of an account that starts a host profile (#3401): the caller holds the
        row lock of the account then. Never commits, takes no lock and makes
        no "already accepted" check: a new account is not yet visible to
        anyone else, and a start is an acceptance of its own. For a new
        account the caller flushes the ``User`` first (the acceptance's
        foreign key).
        ``host_profile`` as in :meth:`record` (#3385).
        """
        acceptance = TermsAcceptance(
            id=uuid.uuid4(), user_id=user_id, version=version, source=source
        )
        acceptance.host_profile = stored_profile(host_profile)
        self.db.add(acceptance)
        self.db.add(
            AuditLog(
                user_email=user_email,
                user_id=user_id,
                action=TERMS_ACCEPTED_ACTION,
                resource=f"terms_acceptance:{acceptance.id}",
                user_metadata={"version": version},
                ip_address=ip_address,
                user_agent=user_agent,
            )
        )
