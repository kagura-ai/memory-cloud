"""The ``tag_groups`` query parameter of the GET routes that filter by tag."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from fastapi import Query, Request

from utils.tag_groups import (
    CONFLICT_MESSAGE,
    FLAT_TAG_KEYS,
    TAG_GROUPS_KEY,
    TAG_GROUPS_MAX_GROUPS,
    TAG_GROUPS_MAX_TAGS,
    TAG_GROUPS_QUERY_MAX_CHARS,
    TAG_GROUPS_TAG_MAX_CHARS,
    parse_tag_groups_query,
)


@dataclass(frozen=True)
class TagGroupsParam:
    """What the query string says about ``tag_groups``, not yet checked.

    Attributes:
        values: Every value given for the parameter.
        with_flat_keys: Whether the caller also sent ``tags``, ``tags_match``
            or ``tags_normalize``. Read from the query string: a default the
            server fills in is not something the caller sent.
    """

    values: tuple[str, ...] = ()
    with_flat_keys: bool = False

    def parse(self) -> list[list[str]] | None:
        """The checked groups, or None when the parameter was not given.

        Called by the route after its access check, so that a context the
        caller cannot read answers 404 whatever the value is.

        Raises:
            ValueError: given twice, given beside a flat tag parameter, or a
                value :func:`utils.tag_groups.parse_tag_groups_query` refuses.
        """
        if not self.values:
            return None
        if len(self.values) > 1:
            raise ValueError("tag_groups must be given once")
        if self.with_flat_keys:
            raise ValueError(CONFLICT_MESSAGE)
        return parse_tag_groups_query(self.values[0])


def tag_groups_param(
    request: Request,
    tag_groups: Annotated[  # noqa: ARG001 - declares the parameter; read from the request
        str | None,
        Query(
            description="Tag condition as a JSON array of arrays, URL-encoded: a memory "
            "matches when it has at least one tag of EVERY group. "
            '`[["A","B"],["C"]]` is (A or B) and C. Exact tags; '
            f"at most {TAG_GROUPS_MAX_GROUPS} groups, {TAG_GROUPS_MAX_TAGS} tags in all, "
            f"{TAG_GROUPS_TAG_MAX_CHARS} characters per tag and "
            f"{TAG_GROUPS_QUERY_MAX_CHARS} characters URL-encoded. Give it once, and not "
            "together with `tags` or `tags_match`. Combined with the other filters by AND.",
        ),
    ] = None,
) -> TagGroupsParam:
    """FastAPI dependency: capture the parameter as sent; the route parses it."""
    sent = request.query_params
    return TagGroupsParam(
        values=tuple(sent.getlist(TAG_GROUPS_KEY)),
        with_flat_keys=any(key in sent for key in FLAT_TAG_KEYS),
    )
