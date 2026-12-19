"""Timezone-safe datetime utilities.

Provides utcnow() as a drop-in replacement for the deprecated
datetime.utcnow(), returning naive UTC datetimes that map cleanly to the
project's TIMESTAMP WITHOUT TIME ZONE columns.

The project intentionally stores naive UTC in the DB; UTC is enforced
explicitly by three layers (postgres container ``TZ``/``PGTZ`` env vars,
async/sync engine ``connect_args`` pinning the session timezone, and
Python writes via ``utcnow()`` here). See ``.claude/rules/backend.md``
for the full convention.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any


def next_utc_midnight_iso(today: date) -> str:
    """``resets_at`` of a daily counter keyed by the UTC day: tomorrow 00:00Z, ISO 8601.

    ``today`` is passed in so a caller that also keys a counter by the day
    reads the clock once (a midnight crossing cannot pair one day's count with
    the next day's reset).
    """
    return to_utc_iso(datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)) or ""


def to_utc_iso(dt: datetime | None) -> str | None:
    """Serialize a datetime as an ISO 8601 string with explicit Z suffix.

    Naive datetimes are treated as UTC (the project convention for
    TIMESTAMP WITHOUT TIME ZONE columns). Without the Z suffix, JS
    clients parse the string as local time and display the wrong offset.

    Args:
        dt: Datetime to serialize (may be None)

    Returns:
        ISO 8601 string with Z suffix, or None if input is None
    """
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat().replace("+00:00", "Z")


def utcnow() -> datetime:
    """Return current UTC time as a naive datetime.

    Equivalent to the deprecated datetime.utcnow() but uses the
    recommended datetime.now(UTC) internally.

    Returns naive datetime to match the project's TIMESTAMP WITHOUT TIME
    ZONE columns. The "naive" value is unambiguously UTC because the
    container OS, the PostgreSQL session, and this function all pin to
    UTC — see ``.claude/rules/backend.md`` for the three-layer policy.

    Wire-format Z-suffix for API responses is handled at the schema
    layer by ``TZAwareBaseModel`` and ``to_utc_iso`` — do not append a
    ``Z`` here.

    Returns:
        Naive datetime representing current UTC time
    """
    return datetime.now(UTC).replace(tzinfo=None)


def to_naive_utc(dt: datetime) -> datetime:
    """Return ``dt`` as the naive UTC the TIMESTAMP WITHOUT TIME ZONE columns hold.

    An aware value is converted to UTC and stripped; a naive one is taken to
    be UTC already and returned unchanged. asyncpg refuses an aware value
    bound against a naive column (``can't subtract offset-naive and
    offset-aware datetimes``), so normalise at the boundary where an aware
    value (a ``TIMESTAMP WITH TIME ZONE`` column, a parsed ISO string with an
    offset) meets the naive columns.
    """
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


def parse_iso8601_to_aware(value: str, field_name: str) -> datetime:
    """Parse an ISO 8601 string to a timezone-aware datetime.

    Args:
        value: ISO 8601 datetime string (e.g. "2026-03-01T00:00:00Z")
        field_name: Field name for error messages

    Returns:
        Timezone-aware datetime (naive inputs are assumed UTC)

    Raises:
        ValueError: If the string is not a valid ISO 8601 datetime
    """
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError) as e:
        raise ValueError(f"Invalid datetime for {field_name}: {value!r}") from e


# ---------------------------------------------------------------------------
# #3246: date arguments a caller can correct without a second call
# ---------------------------------------------------------------------------

# What a ``created_*`` / ``updated_*`` filter bound accepts, and a valid value.
ISO_DATETIME_FORMS = "ISO 8601: a date (2024-03-07) or datetime (2024-03-07T10:00:00Z; naive = UTC)"
ISO_DATETIME_EXAMPLE = "2024-03-07T10:00:00Z"


class DateArgumentError(ValueError):
    """A caller's date argument the server refuses (#3246).

    The message names the accepted forms. ``argument`` is the argument's name
    (``since``, or ``filters.<key>`` for a filter bound) and ``example`` a valid
    value for it: never the refused value, so both may be logged and sent.
    """

    def __init__(self, message: str, *, argument: str, example: str) -> None:
        super().__init__(message)
        self.argument = argument
        self.example = example


def parse_iso_datetime_argument(value: Any, name: str, *, argument: str | None = None) -> datetime:
    """A date argument that takes ISO 8601 only → aware (naive = UTC).

    A value that leaves the datetime range once moved to UTC (a year-1 or
    year-9999 value with an offset) is refused here too, so no caller meets
    the ``OverflowError`` of a later ``astimezone(UTC)``.

    Args:
        value: The argument as sent.
        name: The argument's name, for the message.
        argument: The name the error carries (default ``name``).

    Raises:
        DateArgumentError: not a string, not ISO 8601, or out of range.
    """
    argument = argument or name
    if not isinstance(value, str):
        raise DateArgumentError(
            f"{name} must be an ISO 8601 datetime string, not {type(value).__name__} — "
            f"pass {ISO_DATETIME_FORMS}",
            argument=argument,
            example=ISO_DATETIME_EXAMPLE,
        )
    try:
        dt = parse_iso8601_to_aware(value, name)
    except ValueError as e:
        raise DateArgumentError(
            f"{e} — pass {ISO_DATETIME_FORMS}", argument=argument, example=ISO_DATETIME_EXAMPLE
        ) from e
    try:
        dt.astimezone(UTC)
    except OverflowError as e:
        raise DateArgumentError(
            f"{name} is out of range once moved to UTC — pass {ISO_DATETIME_FORMS}",
            argument=argument,
            example=ISO_DATETIME_EXAMPLE,
        ) from e
    return dt


def parse_datetime_filter(value: Any, name: str) -> datetime:
    """A ``created_*`` / ``updated_*`` filter bound: ISO 8601 → aware (naive = UTC).

    Raises:
        DateArgumentError: not a string, not ISO 8601, or out of range;
            ``argument`` is ``filters.<name>``.
    """
    return parse_iso_datetime_argument(value, name, argument=f"filters.{name}")
