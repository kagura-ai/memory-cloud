"""The ``tag_groups`` filter value: what is accepted, what is refused, and with which words."""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote

import pytest

from models.schemas import MEMORY_TAG_MAX_CHARS, MEMORY_TAGS_MAX_COUNT
from utils.tag_groups import (
    TAG_GROUPS_MAX_GROUPS,
    TAG_GROUPS_MAX_TAGS,
    TAG_GROUPS_QUERY_MAX_CHARS,
    TAG_GROUPS_TAG_MAX_CHARS,
    parse_tag_groups,
    parse_tag_groups_query,
    tag_groups_of,
)
from utils.tag_normalize import TAG_GROUPS_FILTER_KEY

ODD_TAGS = ["a,b", 'q"uote', "it's", "a&b=c", "#1", "50%", "a+b", "あ", "[x]", "back\\slash", "😀"]


def test_the_limits_are_the_ones_of_stored_tags():
    # Every tag a memory can hold can be asked for.
    assert TAG_GROUPS_TAG_MAX_CHARS == MEMORY_TAG_MAX_CHARS
    assert TAG_GROUPS_MAX_TAGS == MEMORY_TAGS_MAX_COUNT
    assert (TAG_GROUPS_MAX_GROUPS, TAG_GROUPS_QUERY_MAX_CHARS) == (10, 16_000)


# ------------------------------------------------------------------- accepted


def test_a_repeat_goes_inside_a_group_only():
    given = [["B", "A", "B"], ["A"], ["A"]]
    assert parse_tag_groups(given) == [["B", "A"], ["A"], ["A"]]
    assert given == [["B", "A", "B"], ["A"], ["A"]]  # the caller's value is not touched


def test_tags_are_compared_as_written():
    decomposed, composed = "か\u3099", "が"
    groups = [["A", "a", " A", "A "], [decomposed, composed], ODD_TAGS]
    assert parse_tag_groups(groups) == groups


def test_parsing_twice_changes_nothing():
    once = parse_tag_groups([["A", "B", "A"], ["C"]])
    assert parse_tag_groups(once) == once


@pytest.mark.parametrize(
    "groups",
    [
        [["A"]] * 9,
        [["A"]] * 10,
        [[f"t{i}" for i in range(49)]],
        [[f"t{i}" for i in range(50)]],
        [["A"] * 5] * 10,
        [["x" * 99]],
        [["x" * 100]],
        [["😀" * 100]],
    ],
)
def test_up_to_the_limits(groups):
    assert parse_tag_groups(groups) == [list(dict.fromkeys(g)) for g in groups]


# -------------------------------------------------------------------- refused

NOT_GROUPS = "tag_groups must be a non-empty array of arrays of tags"


@pytest.mark.parametrize(
    ("value", "message"),
    [
        (None, NOT_GROUPS),
        ([], NOT_GROUPS),
        ("A", NOT_GROUPS),
        ('[["A"]]', NOT_GROUPS),  # a JSON string is not the array
        ({"A": 1}, NOT_GROUPS),
        (5, NOT_GROUPS),
        ([[]], "tag_groups[0] must be a non-empty array of tags"),
        ([["A"], []], "tag_groups[1] must be a non-empty array of tags"),
        (["A", "B"], "tag_groups[0] must be a non-empty array of tags"),
        ([["A"], None], "tag_groups[1] must be a non-empty array of tags"),
        ([["A"], "B"], "tag_groups[1] must be a non-empty array of tags"),
        ([["A", ["B"]]], "tag_groups[0][1] must be a string that is not blank"),
        ([["A"], [1]], "tag_groups[1][0] must be a string that is not blank"),
        ([[True]], "tag_groups[0][0] must be a string that is not blank"),
        ([[None]], "tag_groups[0][0] must be a string that is not blank"),
        ([["A", ""]], "tag_groups[0][1] must be a string that is not blank"),
        ([["A", "  \t"]], "tag_groups[0][1] must be a string that is not blank"),
        ([["\u3000\u00a0"]], "tag_groups[0][0] must be a string that is not blank"),
        ([["A"]] * 11, "tag_groups holds 11 groups; the limit is 10"),
        ([[f"t{i}" for i in range(51)]], "tag_groups holds 51 tags; the limit is 50"),
        # Counted before the repeats go.
        ([["A"] * 51], "tag_groups holds 51 tags; the limit is 50"),
        ([["A"] * 26, ["B"] * 25], "tag_groups holds 51 tags; the limit is 50"),
        ([["A"], ["x" * 101]], "tag_groups[1][0] has 101 characters; the limit is 100"),
        ([["A\x00"]], "tag_groups[0][0] contains characters that cannot be stored"),
        ([["A", "\ud800"]], "tag_groups[0][1] contains characters that cannot be stored"),
    ],
)
def test_refused(value: Any, message: str):
    with pytest.raises(ValueError) as caught:
        parse_tag_groups(value)
    assert str(caught.value) == message


# ------------------------------------------------------------ in a filter object


def test_no_key_is_no_condition():
    for filters in ({}, {"tags": ["A"], "tags_match": "all", "tags_normalize": True}):
        assert tag_groups_of(filters) is None


def test_the_internal_key_is_not_the_filter():
    assert TAG_GROUPS_FILTER_KEY != "tag_groups"
    assert tag_groups_of({TAG_GROUPS_FILTER_KEY: [["A"]]}) is None


@pytest.mark.parametrize(
    "flat",
    [
        {"tags": ["A"]},
        {"tags": []},
        {"tags": None},
        {"tags_match": "any"},
        {"tags_normalize": False},
    ],
)
def test_a_flat_key_beside_it_is_refused_whatever_its_value(flat):
    with pytest.raises(ValueError) as caught:
        tag_groups_of({"tag_groups": [["A"]], **flat})
    assert str(caught.value) == (
        "tag_groups cannot be combined with tags, tags_match or tags_normalize"
    )


def test_a_null_in_a_filter_object_is_refused_not_ignored():
    with pytest.raises(ValueError, match="must be a non-empty array"):
        tag_groups_of({"tag_groups": None})


# ------------------------------------------------------------------ in a query


def test_the_query_form_is_the_json_array():
    groups = [["A", "B"], ODD_TAGS]
    assert parse_tag_groups_query(json.dumps(groups)) == groups
    assert parse_tag_groups_query(json.dumps(groups, ensure_ascii=False)) == groups


@pytest.mark.parametrize(
    "value", ["", " ", "A", "A,B", "[[A]]", '[["A"]', '[["A"]]x', "[" * 15_000, "['A']"]
)
def test_a_query_value_that_is_not_json_is_refused(value):
    with pytest.raises(ValueError) as caught:
        parse_tag_groups_query(value)
    assert str(caught.value) in (
        "tag_groups must be a JSON array of arrays of tags",
        "tag_groups is over 16000 characters URL-encoded",  # "[" is three characters
    )


@pytest.mark.parametrize("depth", [3, 2_000])
def test_deep_nesting_is_an_input_error(depth):
    with pytest.raises(ValueError, match="^tag_groups"):
        parse_tag_groups_query("[" * depth + "]" * depth)


@pytest.mark.parametrize("value", ["null", "[]", '"A"', "{}", "1", "NaN", '[["A"],[]]', "[[NaN]]"])
def test_a_query_value_of_another_shape_is_refused(value):
    with pytest.raises(ValueError, match="^tag_groups"):
        parse_tag_groups_query(value)


def test_an_escaped_surrogate_is_refused():
    with pytest.raises(ValueError, match="cannot be stored"):
        parse_tag_groups_query('[["\\ud800"]]')


@pytest.mark.parametrize(("size", "accepted"), [(15_999, True), (16_000, True), (16_001, False)])
def test_the_query_cap_counts_the_encoded_form(size, accepted):
    value = '[["A"]]'
    # JSON allows blanks around the value; "%20" is three characters, a tilde none extra.
    encoded = len(quote(value, safe=""))
    spaces, rest = divmod(size - encoded, 3)
    # A trailing tag character takes up the remainder.
    value = '[["A' + "B" * rest + '"]]' + " " * spaces
    assert len(quote(value, safe="")) == size
    if accepted:
        assert parse_tag_groups_query(value) == [["A" + "B" * rest]]
    else:
        with pytest.raises(ValueError, match="^tag_groups is over 16000 characters URL-encoded$"):
            parse_tag_groups_query(value)


def test_the_messages_never_repeat_a_tag():
    for value in ([["secret", ""]], [["secret" * 20]], [["secret\x00"]], ["secret"]):
        with pytest.raises(ValueError) as caught:
            parse_tag_groups(value)
        assert "secret" not in str(caught.value)
