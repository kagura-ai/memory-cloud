"""The keyword-token variants of the English stemming measurement (#3308)."""

from __future__ import annotations

import pytest

from tests.eval.stemming_variants import (
    CANDIDATES,
    T0,
    T1,
    Variant,
    keyword_variant,
    plural,
    stem_tokens,
)

pytest.importorskip("sudachipy")

_BY_NAME = {v.name: v for v in CANDIDATES}


def _document(text: str) -> list[str]:
    from utils import tokenizer

    return tokenizer.tokenize_for_search(text).split()


def _query(text: str) -> list[str]:
    from db import qdrant

    return qdrant.build_fulltext_query(
        text,
        tokenize=qdrant.tokenize_and_reading,
        augment=qdrant.augment_reading_tokens,
        expand=qdrant.expand_query_tokens,
    ).split()


@pytest.mark.parametrize(
    ("word", "stem"),
    [
        ("bikes", "bike"),
        ("queries", "query"),
        ("caches", "cache"),
        ("status", "status"),
        ("access", "access"),
        ("goes", "goes"),
        ("throttled", "throttled"),
    ],
)
def test_plural(word: str, stem: str) -> None:
    assert plural(word) == stem


def test_stem_tokens_changes_english_tokens_only() -> None:
    replace = Variant("x", stem=plural)
    both = Variant("x", stem=plural, both=True)
    tokens = "bikes k8s c# python3 as サーバー タグs settings"
    assert stem_tokens(tokens, T1) == tokens
    assert stem_tokens(tokens, replace) == "bike k8s c# python3 as サーバー タグs setting"
    assert (
        stem_tokens(tokens, both) == "bikes bike k8s c# python3 as サーバー タグs settings setting"
    )


@pytest.mark.parametrize("name", list(_BY_NAME))
@pytest.mark.parametrize(
    ("document", "query"),
    [
        ("We lock the bikes.", "bike"),
        ("bikesの設定を保存する", "bike"),
        ("Lock the bike.", "bikesの設定"),
    ],
)
def test_stemmed_documents_and_queries_agree(name: str, document: str, query: str) -> None:
    pytest.importorskip("snowballstemmer")
    with keyword_variant(_BY_NAME[name]):
        assert "bike" in _document(document)
        assert "bike" in _query(query)


def test_porter2_goes_further_than_plurals() -> None:
    pytest.importorskip("snowballstemmer")
    with keyword_variant(_BY_NAME["porter2"]):
        assert _document("throttled throttling throttles") == ["throttl"] * 3
        # Different words can share a stem: what the stem-risk queries ask about
        assert _document("author") == _document("authorization")


def test_synonyms_are_loaded_in_the_form_of_the_variant() -> None:
    from utils.synonyms import get_synonym_dict

    before = get_synonym_dict()
    assert "スポーツ" in before["sports"]
    with keyword_variant(_BY_NAME["plural"]):
        assert "スポーツ" in get_synonym_dict()["sport"]
        assert "スポーツ" in _query("sports")
    assert get_synonym_dict() is before


def test_the_variant_ends_with_the_block() -> None:
    from db import qdrant
    from utils import tokenizer

    names = ("tokenize_for_search", "tokenize_and_reading", "normalize_term")
    before = [getattr(tokenizer, name) for name in names]
    with pytest.raises(ZeroDivisionError), keyword_variant(Variant("x", stem=plural)):
        assert getattr(tokenizer, names[0]) is not before[0]
        raise ZeroDivisionError
    assert [getattr(tokenizer, name) for name in names] == before
    assert qdrant.tokenize_and_reading is tokenizer.tokenize_and_reading


def test_t0_is_the_tokenizer_before_the_ascii_change() -> None:
    try:
        with keyword_variant(T0):
            # ASCII-only text was lowercased and split at spaces only
            assert _document("Set deploy_target.") == ["set", "deploy_target."]
            assert "deploy_target." in _query("Set deploy_target.")
    except RuntimeError as exc:
        pytest.skip(str(exc))  # a shallow checkout has no tags
    with keyword_variant(T1):
        assert _document("Set deploy_target.") == ["set", "deploy", "target"]
