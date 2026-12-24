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
        "run deploy target k 8 s deploy_target, k8s"
    )


@pytest.mark.parametrize("query", ["hello world", "Hello hello HELLO", "don't", "", "  "])
def test_words_the_tokens_already_hold_are_not_repeated(query):
    tokens = build_fulltext_query(query).split()
    assert tokens == list(dict.fromkeys(query.lower().split()))


def test_repeated_words_are_added_once():
    tokens = build_fulltext_query("a_b A_B a_b").split()
    assert tokens == ["a", "b", "a_b"]


@pytest.mark.parametrize("query", ["deploy_target の変更", "v0.217.1 を確認"])
def test_a_query_with_kana_or_kanji_gets_none(query):
    """Its tokens did not change with #3307, nor did those of such documents (but
    for ordinals and texts over the analyzer's input limit)."""
    assert not {"deploy_target", "v0.217.1"} & set(build_fulltext_query(query).split())


def test_a_surface_word_the_synonym_dictionary_holds_is_expanded(monkeypatch):
    monkeypatch.setattr(
        synonyms_module, "get_synonym_dict", lambda: {"deploy": ["rollout"], "a_b": ["group"]}
    )
    assert build_fulltext_query("Deploy A_B c_d").split() == (
        ["deploy", "a", "b", "c", "d", "rollout", "group", "a_b", "c_d"]
    )


def test_such_a_word_is_added_only_as_the_store_splits_words(monkeypatch):
    """Whole, a store that splits at punctuation would count its parts twice."""
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", lambda: {"a-b": ["group"]})
    query = build_fulltext_query("a-b", surface_word=re.compile(r"[^\W_]+"))
    assert query.split() == ["a", "b", "group"]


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
