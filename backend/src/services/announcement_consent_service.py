"""Announcement-email consent (Issue #2761).

Whether a person wants announcement emails (new features, product news) is an
explicit, recorded answer:

- ``ANNOUNCEMENT_EMAILS_ENABLED`` (default off) decides whether the deployment
  offers them. While it is off nobody is asked, nobody can opt in and
  :func:`select_announcement_recipients` selects nobody; turning the setting
  OFF in account settings and the unsubscribe link keep working.
- Every answer is a row in ``announcement_email_consents`` (append-only; the
  newest row is the current answer). Sources: ``signup`` (the unchecked-by-
  default sign-up checkbox, new accounts only), ``settings`` (the toggle in
  account settings), ``unsubscribe_link`` (the link in an announcement
  email, see ``auth/announcement_unsubscribe.py``) and ``prompt`` (#3264).
- The one-time prompt (#3264): while the feature is on, a web session of an
  account with no consent row that has not closed the prompt yet is asked once
  (:func:`announcement_prompt_version`, read by ``/auth/me``). Its answer is
  recorded with :func:`record_prompt_outcome`: "yes" and "no" append a row
  with source ``prompt`` while the account has none; a prompt still on screen
  after an answer elsewhere records only a "no" that withdraws a "yes";
  closing it without an answer appends nothing. Every outcome sets
  ``users.announcement_prompt_seen_at``, so the prompt is not shown again on
  any device. Nothing is ever recorded for an account that did not answer.
- The wording version is a code constant, bumped in the same change as the
  consent copy in the message catalogs.

ANY CODE THAT SENDS ANNOUNCEMENT EMAIL must pick its recipients with
:func:`select_announcement_recipients`, right before each batch, and put the
recipient's ``list_unsubscribe_headers`` on the message and its
``unsubscribe_page_url`` in the body. Service notices (invitations, password,
security, capacity, erasure) never consult this module and keep being sent.

Sign-up paths (the OAuth callbacks today, the email sign-up form later) write
the sign-up answer only in the transaction that creates the ``users`` row,
after their admission decision, with :func:`resolve_signup_consent` and
:func:`new_consent_row`. A sign-up that meets an existing account writes
nothing. An email sign-up keeps the answer server-side until the address is
verified (it never travels in the verification link); the recipient helper's
``email_verified_at`` filter is what keeps mail away from an unverified
address.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Final, Literal, get_args

from sqlalchemy import exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from auth.announcement_unsubscribe import (
    UnsubscribeClaim,
    build_unsubscribe_headers,
    unsubscribe_page_url,
)
from config.settings import get_settings
from models.announcement_consent import (
    ANNOUNCEMENT_CONSENT_SOURCES,
    AnnouncementConsentSource,
    AnnouncementEmailConsent,
)
from models.auth import User
from models.erasure import STATUS_COOLING_OFF, STATUS_IN_PROGRESS, STATUS_PENDING, ErasureRequest
from utils.datetime import utcnow
from utils.exceptions import NotFoundException

__all__ = [
    "ANNOUNCEMENT_CONSENT_WORDING_VERSION",
    "AnnouncementConsentSource",
    "AnnouncementRecipient",
    "ConsentRecordResult",
    "ConsentState",
    "PromptAnswer",
    "PromptOutcome",
    "SignupAnnouncementConsent",
    "announcement_emails_enabled",
    "announcement_prompt_version",
    "apply_unsubscribe",
    "current_announcement_consent",
    "current_consent_wording_version",
    "new_consent_row",
    "record_announcement_consent",
    "record_prompt_outcome",
    "resolve_signup_consent",
    "select_announcement_recipients",
]

# The version of the consent copy (``announcementEmails.optIn``,
# ``announcementEmails.prompt.*`` and ``profile.announcementEmails.*`` in the
# message catalogs). Bump it in the same change as the copy; a "yes" records
# the version the person saw.
ANNOUNCEMENT_CONSENT_WORDING_VERSION: Final = "2026-11"

# What the one-time prompt reports: an answer, or closed without one (#3264).
PromptAnswer = Literal["yes", "no", "dismissed"]
_PROMPT_ANSWERS: Final = frozenset(get_args(PromptAnswer))

# Erasure requests in these states exclude a user from announcements.
_ACTIVE_ERASURE_STATUSES: Final = (STATUS_PENDING, STATUS_COOLING_OFF, STATUS_IN_PROGRESS)


def announcement_emails_enabled() -> bool:
    """Whether the deployment offers announcement emails."""
    return bool(get_settings().announcement_emails_enabled)


def current_consent_wording_version() -> str | None:
    """The consent copy version to show and send back, or ``None`` while off."""
    if not announcement_emails_enabled():
        return None
    return ANNOUNCEMENT_CONSENT_WORDING_VERSION


@dataclass(frozen=True)
class SignupAnnouncementConsent:
    """The answer a sign-up carried: the box was shown with this copy."""

    value: bool
    wording_version: str


def resolve_signup_consent(
    value: object, wording_version: object
) -> SignupAnnouncementConsent | None:
    """The sign-up answer to record, or ``None`` to record nothing.

    ``None`` unless the feature is on, ``value`` is a real bool and
    ``wording_version`` is the current version (a page loaded before a copy
    change records nothing rather than a version the person did not see).
    Never raises: an absent or invalid value never blocks a sign-up.
    """
    current = current_consent_wording_version()
    if current is None:
        return None
    if type(value) is not bool:
        return None
    if not isinstance(wording_version, str) or wording_version != current:
        return None
    return SignupAnnouncementConsent(value=value, wording_version=current)


def _check_row(value: bool, source: str, wording_version: str | None) -> None:
    if source not in ANNOUNCEMENT_CONSENT_SOURCES:
        raise ValueError(f"unknown announcement consent source: {source!r}")
    if value and not wording_version:
        raise ValueError("an opt-in must name the wording version the person saw")


def new_consent_row(
    *,
    user_id: str,
    value: bool,
    source: AnnouncementConsentSource,
    wording_version: str | None,
) -> AnnouncementEmailConsent:
    """An unsaved history row (pure builder, no I/O).

    For a transaction that is creating the user: the caller ``add``s it next to
    the new ``users`` row and commits both together.

    Raises:
        ValueError: ``value`` is true without a ``wording_version``, or
            ``source`` is not one of the three sources.
    """
    _check_row(value, source, wording_version)
    return AnnouncementEmailConsent(
        user_id=user_id,
        value=value,
        source=source,
        wording_version=wording_version,
    )


@dataclass(frozen=True)
class ConsentState:
    """The newest history row of one user."""

    value: bool
    source: str
    wording_version: str | None
    recorded_at: datetime


async def current_announcement_consent(session: AsyncSession, user_id: str) -> ConsentState | None:
    """The user's newest answer, or ``None`` when they never answered."""
    row = (
        await session.execute(
            select(
                AnnouncementEmailConsent.value,
                AnnouncementEmailConsent.source,
                AnnouncementEmailConsent.wording_version,
                AnnouncementEmailConsent.recorded_at,
            )
            .where(AnnouncementEmailConsent.user_id == user_id)
            .order_by(AnnouncementEmailConsent.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return ConsentState(
        value=row.value,
        source=row.source,
        wording_version=row.wording_version,
        recorded_at=row.recorded_at,
    )


@dataclass(frozen=True)
class ConsentRecordResult:
    """What :func:`record_announcement_consent` did.

    Attributes:
        state: The user's newest answer after the call.
        recorded: False when the answer was already the newest one, so no row
            was written.
    """

    state: ConsentState
    recorded: bool


async def _append(
    session: AsyncSession,
    *,
    user_id: str,
    value: bool,
    source: AnnouncementConsentSource,
    wording_version: str | None,
) -> ConsentState:
    """Append one row and return it as the newest answer. Flushes."""
    row = new_consent_row(
        user_id=user_id, value=value, source=source, wording_version=wording_version
    )
    session.add(row)
    await session.flush()
    await session.refresh(row, attribute_names=["recorded_at"])
    return ConsentState(
        value=row.value,
        source=row.source,
        wording_version=row.wording_version,
        recorded_at=row.recorded_at,
    )


async def _append_if_changed(
    session: AsyncSession,
    *,
    user_id: str,
    value: bool,
    source: AnnouncementConsentSource,
    wording_version: str | None,
) -> ConsentRecordResult:
    """Append a row unless the newest one already says the same.

    "The same": the same value and, for a "yes", the same wording version (a
    "yes" to newer copy is recorded again). A "no" stores no wording version.
    The caller holds the users-row lock. Flushes; never commits.
    """
    current = await current_announcement_consent(session, user_id)
    unchanged = current is not None and current.value == value
    if unchanged and value and current is not None and current.wording_version != wording_version:
        unchanged = False
    if unchanged and current is not None:
        return ConsentRecordResult(state=current, recorded=False)

    state = await _append(
        session,
        user_id=user_id,
        value=value,
        source=source,
        wording_version=wording_version if value else None,
    )
    return ConsentRecordResult(state=state, recorded=True)


async def record_announcement_consent(
    session: AsyncSession,
    *,
    user_id: str,
    value: bool,
    source: AnnouncementConsentSource,
    wording_version: str | None,
) -> ConsentRecordResult:
    """Record an answer for an existing user. Flushes; the caller commits.

    Serialized per user by a row lock on the ``users`` row (``SELECT ... FOR
    UPDATE``, as ``TermsService``), so two concurrent changes cannot both read
    the same newest row and append in the wrong order. A withdrawal stores no
    wording version. Idempotent: an unchanged answer writes nothing.

    Not for a transaction that is creating the user: use
    :func:`new_consent_row` there (this function's reads would autoflush the
    pending ``users`` insert).

    Raises:
        ValueError: ``value`` is true without a ``wording_version``.
        NotFoundException: No ``users`` row (the account is gone).
    """
    _check_row(value, source, wording_version)
    locked = await session.scalar(
        select(User.user_id).where(User.user_id == user_id).with_for_update()
    )
    if locked is None:
        raise NotFoundException("User", user_id)
    return await _append_if_changed(
        session, user_id=user_id, value=value, source=source, wording_version=wording_version
    )


async def announcement_prompt_version(session: AsyncSession, user: User) -> str | None:
    """The wording version when this account should be asked once, else ``None``.

    Non-``None`` only while the feature is on, the account has not closed the
    prompt (``announcement_prompt_seen_at`` is NULL) and it has no consent row
    at all (an answer from sign-up, settings or the link means it was asked).
    No statement runs while the feature is off or once the prompt was closed;
    otherwise one ``EXISTS`` on the ``(user_id, id)`` index. That includes an
    account that answered elsewhere and never saw the prompt: the stamp
    records only the prompt, so such an account keeps paying this lookup.
    """
    version = current_consent_wording_version()
    if version is None or user.announcement_prompt_seen_at is not None:
        return None
    answered = await session.scalar(
        select(exists().where(AnnouncementEmailConsent.user_id == user.user_id))
    )
    return None if answered else version


@dataclass(frozen=True)
class PromptOutcome:
    """What :func:`record_prompt_outcome` did.

    Attributes:
        state: The user's newest answer after the call (``None`` when the
            prompt was closed without an answer and none was ever recorded).
        recorded: True when a consent row was written.
    """

    state: ConsentState | None
    recorded: bool


async def record_prompt_outcome(
    session: AsyncSession,
    *,
    user_id: str,
    answer: PromptAnswer,
    wording_version: str | None,
) -> PromptOutcome:
    """Record how the one-time prompt was closed. Flushes; the caller commits.

    ``yes`` / ``no`` append a row with source ``prompt`` while the account has
    no consent row. A prompt still on screen after an answer from sign-up,
    settings, the link or another tab's prompt records a ``no`` only when it
    withdraws a current "yes" (a refusal always takes effect, as turning the
    setting off and the unsubscribe link do); any other late answer records
    nothing and reports the current one. A "no" keeps ``wording_version``
    (the copy the prompt showed; ``None`` when the caller could not confirm it
    was the current copy). ``dismissed`` writes no consent row. Every outcome
    sets ``users.announcement_prompt_seen_at`` if it is not set yet (the first
    close wins), so the prompt is not shown again.

    Whether a "yes" may be recorded (feature on, current wording) is the
    caller's check. Serialized per user by the same ``users`` row lock as
    :func:`record_announcement_consent`.

    Raises:
        ValueError: An unknown ``answer``, or ``yes`` without a
            ``wording_version``.
        NotFoundException: No ``users`` row (the account is gone).
    """
    if answer not in _PROMPT_ANSWERS:
        raise ValueError(f"unknown prompt answer: {answer!r}")
    if answer != "dismissed":
        _check_row(answer == "yes", "prompt", wording_version)
    locked = await session.scalar(
        select(User.user_id).where(User.user_id == user_id).with_for_update()
    )
    if locked is None:
        raise NotFoundException("User", user_id)

    current = await current_announcement_consent(session, user_id)
    # A first answer, or a "no" that withdraws a "yes" given meanwhile.
    records = answer != "dismissed" and (current is None or (answer == "no" and current.value))
    if not records:
        outcome = PromptOutcome(state=current, recorded=False)
    else:
        state = await _append(
            session,
            user_id=user_id,
            value=answer == "yes",
            source="prompt",
            wording_version=wording_version,
        )
        outcome = PromptOutcome(state=state, recorded=True)

    await session.execute(
        update(User)
        .where(User.user_id == user_id, User.announcement_prompt_seen_at.is_(None))
        .values(announcement_prompt_seen_at=utcnow())
    )
    return outcome


async def apply_unsubscribe(session: AsyncSession, claim: UnsubscribeClaim) -> bool:
    """Turn announcement emails off for the account a valid token names.

    Does nothing (returns False) when no ``users`` row matches BOTH the row id
    and the ``user_id`` of the token — an erased account, or a later account
    that reuses the subject — or when the setting is already off. Can change
    nothing else. Flushes; the caller commits.
    """
    locked = await session.scalar(
        select(User.user_id)
        .where(User.id == claim.account_id, User.user_id == claim.user_id)
        .with_for_update()
    )
    if locked is None:
        return False
    result = await _append_if_changed(
        session,
        user_id=claim.user_id,
        value=False,
        source="unsubscribe_link",
        wording_version=None,
    )
    return result.recorded


@dataclass(frozen=True)
class AnnouncementRecipient:
    """One person who asked for announcement emails, with the opt-out material.

    Attributes:
        user_id: The account's user ID.
        email: The verified address to send to.
        locale: The account's UI language (``en`` / ``ja``).
        list_unsubscribe_headers: ``List-Unsubscribe`` + ``List-Unsubscribe-
            Post`` for this recipient; put them on the message as they are.
        unsubscribe_page_url: The unsubscribe link for the message body.
    """

    user_id: str
    email: str
    locale: str
    list_unsubscribe_headers: dict[str, str] = field(compare=False, repr=False)
    unsubscribe_page_url: str = field(compare=False, repr=False)


async def select_announcement_recipients(
    session: AsyncSession, *, after_user_id: str | None = None, limit: int = 500
) -> list[AnnouncementRecipient]:
    """THE way to pick announcement recipients: who asked for them, now.

    Returns only users whose newest consent row is "on", whose address is
    verified (``email_verified_at`` set) and not a local CLI address
    (``@local``), and who have no erasure request pending, cooling off or in
    progress. Nobody while ``ANNOUNCEMENT_EMAILS_ENABLED`` is off. Ordered by
    ``user_id`` and paged by keyset: pass the last ``user_id`` of a page as
    ``after_user_id`` to get the next one.

    Call it right before each batch is sent: a person who withdraws between
    selection and sending must not get the email. Service notices never use
    this helper.
    """
    if not announcement_emails_enabled() or limit <= 0:
        return []

    newest = (
        select(AnnouncementEmailConsent.user_id, AnnouncementEmailConsent.value)
        .distinct(AnnouncementEmailConsent.user_id)
        .order_by(AnnouncementEmailConsent.user_id, AnnouncementEmailConsent.id.desc())
        .subquery("newest_consent")
    )
    active_erasure = (
        select(ErasureRequest.id)
        .where(
            ErasureRequest.user_id == User.user_id,
            ErasureRequest.status.in_(_ACTIVE_ERASURE_STATUSES),
        )
        .exists()
    )
    stmt = (
        select(User.id, User.user_id, User.email, User.locale)
        .join(newest, newest.c.user_id == User.user_id)
        .where(
            newest.c.value.is_(True),
            User.email_verified_at.is_not(None),
            ~func.lower(func.trim(User.email)).like("%@local"),
            ~active_erasure,
        )
        .order_by(User.user_id)
        .limit(limit)
    )
    if after_user_id is not None:
        stmt = stmt.where(User.user_id > after_user_id)

    rows = (await session.execute(stmt)).all()
    return [
        AnnouncementRecipient(
            user_id=row.user_id,
            email=row.email,
            locale=row.locale,
            list_unsubscribe_headers=build_unsubscribe_headers(
                account_id=row.id, user_id=row.user_id
            ),
            unsubscribe_page_url=unsubscribe_page_url(account_id=row.id, user_id=row.user_id),
        )
        for row in rows
    ]
