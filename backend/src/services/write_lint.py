"""Write-time recall-ability lint (Issue #1502).

Recall quality depends on how carefully the WRITER crafted ``summary`` and
``tags``, and there is no feedback loop: a sloppy write degrades future recall
silently, discovered only when a later session gets low-confidence results. The
``remember`` docstring teaches good style with explicit good/bad examples, but
nothing checks compliance at write time.

This produces advisory hints on the write response. Design constraints that
shape every rule below:

* **Never blocking.** The memory is already committed when these run. A lint
  failure must never affect the write, so the whole pass is wrapped by the
  caller and any error yields no hints rather than an error response.
* **Only mechanical, checkable claims.** No rule may guess at meaning. Each one
  below is either a threshold the codebase already enforces elsewhere, or a
  vocabulary comparison against tags that demonstrably exist.
* **Silence is the common case.** A well-formed write returns no hints, so the
  field's presence is itself the signal. Rules that fire on ordinary good
  writes are worse than no rule.

The thresholds are imported from the request schema rather than restated, so
the advice a writer receives cannot drift from the guidance the schema already
logs server-side.
"""

from __future__ import annotations

import calendar
import re
from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import CONTENT_KEYWORD_INDEX_CHARS
from models.schemas import WriteLintHint
from utils.event_dates import event_dates_from_details
from utils.logger import get_logger
from utils.tag_normalize import is_near_duplicate, is_specialisation, normalize_tag
from utils.text import normalize_for_search
from utils.tokenizer import cjk_char_count
from utils.tool_trigger import carries_tool_trigger

logger = get_logger(__name__)

# Bound on hints returned, so a pathological write cannot inflate the response.
MAX_HINTS = 6

# Bound on near-duplicate tag comparisons — the vocabulary read is already
# capped, this caps the O(tags x vocabulary) walk on top of it.
MAX_TAGS_CHECKED = 20

# Leading phrases that mark a summary as a record of an EVENT rather than the
# reusable conclusion — the "❌ Discussed auth errors in today's meeting" case
# from the remember() guidance. Deliberately anchored to the start of the
# summary and deliberately short: a conclusion-first summary can legitimately
# mention a meeting later in the sentence, and only the opening establishes
# what the summary is *about*.
_NARRATIVE_OPENERS = re.compile(
    r"^\s*(?:"
    r"discussed|talked about|met (?:with|about)|meeting (?:about|on|notes)|"
    r"today (?:i|we)\b|we (?:discussed|talked|decided to talk)|"
    r"notes? (?:from|on)\b|summary of (?:the )?(?:meeting|call|discussion)|"
    r"話し合った|打ち合わせ|会議(?:メモ|録)|本日は|今日は"
    r")",
    re.IGNORECASE,
)


# #3068: a summary that opens by stating something about the user. Every
# English branch needs a verb or particle right after "user", so "The user
# table has ...", "The user interface ..." and "User authentication flow ..."
# stay silent; the Japanese branch needs a topic or subject particle, so
# 「ユーザーの認証フロー」 stays silent too. Matched on the NFKC-normalized summary;
# the longer verb forms come first so the hint quotes "can't", not "can".
_USER_FACT_OPENING = re.compile(
    r"^\s*(?:"
    r"(?:the\s+)?user\s+(?:is|has|had|was|cannot|can't|can|needs?|wants?|prefers?|likes?|"
    r"dislikes?|lives?|works?|feels?|said|says|mentioned|reports?|takes?|suffers?|doesn't|"
    r"does|will|plans?)\b"
    r"|ユーザー(?:は|が|も)"
    r")",
    re.IGNORECASE,
)
# Types under which such a summary is already where the recall's user facts
# lane and Time Memory look for it, and the development types whose summaries
# speak about "the user" of a workflow ("The user wants commits without ..."
# as feedback). Compared lower-cased.
_USER_FACT_SILENT_TYPES = frozenset(
    {"fact", "preference", "event", "time", "feedback", "decision", "needs-decision"}
)


# #2752: a parenthesised group right after the event phrase that holds nothing
# but one ISO date or a range of two ("last week (2024-03-04..2024-03-10)").
# The second date may keep only what differs from the first, as the skills
# write it: "(2024-03-09–10)" (DD) or "(2024-02-26–03-03)" (MM-DD).
_ISO_DAY = r"\d{4}-\d{2}-\d{2}"
_BARE_DATES = re.compile(
    rf"\s*\(\s*(?P<start>{_ISO_DAY})"
    r"(?:(?:\s*(?:\.\.|–|—|-|/)\s*|\s+to\s+)"
    rf"(?P<end>{_ISO_DAY}|\d{{2}}-\d{{2}}|\d{{2}}))?\s*\)",
    re.IGNORECASE,
)
# The leading words the resolver ignores ("on Sunday" is written "Sunday" too).
_PHRASE_LEADING = ("on", "in", "the")
# A word right before the phrase that makes it another expression: "the day
# after tomorrow" is not "tomorrow", "next Sunday" is not "Sunday".
_OTHER_EXPRESSION = frozenset({"after", "before", "next", "this", "last"})
# Month and weekday names count only capitalised, as English writes them
# ("We may" is not the month).
_CALENDAR_NAMES = frozenset(
    name.lower()
    for name in (
        *calendar.month_name[1:],
        *calendar.month_abbr[1:],
        *calendar.day_name,
        *calendar.day_abbr,
    )
)


def _is_the_phrase(text: str, found: re.Match[str]) -> bool:
    """Whether a match of the phrase is the phrase, not part of another expression."""
    before = text[max(0, found.start() - 12) : found.start()].split()
    if before and before[-1].lower() in _OTHER_EXPRESSION and text[found.start() - 1].isspace():
        return False
    return all(
        word[0].isupper() for word in found.group(0).split() if word.lower() in _CALENDAR_NAMES
    )


def _shown(days: tuple[date, date]) -> str:
    start, end = days
    return start.isoformat() if start == end else f"{start.isoformat()}..{end.isoformat()}"


def _written_days(match: re.Match[str]) -> tuple[date, date] | None:
    try:
        start = date.fromisoformat(match.group("start"))
        end_text = match.group("end")
        if not end_text:
            end = start
        elif len(end_text) == 2:
            end = start.replace(day=int(end_text))
        elif len(end_text) == 5:
            end = start.replace(month=int(end_text[:2]), day=int(end_text[3:]))
        else:
            end = date.fromisoformat(end_text)
    except ValueError:
        return None  # not a calendar date: not a bare date either
    return start, end


def _event_date_hints(summary: str, content: str | None, details: Any) -> list[WriteLintHint]:
    """``event_date_mismatch``: the text dates the phrase differently from the server.

    Fires only when the memory holds an ``event_phrase`` with ``event_start``
    .. ``event_end`` (as stored by this write) and the summary or the content
    has the phrase (case-insensitive, a leading on / in / the optional; not
    after / before / next / this / last right before it, and a month or
    weekday name capitalised) followed by a
    parenthesised ISO date or range that is not those days; one date agrees
    with a single-day event, and a range's second date may be shortened to
    ``MM-DD`` or ``DD`` (the missing parts are the first date's). Silent for a
    parenthesis that is not a bare date ("(stated on 2024-03-09)"). Nothing is
    rewritten.
    """
    start_text, end_text, phrase = event_dates_from_details(details)
    if start_text is None or end_text is None or phrase is None:
        return []
    resolved = (date.fromisoformat(start_text), date.fromisoformat(end_text))
    phrase = phrase.strip().rstrip(".,!").strip()
    words = phrase.split()
    while len(words) > 1 and words[0].lower() in _PHRASE_LEADING:
        words = words[1:]
    if not words:
        return []
    pattern = re.compile(r"(?<!\w)" + r"\s+".join(re.escape(word) for word in words), re.IGNORECASE)
    for text in (summary, content):
        if not isinstance(text, str):
            continue
        for found in pattern.finditer(text):
            dates = _BARE_DATES.match(text, found.end())
            if dates is None or not _is_the_phrase(text, found):
                continue
            written = _written_days(dates)
            if written is None or written == resolved:
                continue
            # The stored phrase and the parsed dates, never the client's text:
            # the hint stays short whatever the summary or content holds.
            return [
                WriteLintHint(
                    code="event_date_mismatch",
                    hint=(
                        f"'{phrase}' is written as ({_shown(written)}), but the memory holds "
                        f"{_shown(resolved)} (event_start..event_end); remove the written date "
                        "or correct it with update_memory()."
                    ),
                    subject=phrase,
                )
            ]
    return []


# #3229: how details go back without losing the other keys, in every hint below.
_DETAILS_MERGE = "details_patch merges; details replaces every key."


def _event_unresolved_hints(details: Any) -> list[WriteLintHint]:
    """``event_unresolved``: the next step for a phrase that did not resolve.

    Fires when the stored details hold an ``event_phrase`` and no
    ``event_start``, the case the reply marks with ``event_unresolved``
    (``utils.event_dates.event_write_fields``): ``no_observed_at`` without an
    ``observed_at`` to count from, else ``unknown_phrase``. The first sentence
    of each hint names no tool, so the google view keeps it.
    """
    from utils.observed_at import observed_at_from_details

    start, _end, phrase = event_dates_from_details(details)
    if start is not None or phrase is None:
        return []
    if observed_at_from_details(details) is None:
        hint = (
            f"event_unresolved: no_observed_at. Send observed_at (the day '{phrase}' "
            "was said, YYYY-MM-DD) to have it counted, or the days as event_start / "
            f"event_end (YYYY-MM-DD) in details_patch; {_DETAILS_MERGE} "
            "update_memory() takes either."
        )
    else:
        hint = (
            f"event_unresolved: unknown_phrase. '{phrase}' is not counted, so "
            "event_after / event_before cannot find this memory: send its days as "
            f"event_start / event_end (YYYY-MM-DD) in details_patch; {_DETAILS_MERGE} "
            "update_memory() takes them."
        )
    return [WriteLintHint(code="event_unresolved", hint=hint, subject=phrase)]


def _user_fact_type_hints(
    summary: str, memory_type: str | None, details: Any
) -> list[WriteLintHint]:
    """``user_fact_type``: the summary states something about the user, the type does not say so.

    Fires only for a write that names its type (``remember`` and each
    ``remember_batch`` item; ``update_memory`` passes none), when the type is
    none of ``_USER_FACT_SILENT_TYPES``, the row is not a guardrail
    (``details.tool_trigger``) and the normalized summary opens with
    ``_USER_FACT_OPENING``. The hint quotes the matched opening, so the claim
    is mechanical.
    """
    if not memory_type or memory_type.strip().lower() in _USER_FACT_SILENT_TYPES:
        return []
    if carries_tool_trigger(details):
        return []
    found = _USER_FACT_OPENING.match(normalize_for_search(summary) or "")
    if found is None:
        return []
    # Quoted as one line with single spaces: ``\s+`` also matches a newline, a
    # tab or U+2028, which NFKC keeps.
    opening = " ".join(found.group(0).split())
    return [
        WriteLintHint(
            code="user_fact_type",
            hint=(
                f"summary opens with \"{opening}\" but type is '{memory_type}'. What the user "
                "says about themself is typed 'fact' (a condition, constraint or circumstance), "
                "'preference' or 'event'. update_memory(type=...) changes it."
            ),
            subject=memory_type,
        )
    ]


def text_weight(text: str) -> int:
    """The length a lint compares (#3215): each kana or CJK ideograph counts as
    two, since one carries about as much as two Latin letters."""
    return len(text) + cjk_char_count(text)


def is_mostly_cjk(text: str) -> bool:
    """Whether at least half of ``text``'s non-space characters are kana or CJK
    ideographs (#3227): such a summary is held to ``SUMMARY_SHORT_THRESHOLD_CJK``.
    Spaces are left out, since Japanese text has none to count."""
    counted = sum(1 for ch in text if not ch.isspace())
    return counted > 0 and 2 * cjk_char_count(text) >= counted


def summary_short_threshold(summary: str) -> int:
    """The ``summary_short`` floor for ``summary``, compared with :func:`text_weight`."""
    from models.schemas import SUMMARY_SHORT_THRESHOLD, SUMMARY_SHORT_THRESHOLD_CJK

    return SUMMARY_SHORT_THRESHOLD_CJK if is_mostly_cjk(summary) else SUMMARY_SHORT_THRESHOLD


def _summary_length(summary: str) -> tuple[int, str]:
    """The summary's length as the thresholds compare it, and how it was counted."""
    weight = text_weight(summary)
    if weight == len(summary):
        return len(summary), f"summary is {len(summary)} chars"
    return weight, (
        f"summary is {len(summary)} chars, {weight} with each CJK character counted as two"
    )


def observed_at_offset_hints(raw: Any, details: Any = None) -> list[WriteLintHint]:
    """``observed_at_no_offset`` (#3218): a time sent without an offset.

    It is read as UTC, so a local time lands hours off and, before the
    offset's hours, on the day before. Silent for a date, ``Z``, an explicit
    offset, a non-string and an invalid value (that one is refused anyway).
    ``details`` are the memory's details after the write: with an
    ``event_phrase`` only the date alone is advised, because the phrase is
    counted from the stored UTC day and an offset can move that day.
    Never raises.
    """
    from utils.observed_at import canonical_observed_at, lacks_offset

    try:
        if not lacks_offset(raw):
            return []
        stored = canonical_observed_at(raw)
        written = raw.strip()
    except Exception:  # noqa: BLE001 — advisory only
        return []
    head = f"observed_at '{written}' has no offset and was read as UTC; stored as {stored}. "
    if isinstance(details, dict) and details.get("event_phrase"):
        advice = (
            "details.event_phrase is counted from the stored UTC day, so if it was local "
            f"time send the date alone (for example 'observed_at: {written[:10]}'); an "
            "offset can move the day the phrase is counted from. "
        )
    else:
        advice = (
            "If it was local time, send it again with its offset (for example "
            "+09:00), or the date alone. "
        )
    return [
        WriteLintHint(
            code="observed_at_no_offset",
            hint=head + advice + "update_memory(observed_at=...) changes it.",
            subject=stored,
        )
    ]


# #3218: measured on 41 replacement pairs of a development context (median
# new/old 0.95); under 0.5 fired on about one pair in ten and most dropped
# facts had a longer text, so this asks a question rather than claiming one.
SUPERSEDES_SHORTER_RATIO = 0.5
SUPERSEDES_MIN_OLD_LENGTH = 400


def supersedes_shorter_hints(old_id: Any, old_text: Any, new_text: Any) -> list[WriteLintHint]:
    """``supersedes_shorter`` (#3218): the new memory is under half the replaced one.

    Lengths are :func:`text_weight`. Silent when the old text weighs under
    ``SUPERSEDES_MIN_OLD_LENGTH``. The hint carries the two numbers and the
    old id only, never the old text.
    """
    if not isinstance(old_text, str) or not isinstance(new_text, str):
        return []
    old_length, new_length = text_weight(old_text), text_weight(new_text)
    if (
        old_length < SUPERSEDES_MIN_OLD_LENGTH
        or new_length >= old_length * SUPERSEDES_SHORTER_RATIO
    ):
        return []
    return [
        WriteLintHint(
            code="supersedes_shorter",
            hint=(
                "This memory is less than half as long as the one it replaces "
                f"({new_length} against {old_length}, CJK characters counted as two). What "
                "only the old one says drops out of default search results. Was every part that "
                "still holds restated? If not, add it with update_memory()."
            ),
            subject=str(old_id),
        )
    ]


def log_hints(hints: list[WriteLintHint], *, context_id: Any, memory_id: Any) -> None:
    """The ``write_lint_hints`` log line for hints built outside :func:`lint_write`,
    so every rule's fire rate reads off the same event."""
    if hints:
        logger.info(
            "write_lint_hints",
            context_id=str(context_id) if context_id else None,
            memory_id=str(memory_id) if memory_id else None,
            codes=[h.code for h in hints],
        )


def _summary_hints(summary: str) -> list[WriteLintHint]:
    """Style checks on the searchable layer."""
    from models.schemas import SUMMARY_LONG_THRESHOLD

    hints: list[WriteLintHint] = []
    length, measured = _summary_length(summary)
    short_threshold = summary_short_threshold(summary)

    if length < short_threshold:
        hints.append(
            WriteLintHint(
                code="summary_short",
                hint=(
                    f"{measured}; under {short_threshold} rarely "
                    "carries enough terms to match a future query. Add the domain "
                    "and the outcome."
                ),
            )
        )
    elif length > SUMMARY_LONG_THRESHOLD:
        hints.append(
            WriteLintHint(
                code="summary_long",
                hint=(
                    f"{measured}; over {SUMMARY_LONG_THRESHOLD} dilutes "
                    "the embedding. Consider splitting into several semantic memories."
                ),
            )
        )

    if _NARRATIVE_OPENERS.match(summary):
        hints.append(
            WriteLintHint(
                code="summary_narrative",
                hint=(
                    "summary opens as a record of an event; state the reusable "
                    "conclusion instead (what was decided or found, not that it "
                    "was discussed)."
                ),
            )
        )

    return hints


def _content_hints(content: str | None) -> list[WriteLintHint]:
    """``content_long`` (#3306): content past what keyword search indexes.

    Compared with the indexer's own cutoff, in characters as it cuts (each CJK
    character is one here, unlike the summary thresholds). True with content
    chunks on as well: they add meaning search over the rest, not keywords.
    """
    if not isinstance(content, str) or len(content) <= CONTENT_KEYWORD_INDEX_CHARS:
        return []
    return [
        WriteLintHint(
            code="content_long",
            hint=(
                f"content is {len(content)} chars; keyword search indexes only the first "
                f"{CONTENT_KEYWORD_INDEX_CHARS}. Split it into several memories by topic, or "
                "put the key terms of the rest in the summary."
            ),
        )
    ]


def _tag_hints(
    tags: list[str], vocabulary: dict[str, int], checked: list[str] | None = None
) -> list[WriteLintHint]:
    """Vocabulary checks — only ever comparing against tags that exist.

    ``checked`` (default: ``tags``) are the tags compared; ``tags`` decides
    ``no_tags``.
    """
    hints: list[WriteLintHint] = []

    if not tags:
        hints.append(
            WriteLintHint(
                code="no_tags",
                hint=(
                    "no tags: this memory cannot be reached by a tag filter. "
                    "Call list_tags() to reuse the spellings already in this context."
                ),
            )
        )
        return hints

    for tag in (tags if checked is None else checked)[:MAX_TAGS_CHECKED]:
        folded = normalize_tag(tag)
        if not folded or tag in vocabulary:
            continue  # already an established spelling — nothing to say
        # #1617: a compound tag and its own leading segment(s) (session-cookie /
        # session) ARE near-duplicates — the read path wants that — but here the
        # hint would claim a spelling problem that is not one, and once a context
        # holds the short generic tags almost every new compound tag would draw
        # a hint. Dropped before the pick, so a generic tag cannot mask a real
        # variant either.
        matches = [
            (stored, count)
            for stored, count in vocabulary.items()
            if is_near_duplicate(tag, stored) and not is_specialisation(tag, stored)
        ]
        if not matches:
            continue
        # An equal fold is the strongest claim (the same tag written another
        # way); among the rest, point at the dominant spelling. Without the
        # first key, `auth` (50) would outrank `auth_context` (2) for a new
        # `AuthContext`.
        stored, count = max(matches, key=lambda pair: (normalize_tag(pair[0]) == folded, pair[1]))
        hints.append(
            WriteLintHint(
                code="tag_near_duplicate",
                hint=(
                    f"tag '{tag}' is new but resembles '{stored}' ({count} memories). "
                    "Reusing the established spelling keeps tag filters working."
                ),
                subject=tag,
            )
        )

    return hints


async def lint_write(
    db: AsyncSession,
    *,
    workspace_id: UUID,
    context_id: UUID,
    user_id: str,
    summary: str,
    tags: list[str] | None,
    memory_id: UUID | None = None,
    checked_tags: list[str] | None = None,
    content: str | None = None,
    details: Any = None,
    memory_type: str | None = None,
    turn_kind: str = "ordinary",
    check_content_length: bool = True,
) -> list[WriteLintHint]:
    """Advisory recall-ability hints for a just-written memory.

    Args:
        db: Session (caller must already have authorized the context).
        workspace_id: Authorized workspace.
        context_id: Authorized context.
        user_id: Caller identity — scopes the vocabulary read so a hint can
            never describe memories the caller cannot read.
        summary: The summary as written.
        tags: The tags as written.
        memory_id: The written row, for the log line only.
        checked_tags: The tags to compare with the vocabulary, when not all of
            ``tags`` (#2585: the ones an ``add_tags`` call added; the stored
            ones were judged when they were written). ``tags`` still decides
            ``no_tags``.
        content: The content as stored, for ``event_date_mismatch`` (#2752) and
            ``content_long`` (#3306).
        details: The details as stored (``event_phrase``, ``observed_at``,
            ``event_direction``), for ``event_date_mismatch`` and
            ``event_unresolved`` (#3229); and
            ``tool_trigger``, which silences ``user_fact_type``.
        memory_type: The type as written, for ``user_fact_type`` (#3068). Only
            a create passes it; ``update_memory`` lints the row's current state
            and would repeat the hint on every tag edit.
        turn_kind: The write's stored-turn kind (#3091,
            ``services.turn_store.item_turn_kind``): ``turn`` gets no hints.
            A ``conversation`` write to a context that does not store turns
            is refused, not linted (#3104).
        check_content_length: ``False`` = no ``content_long`` (#3306): the call
            did not write the content, or the row owns a resource point, whose
            keyword tokens come from the whole content.

    Returns:
        Up to ``MAX_HINTS`` hints, or an empty list when the write looks fine —
        and on ANY internal error, since the memory is already committed and a
        lint must never turn a successful write into a failure.
    """
    if turn_kind == "turn":
        # #3091: a stored conversation turn is not written for recall.
        return []
    try:
        hints = _summary_hints(summary)
        # Ahead of the tag hints, so MAX_HINTS cannot cut them.
        if check_content_length:
            hints.extend(_content_hints(content))
        hints.extend(_user_fact_type_hints(summary, memory_type, details))
        hints.extend(_event_date_hints(summary, content, details))
        hints.extend(_event_unresolved_hints(details))  # #3229

        tag_list = [t for t in (tags or []) if isinstance(t, str) and t]
        checked = (
            tag_list
            if checked_tags is None
            else [t for t in checked_tags if isinstance(t, str) and t]
        )
        vocabulary: dict[str, int] = {}
        if checked:
            # Only pay for the vocabulary read when there is something to compare
            # against it; the no-tags hint needs no vocabulary at all. #1512: the
            # read is the cached snapshot from BEFORE this write (the row is
            # already committed), so the rule fires the same on a hit and a miss.
            from services.tag_resolution import vocabulary_before_write

            vocabulary = await vocabulary_before_write(
                db,
                workspace_id=workspace_id,
                context_id=context_id,
                user_id=user_id,
                written_tags=checked,
            )
        hints.extend(_tag_hints(tag_list, vocabulary, checked))
        hints = hints[:MAX_HINTS]

        if hints:
            # #1512: the counts here are what the caller actually receives, so
            # the fire rate of each rule can be read off the logs.
            logger.info(
                "write_lint_hints",
                context_id=str(context_id),
                memory_id=str(memory_id) if memory_id else None,
                codes=[h.code for h in hints],
                tag_near_duplicate_hints=sum(1 for h in hints if h.code == "tag_near_duplicate"),
            )
        return hints
    except Exception as e:  # noqa: BLE001 — advisory only; never fail a committed write
        logger.warning("write_lint_failed", error=str(e))
        return []
