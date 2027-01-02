"""The arguments of the fixed tool set: strict models and their JSON schemas (#3417).

Each model refuses an argument it does not name, at every level, and never
converts a value (``true`` is not 1, ``"10"`` is not 10). The JSON schema beside
it is what ``tools/list`` shows; a test compares the two.
"""

from __future__ import annotations

from typing import Annotated, Any
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from config.constants import MAX_OBSERVATIONS_PER_MEMORY
from mcp_server.tools._arg_coercion import _coerce_to_array, _coerce_to_boolean
from models.schemas import (
    MEMORY_TAG_MAX_CHARS,
    MEMORY_TAGS_MAX_COUNT,
    SUMMARY_MAX_LENGTH,
    ObservationItem,
    RememberRequest,
)
from services.measurement_service import validate_observation
from services.memory_listing import DEFAULT_LIMIT, MAX_LIMIT
from utils.observed_at import canonical_observed_at
from utils.response_budget import parse_offset_cursor
from utils.tag_groups import (
    TAG_GROUPS_MAX_GROUPS,
    TAG_GROUPS_MAX_TAGS,
    TAG_GROUPS_TAG_MAX_CHARS,
    parse_tag_groups,
)

QUERY_MAX_CHARS = 8000
SEARCH_DEFAULT = 10
SEARCH_MAX = 50
KEY_PATTERN = r"^[A-Za-z0-9._:-]+$"
KEY_MAX_CHARS = 128
OBSERVED_AT_MAX_CHARS = 40
# An offset of this many digits still fits a PostgreSQL bigint.
CURSOR_MAX_CHARS = 18
# How many problems one answer names.
_MAX_PROBLEMS = 5

Tag = Annotated[str, Field(min_length=1, max_length=MEMORY_TAG_MAX_CHARS)]
Tags = Annotated[list[Tag], Field(max_length=MEMORY_TAGS_MAX_COUNT)]
GroupTag = Annotated[str, Field(min_length=1, max_length=TAG_GROUPS_TAG_MAX_CHARS)]
TagGroup = Annotated[list[GroupTag], Field(min_length=1, max_length=TAG_GROUPS_MAX_TAGS)]
# The one check of every path runs first; the bounds are for the JSON schema.
TagGroups = Annotated[
    list[TagGroup],
    Field(min_length=1, max_length=TAG_GROUPS_MAX_GROUPS),
    BeforeValidator(parse_tag_groups),
]
StrictInt = Annotated[int, Field(strict=True)]
StrictBool = Annotated[bool, Field(strict=True)]


def _storable(value: str) -> str:
    if "\x00" in value or any("\ud800" <= c <= "\udfff" for c in value):
        raise ValueError("contains characters that cannot be stored")
    return value


class Arguments(BaseModel):
    """Common to the six: closed, and only text a row can hold."""

    model_config = ConfigDict(extra="forbid")

    @field_validator("*")
    @classmethod
    def _text_is_storable(cls, value: Any) -> Any:
        for text in value if isinstance(value, list) else [value]:
            if isinstance(text, str):
                _storable(text)
        return value


class AppendObservation(ObservationItem):
    """The stored observation, with a value that has to be a JSON number."""

    value: float = Field(strict=True)


class AppendArguments(Arguments):
    content: str = Field(min_length=1)
    idempotency_key: str = Field(min_length=1, max_length=KEY_MAX_CHARS, pattern=KEY_PATTERN)
    summary: str | None = Field(default=None, min_length=1, max_length=SUMMARY_MAX_LENGTH)
    tags: Tags = Field(default_factory=list)
    observed_at: str | None = Field(default=None, max_length=OBSERVED_AT_MAX_CHARS)
    observations: list[AppendObservation] = Field(
        default_factory=list, max_length=MAX_OBSERVATIONS_PER_MEMORY
    )
    context_id: UUID | None = None

    @field_validator("content", "summary")
    @classmethod
    def _not_blank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("must not be blank")
        return value

    @field_validator("observed_at")
    @classmethod
    def _is_a_date(cls, value: str | None) -> str | None:
        """The rules of the stored value; the value itself stays as sent."""
        if value is not None:
            canonical_observed_at(value)
        return value

    @field_validator("observations")
    @classmethod
    def _are_observations(cls, value: list[AppendObservation]) -> list[AppendObservation]:
        for index, item in enumerate(value):
            try:
                validate_observation(
                    item.metric, item.value, unit=item.unit, measured_at=item.measured_at
                )
            except ValueError as exc:
                raise ValueError(f"item {index}: {exc}") from None
        return value


class AppendRequest(RememberRequest):
    """The write request of an append: a summary may be shorter than elsewhere.

    A short text ("Buy milk") is its own summary.
    """

    summary: str = Field(min_length=1, max_length=SUMMARY_MAX_LENGTH)


def _refuse_both_tag_filters(args: BaseModel) -> None:
    """An empty ``tags`` counts: it was sent."""
    if {"tags", "tag_groups"} <= args.model_fields_set:
        raise ValueError("tag_groups cannot be combined with tags")


class SearchArguments(Arguments):
    query: str = Field(min_length=1, max_length=QUERY_MAX_CHARS)
    k: StrictInt = Field(default=SEARCH_DEFAULT, ge=1, le=SEARCH_MAX)
    tags: Tags = Field(default_factory=list)
    tag_groups: TagGroups | None = None
    context_id: UUID | None = None

    @model_validator(mode="after")
    def _one_tag_filter(self) -> SearchArguments:
        _refuse_both_tag_filters(self)
        return self


class ListArguments(Arguments):
    limit: StrictInt = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    cursor: str | None = Field(default=None, max_length=CURSOR_MAX_CHARS)
    tags: Tags = Field(default_factory=list)
    tag_groups: TagGroups | None = None
    pinned: StrictBool | None = None
    context_id: UUID | None = None

    @field_validator("cursor")
    @classmethod
    def _is_a_cursor(cls, value: str | None) -> str | None:
        parse_offset_cursor(value)
        return value

    @model_validator(mode="after")
    def _one_tag_filter(self) -> ListArguments:
        _refuse_both_tag_filters(self)
        return self


class ReadArguments(Arguments):
    memory_id: UUID
    content_offset: StrictInt = Field(default=0, ge=0)


class TagsArguments(Arguments):
    context_id: UUID | None = None


class PinArguments(Arguments):
    memory_id: UUID
    pinned: StrictBool


# ---------------------------------------------------------------------------
# JSON schemas
# ---------------------------------------------------------------------------


def _schema(required: list[str], **properties: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


def _tags(description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": MEMORY_TAG_MAX_CHARS},
        "maxItems": MEMORY_TAGS_MAX_COUNT,
        "description": description,
    }


_TAG_FILTER = _tags("Only memories with at least one of these tags.")
_TAG_GROUPS = {
    "type": "array",
    "items": {
        "type": "array",
        "items": {"type": "string", "minLength": 1, "maxLength": TAG_GROUPS_TAG_MAX_CHARS},
        "minItems": 1,
        "maxItems": TAG_GROUPS_MAX_TAGS,
    },
    "minItems": 1,
    "maxItems": TAG_GROUPS_MAX_GROUPS,
    "description": "Instead of tags: only memories with at least one tag of every group. "
    f'[["A","B"],["C"]] means (A or B) and C. At most {TAG_GROUPS_MAX_TAGS} tags in all.',
}
_CONTEXT_ID = {
    "type": "string",
    "format": "uuid",
    "description": "The context to work in. Leave it out to use the default context.",
}
_MEMORY_ID = {
    "type": "string",
    "format": "uuid",
    "description": "The memory_id from an earlier answer. Do not make one up.",
}

APPEND_SCHEMA = _schema(
    ["content", "idempotency_key"],
    content={
        "type": "string",
        "minLength": 1,
        "description": "The full text to save, with names, numbers and dates as stated.",
    },
    idempotency_key={
        "type": "string",
        "minLength": 1,
        "maxLength": KEY_MAX_CHARS,
        "pattern": KEY_PATTERN,
        "description": "A new value for each new memory. Send the same value again only to "
        "repeat the same call; nothing is then saved twice.",
    },
    summary={
        "type": "string",
        "minLength": 1,
        "maxLength": SUMMARY_MAX_LENGTH,
        "description": "One or two sentences that say what the memory holds. Without it the "
        "start of content is used.",
    },
    tags=_tags("Short labels."),
    observed_at={
        "type": "string",
        "maxLength": OBSERVED_AT_MAX_CHARS,
        "description": "When it happened or held: an ISO 8601 date or datetime.",
    },
    observations={
        "type": "array",
        "maxItems": MAX_OBSERVATIONS_PER_MEMORY,
        "description": "Numbers measured, saved with the memory.",
        "items": _schema(
            ["metric", "value"],
            metric={"type": "string", "description": "What was measured, at most 64 characters."},
            value={"type": "number", "description": "A finite number."},
            unit={"type": "string", "description": "The unit, at most 32 characters."},
            measured_at={
                "type": "string",
                "format": "date-time",
                "description": "ISO 8601; without an offset it is UTC. Default: now.",
            },
        ),
    },
    context_id=_CONTEXT_ID,
)
SEARCH_SCHEMA = _schema(
    ["query"],
    query={
        "type": "string",
        "minLength": 1,
        "maxLength": QUERY_MAX_CHARS,
        "description": "What to look for, in words.",
    },
    k={
        "type": "integer",
        "minimum": 1,
        "maximum": SEARCH_MAX,
        "default": SEARCH_DEFAULT,
        "description": "How many results at most.",
    },
    tags=_TAG_FILTER,
    tag_groups=_TAG_GROUPS,
    context_id=_CONTEXT_ID,
)
LIST_SCHEMA = _schema(
    [],
    limit={
        "type": "integer",
        "minimum": 1,
        "maximum": MAX_LIMIT,
        "default": DEFAULT_LIMIT,
        "description": "Memories per page.",
    },
    cursor={
        "type": "string",
        "maxLength": CURSOR_MAX_CHARS,
        "description": "The next_cursor of the previous page.",
    },
    tags=_TAG_FILTER,
    tag_groups=_TAG_GROUPS,
    pinned={
        "type": "boolean",
        "description": "true: pinned memories only. false: the others only.",
    },
    context_id=_CONTEXT_ID,
)
READ_SCHEMA = _schema(
    ["memory_id"],
    memory_id=_MEMORY_ID,
    content_offset={
        "type": "integer",
        "minimum": 0,
        "default": 0,
        "description": "Where to start in content: the content_next_offset of the previous answer.",
    },
)
TAGS_SCHEMA = _schema([], context_id=_CONTEXT_ID)
PIN_SCHEMA = _schema(
    ["memory_id", "pinned"],
    memory_id=_MEMORY_ID,
    pinned={"type": "boolean", "description": "true to pin the memory, false to unpin it."},
)


# ---------------------------------------------------------------------------
# From a call's arguments to a model
# ---------------------------------------------------------------------------


class ArgumentError(Exception):
    """Arguments refused, with a text written here for the caller.

    ``accepted`` names the arguments that are known where an unknown one was sent.
    """

    def __init__(
        self, message: str, *, code: str = "invalid_argument", accepted: list[str] | None = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.accepted = accepted


UNKNOWN_ARGUMENT = (
    "The call has an argument that is not known here. accepted_arguments names the known ones."
)
INVALID_ID = "The id is not a valid UUID."
_ID_CODES = {
    "memory_id": "invalid_memory_id_format",
    "context_id": "invalid_context_id_format",
}
# Problem types whose library text names a type of the implementation.
_PROBLEM_TEXTS = {
    "list_type": "Input should be an array",
    "model_type": "Input should be an object",
    "model_attributes_type": "Input should be an object",
}


def describe_problems(exc: ValidationError) -> str:
    """The first problems as ``field: rule``, without a type name of the implementation."""
    parts = []
    for error in exc.errors(include_url=False, include_input=False)[:_MAX_PROBLEMS]:
        where = ".".join(str(part) for part in error["loc"]) or "arguments"
        text = _PROBLEM_TEXTS.get(error["type"], error["msg"]).removeprefix("Value error, ")
        parts.append(f"{where}: {text}")
    return "; ".join(parts)


def parse_arguments(model: type[Arguments], arguments: Any) -> Arguments:
    """The validated arguments of one call.

    ``_meta`` is dropped, ``null`` for an optional argument means absent, and an
    array or a boolean sent as a JSON string is decoded.

    Raises:
        ArgumentError: Something is unknown, missing or not valid.
    """
    if arguments is not None and not isinstance(arguments, dict):
        raise ArgumentError("The arguments must be a JSON object.")
    values: dict[str, Any] = {}
    for name, value in (arguments or {}).items():
        field = model.model_fields.get(name)
        if name == "_meta" or (value is None and field is not None and not field.is_required()):
            continue
        if name in ("tags", "tag_groups", "observations"):
            value = _coerce_to_array(value)
        elif name == "pinned":
            value = _coerce_to_boolean(value)
        values[name] = value
    try:
        return model.model_validate(values)
    except ValidationError as exc:
        errors = exc.errors(include_url=False, include_context=False, include_input=False)
        for error in errors:
            if error["type"] == "extra_forbidden":
                known = AppendObservation if len(error["loc"]) > 1 else model
                raise ArgumentError(UNKNOWN_ARGUMENT, accepted=list(known.model_fields)) from None
        first = errors[0]
        if len(errors) == 1 and first["type"].startswith("uuid"):
            raise ArgumentError(INVALID_ID, code=_ID_CODES[str(first["loc"][0])]) from None
        raise ArgumentError(describe_problems(exc)) from None
