"""The search diagnosis of a context (#3101): the pure parts.

* ``classify_text``: kana or kanji (the tokenizer's own CJK switch, so
  Chinese-only text counts too) and code-like tokens, with ISO dates and
  date-times removed first; only the first ``CONTENT_CHARS`` of the content
  are read.
* ``fold_groups``: the ``(origin, type, count, not_embedded)`` groups of
  statement 1 folded into the response's counts.
* ``is_query_cancel``: SQLSTATE 57014 on the driver error, read as
  ``orig.sqlstate`` or ``orig.pgcode``.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import search_diagnosis as sd
from utils.tokenizer import contains_cjk


def test_the_constants_are_the_documented_ones():
    assert sd.SAMPLE_ROWS == 200
    assert sd.CONTENT_CHARS == 500
    assert sd.TOP_TYPES == 10
    assert sd.STATEMENT_TIMEOUT_MS == 5000


@pytest.mark.parametrize(
    "text",
    ["RTX4090", "gpt-4o", "v0.193.0", "SKU-123", "user_id", "ab_c", "see the RTX4090 card"],
)
def test_code_like_yes(text):
    assert sd.classify_text(text, "") == (False, True)


@pytest.mark.parametrize(
    "text",
    [
        "2024-12-04",
        "2024-12-04T10:00:00Z",
        "2024-12-04 10:00:00+09:00",
        "2024-12-04T10:00:00.123+0900",
        "4090",
        "well-known",
        "hello",
        "A4",
        "met on 2024-12-04 at 10:00",
        "",
    ],
)
def test_code_like_no(text):
    assert sd.classify_text(text, "") == (False, False)


def test_code_like_in_the_content_prefix_counts():
    assert sd.classify_text("plain words", "the id is SKU-123") == (False, True)


@pytest.mark.parametrize(
    "text",
    ["ひらがなのメモ", "カタカナ", "漢字", "我们今天开会", "mixed テキスト text"],
)
def test_kana_kanji_and_hanzi_count_as_cjk(text):
    cjk, _ = sd.classify_text(text, "")
    assert cjk is True


def test_latin_only_is_not_cjk():
    assert sd.classify_text("plain English words", "and more of them") == (False, False)


def test_cjk_only_in_the_content_prefix_counts():
    cjk, code_like = sd.classify_text("summary", "本文に日本語")
    assert (cjk, code_like) == (True, False)


def test_text_past_the_content_prefix_is_not_read():
    content = "a" * sd.CONTENT_CHARS + "日本語 RTX4090"
    assert sd.classify_text("summary", content) == (False, False)
    # One character earlier and it is inside the prefix.
    inside = "a " * ((sd.CONTENT_CHARS - 10) // 2) + "日本語"
    assert len(inside) <= sd.CONTENT_CHARS
    assert sd.classify_text("summary", inside)[0] is True


def test_none_summary_and_content_are_empty():
    assert sd.classify_text(None, None) == (False, False)


def test_contains_cjk_is_the_tokenizers_switch():
    assert contains_cjk("テスト") is True
    assert contains_cjk("test") is False
    assert contains_cjk("") is False


# ── fold_groups ────────────────────────────────────────────────────────────


def test_fold_groups_empty():
    assert sd.fold_groups([]) == {
        "memories": 0,
        "origins": {"remembered": 0, "resource": 0, "turn": 0},
        "types": [],
        "other_types": {"types": 0, "count": 0},
        "not_embedded": 0,
    }


def test_fold_groups_origins_and_not_embedded():
    out = sd.fold_groups(
        [
            ("remembered", "note", 4, 1),
            ("turn", "conversation", 3, 2),
            ("resource", "document", 2, 0),
            ("remembered", "conversation", 1, 0),
        ]
    )
    assert out["memories"] == 10
    assert out["origins"] == {"remembered": 5, "resource": 2, "turn": 3}
    assert out["not_embedded"] == 3
    # A type found under two origins is one entry.
    assert out["types"][0] == {"type": "conversation", "count": 4}


def test_fold_groups_an_unknown_origin_counts_as_remembered():
    out = sd.fold_groups([("admin_recovery", "note", 2, 0)])
    assert out["origins"] == {"remembered": 2, "resource": 0, "turn": 0}


def test_fold_groups_top_ten_by_count_then_type_and_the_rest():
    rows = [("remembered", f"t{i:02d}", 100 - i, 0) for i in range(12)]
    # Ties: equal counts order by type name.
    rows += [("remembered", "b-tie", 50, 0), ("remembered", "a-tie", 50, 0)]
    out = sd.fold_groups(rows)
    assert len(out["types"]) == sd.TOP_TYPES
    assert [t["type"] for t in out["types"]] == [f"t{i:02d}" for i in range(10)]
    assert out["other_types"] == {"types": 4, "count": 90 + 89 + 50 + 50}
    assert out["memories"] == sum(r[2] for r in rows)


def test_fold_groups_ties_order_by_type_name():
    out = sd.fold_groups([("remembered", "zeta", 2, 0), ("remembered", "alpha", 2, 0)])
    assert [t["type"] for t in out["types"]] == ["alpha", "zeta"]
    assert out["other_types"] == {"types": 0, "count": 0}


# ── is_query_cancel ────────────────────────────────────────────────────────


@pytest.mark.parametrize("attr", ["sqlstate", "pgcode"])
def test_is_query_cancel_reads_either_attribute(attr):
    exc = SimpleNamespace(orig=SimpleNamespace(**{attr: "57014"}))
    assert sd.is_query_cancel(exc) is True  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "exc",
    [
        SimpleNamespace(orig=SimpleNamespace(sqlstate="55P03")),
        SimpleNamespace(orig=SimpleNamespace()),
        SimpleNamespace(orig=None),
        ValueError("x"),
    ],
)
def test_is_query_cancel_false_otherwise(exc):
    assert sd.is_query_cancel(exc) is False
