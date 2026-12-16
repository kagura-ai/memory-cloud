"""recall's ``order="date"``: the same results, oldest first (#3004).

The search, the ranking and everything derived from it (``confidence``, which
rows carry content, which rows a response budget cuts) stay as relevance
decides. Only the presentation moves: each row gets its day and the rows are
sorted oldest first.

A row's day is the event's own day (``event_start``), else the day the fact
was stated (``observed_at``), else the day of ``created_at``, each read the
way the row already renders it, in UTC.

#3212: the sort key is :func:`date_sort_key`, not the day alone, so rows of
one day never fall back to relevance order:

1. the row's instant: the same source as its day, with its time. A timed
   ``observed_at`` and ``created_at`` keep theirs; a value without a time (an
   event day, a date-only ``observed_at``) counts as the start of that day,
   00:00:00 UTC, the value the ``observed_at`` column already stores for it.
   So a dated row stands before every timed row of its day and ties only with
   one timed exactly at midnight.
2. ``created_at``: for equal instants the later write is the later row.
3. ``memory_id``: a stable last resort.

Every part is an aware UTC ``datetime`` or a string, so the key is a plain
tuple and the order a total one (no pair compares one way here and another
way there). The ``date`` shown stays the day.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time
from typing import Any, Literal

from utils.datetime import to_utc_iso
from utils.event_dates import event_weekday
from utils.observed_at import DATETIME_RE, observed_weekday

# recall's ``order`` values; "relevance" is the default and the response as before.
RECALL_ORDERS = ("relevance", "date")

DateSource = Literal["event", "observed", "created"]

_OBSERVED_DATETIME = re.compile(DATETIME_RE)


def row_date(row: Any) -> tuple[str, DateSource]:
    """The day ``row`` sorts on (``YYYY-MM-DD``) and where it came from.

    Args:
        row: A ``MemoryResponse`` (or anything with ``event_start``,
            ``observed_at`` and ``created_at``).

    Returns:
        ``(day, "event" | "observed" | "created")``.
    """
    event_start = getattr(row, "event_start", None)
    if isinstance(event_start, str) and event_weekday(event_start) is not None:
        return event_start, "event"
    observed_at = getattr(row, "observed_at", None)
    # A stored observed_at begins with its UTC day (a date, or a UTC datetime);
    # a legacy value that does not falls through to created_at.
    if isinstance(observed_at, str) and observed_weekday(observed_at) is not None:
        return observed_at[:10], "observed"
    created = row.created_at
    # An aware value with another offset is moved to UTC first, so its day is
    # the UTC day (a naive stored value is UTC already).
    if created.tzinfo is not None:
        created = created.astimezone(UTC)
    return (to_utc_iso(created) or "")[:10], "created"


def _utc(value: datetime) -> datetime:
    """``value`` as an aware UTC datetime (a naive stored value is UTC already)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def date_sort_key(row: Any) -> tuple[datetime, datetime, str]:
    """The key ``order="date"`` sorts ``row`` on (#3212): instant, created_at, id.

    See the module docstring: the instant is the row's dated source with its
    time, or the start of its day (UTC) when the source has no time.
    """
    day, source = row_date(row)
    created = _utc(row.created_at)
    if source == "created":
        return created, created, str(row.memory_id)
    instant: datetime | None = None
    if source == "observed" and _OBSERVED_DATETIME.fullmatch(row.observed_at):
        # The stored datetime form, YYYY-MM-DDTHH:MM:SSZ (UTC). The pattern
        # checks the digits only: a legacy value with an impossible time
        # (T24:00:00Z, T10:61:00Z, a leap second) falls back to its day.
        try:
            instant = datetime.fromisoformat(row.observed_at[:19]).replace(tzinfo=UTC)
        except ValueError:
            instant = None
    if instant is None:
        # An event day, a date-only observed_at, or a legacy value that only
        # begins with its day: the start of that day.
        instant = datetime.combine(date.fromisoformat(day), time(), tzinfo=UTC)
    return instant, created, str(row.memory_id)


def date_ordered(result: Any) -> Any:
    """``result`` (a ``RecallResponse``) with its rows dated and oldest first.

    Returns a copy: the rows are copied with ``date`` / ``date_source`` set,
    sorted by :func:`date_sort_key`, and the response says ``order: "date"``. Every
    other field is kept as it was, ``confidence`` included.
    """
    rows = []
    for row in sorted(result.results, key=date_sort_key):
        day, source = row_date(row)
        rows.append(row.model_copy(update={"date": day, "date_source": source}))
    return result.model_copy(update={"results": rows, "order": "date"})
