"""#3261: the internal filter key that matches resource rows by declared field.

``extract_resource_field_filter`` reads the key the public search sets after
it checked the fields against the context's schema. The store builders call
it, so any shape it accepts becomes a payload condition: everything else
raises ``ValueError`` (fail closed, never a silently wider search).
"""

from __future__ import annotations

import pytest

from utils.resource_field_filter import (
    MAX_FILTER_FIELDS,
    MAX_FILTER_VALUE_LENGTH,
    MAX_FILTER_VALUES,
    RESOURCE_FIELDS_FILTER_KEY,
    extract_resource_field_filter,
    is_filter_field_name,
)


def test_the_key_is_internal_looking():
    assert RESOURCE_FIELDS_FILTER_KEY == "_resource_fields"


@pytest.mark.parametrize("filters", [None, {}, {"type": "note"}, "not-a-dict"])
def test_absent_key_is_no_filter(filters):
    assert extract_resource_field_filter(filters) is None


def test_values_come_back_sorted_and_unique_per_field():
    got = extract_resource_field_filter(
        {RESOURCE_FIELDS_FILTER_KEY: {"record_type": ["page", "faq", "page"], "lang": ["en"]}}
    )
    assert got == {"lang": ["en"], "record_type": ["faq", "page"]}


@pytest.mark.parametrize(
    "value",
    [
        None,
        [],
        {},
        "record_type",
        {"record_type": []},
        {"record_type": "faq"},  # the internal form is always a list
        {"record_type": [""]},
        {"record_type": [1]},
        {"record_type": [True]},
        {"record_type": [None]},
        {"record_type": [["faq"]]},
        {"record_type": ["x" * (MAX_FILTER_VALUE_LENGTH + 1)]},
        {"record_type": [f"v{i}" for i in range(MAX_FILTER_VALUES + 1)]},
        {f"f{i}": ["v"] for i in range(MAX_FILTER_FIELDS + 1)},
        {"a.b": ["v"]},
        {"": ["v"]},
        {"a b": ["v"]},
        {'a"b': ["v"]},
        {"x" * 65: ["v"]},
        {1: ["v"]},
    ],
)
def test_a_malformed_value_raises(value):
    with pytest.raises(ValueError):
        extract_resource_field_filter({RESOURCE_FIELDS_FILTER_KEY: value})


def test_the_bounds_themselves_are_accepted():
    fields = {
        f"f{i}": [f"v{j}" for j in range(MAX_FILTER_VALUES)] for i in range(MAX_FILTER_FIELDS)
    }
    fields["f0"] = ["x" * MAX_FILTER_VALUE_LENGTH]
    got = extract_resource_field_filter({RESOURCE_FIELDS_FILTER_KEY: fields})
    assert got is not None
    assert len(got) == MAX_FILTER_FIELDS


@pytest.mark.parametrize(
    ("name", "ok"),
    [
        ("record_type", True),
        ("lang", True),
        ("Kind-2", True),
        ("x" * 64, True),
        ("x" * 65, False),
        ("", False),
        ("a.b", False),
        ("a b", False),
        ("a\n", False),
        ('a"', False),
        ("言語", False),
    ],
)
def test_field_name_pattern(name, ok):
    assert is_filter_field_name(name) is ok
