"""One data set for every path that takes ``tag_groups``: OR in a group, AND between groups.

Each path stores ``ROWS`` (one memory per label) and must select exactly the
labels of each case. The expected sets are written out, not computed.
"""

from __future__ import annotations

ROWS: dict[str, list[str] | None] = {
    "A": ["A"],
    "B": ["B"],
    "C": ["C"],
    "AB": ["A", "B"],
    "AC": ["A", "C"],
    "BD": ["B", "D"],
    "CD": ["C", "D"],
    "ACD": ["A", "C", "D"],
    "BCD": ["B", "C", "D"],
    "ABCD": ["A", "B", "C", "D"],
    # Other tags: the comparison is exact.
    "lower": ["a", "b", "c", "d"],
    "one string": ["A,B,C,D"],
    "spaced": [" A ", " B ", " C ", " D "],
    # No tags, in both stored forms.
    "null": None,
    "empty": [],
}

CASES: dict[str, tuple[list[list[str]], set[str]]] = {
    "(A or B) and C and D": ([["A", "B"], ["C"], ["D"]], {"ACD", "BCD", "ABCD"}),
    "(A or B) and (C or D)": (
        [["A", "B"], ["C", "D"]],
        {"AC", "BD", "ACD", "BCD", "ABCD"},
    ),
    "(A or B) and (B or C)": (
        [["A", "B"], ["B", "C"]],
        {"B", "AB", "AC", "BD", "ACD", "BCD", "ABCD"},
    ),
    "A or B": ([["A", "B"]], {"A", "B", "AB", "AC", "BD", "ACD", "BCD", "ABCD"}),
    "A and B": ([["A"], ["B"]], {"AB", "ABCD"}),
    "a repeated tag and a repeated group": ([["A", "A"], ["A"], ["B"]], {"AB", "ABCD"}),
    "outer spaces are part of a tag": ([[" A "]], {"spaced"}),
    "a comma is part of a tag": ([["A,B,C,D"]], {"one string"}),
    "no memory has both": ([["A"], ["a"]], set()),
}

# The old filter that selects the same set.
EQUIVALENT: dict[str, tuple[list[str], str]] = {
    "A or B": (["A", "B"], "any"),
    "A and B": (["A", "B"], "all"),
}
