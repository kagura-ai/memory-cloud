"""#3307: a keyword query also carries the previous form of its words.

Documents written before the change keep the lowercased, space-separated words
as their tokens until the keyword rebuild; a few words are segmented by their
neighbours. A one-word query has to share a token with the document either way.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

import utils.synonyms as synonyms_module
from db.qdrant import search_memories_fulltext
from utils.sparse_vector import hash_token
from utils.tokenizer import build_fulltext_query, tokenize_for_search


def _before(text: str) -> set[str]:
    """The tokens of a document written before #3307."""
    return set(text.lower().split())


def _after(text: str) -> set[str]:
    return set(tokenize_for_search(text).split())


#: ``(query, document)``.
MATRIX = [
    ("deploy_target", "Set deploy_target first"),
    ("v0.217.1", "Shipped v0.217.1 today"),
    ("user@example.com", "Mail user@example.com now"),
    ("state-of-the-art", "A state-of-the-art method"),
    ("k8s", "The k8s cluster"),
    ("oauth2", "oauth2 login flow"),
    ("C#", "written in C# and Go"),
    ("C++", "written in C++"),
    ("v0.2.1", "Shipped v0.2.1 today"),
    ("Q2", "for Q2 only"),
    ("2", "Top 2 priorities"),
    ("c", "the C language"),
    ("ToT", "Use ToT prompting"),
    ("3rd", "the 3rd floor"),
    ("3rd", "3rd"),
    ("Inc.", "Acme Inc. filed"),
    ("Inc.", "Inc."),
]


@pytest.mark.parametrize(("query", "document"), MATRIX)
def test_a_one_word_query_matches_before_between_and_after(query, document):
    before_query, new_query = _before(query), set(build_fulltext_query(query).split())
    assert before_query & _before(document), "old code, old document"
    assert new_query & _before(document), "new code, document not rebuilt yet"
    assert new_query & _after(document), "new code, rebuilt document"


def test_the_query_holds_the_new_tokens_then_the_missing_surface_words(monkeypatch):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    assert build_fulltext_query("Run deploy_target, k8s") == (
        "run deploy target k8s deploy_target,"
    )


@pytest.mark.parametrize("query", ["hello world", "Hello hello HELLO", "don't", "", "  "])
def test_words_the_tokens_already_hold_are_not_repeated(query):
    tokens = build_fulltext_query(query).split()
    assert tokens == list(dict.fromkeys(query.lower().split()))


def test_repeated_words_are_added_once():
    tokens = build_fulltext_query("a_b A_B a_b").split()
    assert tokens == ["a_b"]


#: ``(query, document, whether they share a term)``.
MIXED_WORDS = [
    ("oauth2", "oauth2 login flow", True),
    ("oauth2", "oauth token refresh", True),
    ("oauth2", "Top 2 priorities for Q2: 2 hires", False),
    ("k8s", "deploy to k8s today", True),
    ("k8s", "keep 8 versions in S3", False),
    ("C#", "written in C# and Go", True),
    ("C#", "written in C++", False),
    ("C#", "the C language", False),
    ("C++", "written in C++", True),
    ("C++", "written in C# and Go", False),
    ("C++", "the C language", False),
    ("C", "the C language", True),
    ("v0.210.0", "released v0.210.0", True),
    ("v0.210.0", "returns 0 on success", False),
    ("210", "released v0.210.0", True),
    ("deploy_target", "set deploy_target first", True),
    ("target", "set deploy_target first", True),
    ("3.14", "pi is 3.14.", True),
    ("2", "Top 2 priorities", True),
]


@pytest.mark.parametrize(("query", "document", "shared"), MIXED_WORDS)
def test_a_mixed_word_matches_as_a_word_not_by_its_letters_and_digits(query, document, shared):
    assert bool(set(build_fulltext_query(query).split()) & _after(document)) is shared


@pytest.mark.parametrize(
    ("query", "tokens"),
    [
        ("oauth2", "oauth oauth2"),
        ("k8s", "k8s"),
        ("k8s,", "k8s k8s,"),
        ("C#", "c#"),
        ("C++ (C#)", "c++ c# (c#)"),
        ("v0.210.0", "210 v0.210.0"),
        ("2026-12-24", "2026 2026-12-24"),
        # A letter or a number of its own is a term, also next to a split word.
        ("2", "2"),
        ("(2)", "2 (2)"),
        ("$5", "5 $5"),
        ("oauth2 2", "oauth 2 oauth2"),
        ("c x", "c x"),
        ("C C#", "c c#"),
    ],
)
def test_query_terms_of_mixed_words(monkeypatch, query, tokens):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    assert build_fulltext_query(query) == tokens


def test_a_japanese_query_keeps_the_fragments(monkeypatch):
    """Japanese documents hold only those; the whole word comes last."""
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    terms = build_fulltext_query("k8s の設定").split()
    assert terms[:4] == ["k", "8", "s", "設定"]
    assert terms[-1] == "k8s"


def test_synonyms_of_a_dropped_fragment_are_still_added(monkeypatch):
    """The expansion sees the tokens it saw before; a whole word only as a trigger."""
    monkeypatch.setattr(
        synonyms_module,
        "get_synonym_dict",
        lambda: {"8": ["eight"], "k8s": ["cluster"], "oauth": ["authorization"]},
    )
    assert build_fulltext_query("k8s oauth2").split() == (
        ["k8s", "oauth", "oauth2", "eight", "cluster", "authorization"]
    )


def test_a_query_with_kana_or_kanji_gets_no_previous_form():
    """Its tokens did not change with #3307, nor did those of such documents (but
    for ordinals and texts over the analyzer's input limit). Only a word split
    into single letters or digits is added whole (``v0.217.1``), the form text
    without kana or kanji holds."""
    assert "deploy_target" not in build_fulltext_query("deploy_target の変更").split()
    assert build_fulltext_query("v0.217.1 を確認").split().count("v0.217.1") == 1


def test_a_surface_word_the_synonym_dictionary_holds_is_expanded(monkeypatch):
    monkeypatch.setattr(
        synonyms_module, "get_synonym_dict", lambda: {"deploy": ["rollout"], "a_b": ["group"]}
    )
    assert build_fulltext_query("Deploy A_B c_d").split() == (
        ["deploy", "a_b", "c_d", "rollout", "group"]
    )


def test_such_a_word_is_added_only_as_the_store_splits_words(monkeypatch):
    """Whole, a store that splits at punctuation would count its parts twice."""
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", lambda: {"on-off": ["group"]})
    query = build_fulltext_query("on-off", surface_word=re.compile(r"[^\W_]+"))
    assert query.split() == ["on", "off", "group"]


@pytest.mark.asyncio
async def test_the_qdrant_query_vector_carries_both_forms(monkeypatch):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    client = AsyncMock()
    client.query_points.return_value = SimpleNamespace(points=[])
    with patch("db.qdrant.get_qdrant_client", return_value=client):
        await search_memories_fulltext("u", "deploy_target", str(uuid4()), str(uuid4()))
    vector = client.query_points.await_args.kwargs["query"]
    assert set(vector.indices) == {hash_token(t) for t in ("deploy", "target", "deploy_target")}
    assert set(vector.values) == {1.0}


class TestWholeWordInJapaneseQueries:
    """A query with kana or kanji also carries the whole form of a split word (#3307)."""

    @pytest.mark.parametrize(
        ("query", "whole"),
        [
            ("k8s の設定", "k8s"),
            ("k8sの設定", "k8s"),
            ("C#で書く", "c#"),
            ("oauth2 のログイン", "oauth2"),
            ("v0.210.0 のリリースノート", "v0.210.0"),
        ],
    )
    def test_the_whole_word_is_a_term_next_to_the_fragments(self, query: str, whole: str) -> None:
        from utils.tokenizer import build_fulltext_query, tokenize_for_search

        terms = build_fulltext_query(query).split()
        assert terms.count(whole) == 1
        # The fragments stay: they are the only form Japanese documents hold.
        assert set(tokenize_for_search(query).split()) <= set(terms)

    def test_it_matches_the_whole_token_of_text_without_kana(self) -> None:
        from utils.tokenizer import build_fulltext_query, tokenize_for_search

        document = set(tokenize_for_search("deploy to k8s today").split())
        assert "k8s" in document & set(build_fulltext_query("k8s の設定").split())

    @pytest.mark.parametrize("query", ["設定を確認する", "deploy_target の値", "東京 2026"])
    def test_a_query_without_a_split_word_is_unchanged(self, query: str) -> None:
        from utils.synonyms import expand_query_tokens
        from utils.tokenizer import (
            augment_reading_tokens,
            build_fulltext_query,
            tokenize_and_reading,
        )

        lemmas, reading, morphemes = tokenize_and_reading(query)
        combined = " ".join(
            part
            for part in (lemmas, reading, augment_reading_tokens(query, sudachi_tokens=morphemes))
            if part
        )
        assert build_fulltext_query(query) == expand_query_tokens(combined)


class TestWholeWordLengthLimit:
    def test_a_long_unspaced_word_is_not_stored_twice(self) -> None:
        from utils.tokenizer import tokenize_for_search

        blob = "Ab1" * 40
        assert max(map(len, tokenize_for_search(f"see {blob} here").split())) < 64

    def test_a_word_at_the_limit_keeps_its_whole_form(self) -> None:
        from utils.tokenizer import tokenize_for_search

        word = "a1" * 32
        assert word in tokenize_for_search(f"see {word} here").split()
