"""#3307: a keyword query also carries the previous form of its words.

A query without kana or kanji: its words as typed. One with them: the pieces
its mixed letter-digit words used to be cut to. Of a name with its number
(``python3``) every query has the name and the whole word, not the number.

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
from utils.tokenizer import (
    augment_reading_tokens,
    build_fulltext_query,
    tokenize_and_reading,
    tokenize_for_search,
)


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
    assert tokens == ["a", "b", "a_b"]


#: ``(query, document, whether they share a term)``.
MIXED_WORDS = [
    ("oauth2", "oauth2 login flow", True),
    ("oauth2", "OAuth2 認証の設定", True),
    ("oauth2", "Top 2 priorities for Q2: 2 hires", False),
    # A name with its number: the name matches, the number alone does not.
    ("oauth2", "oauth token refresh", True),
    ("oauth", "oauth2 login flow", True),
    ("oauth", "OAuth2 認証の設定", True),
    ("oauth", "oauth2認証", True),
    # A query with kana or kanji keeps the number, as it always did.
    ("oauth2 の設定", "Top 2 priorities for Q2: 2 hires", True),
    ("oauth2 setup", "Top 2 priorities for Q2: 2 hires", False),
    ("Python", "Python3で書く", True),
    ("Python", "install python3 today", True),
    ("python3", "Python3で書く", True),
    ("python3", "install python3 today", True),
    ("python3", "the 3 rules", False),
    ("iPhone", "iPhone15を購入した", True),
    ("iPhoneの価格", "iPhone15を購入した", True),
    ("iPhone15の価格", "iPhone15を購入した", True),
    ("Windows", "Windows11にアップグレード", True),
    ("100mb", "paid 100 yen", False),
    ("100", "100MBのファイル", True),
    ("100", "a 100mb file", True),
    ("100mb", "100MBのファイル", True),
    ("docker", "1Docker の設定 2k8s の設定", True),
    # Known miss: a digit in front of a run with single letters (one token).
    ("k8s", "1Docker の設定 2k8s の設定", False),
    ("k8s", "deploy to k8s today", True),
    ("k8s", "k8s-based deploy pipeline", True),
    ("k8s", "[k8s](docs/k8s.md)", True),
    ("k8s", "k8sの設定", True),
    ("k8s", "keep 8 versions in S3", False),
    ("s3", "S3/GCS", True),
    ("v2", "/api/v2/users", True),
    ("e2e", "e2e-tests", True),
    ("C#", "written in C# and Go", True),
    ("C#", "C#の勉強を始めた", True),
    ("C#", "written in C++", False),
    ("C#", "the C language", False),
    ("C++", "written in C++", True),
    ("C++", "written in C# and Go", False),
    ("C++", "the C language", False),
    ("C", "the C language", True),
    ("v0.210.0", "released v0.210.0", True),
    ("210", "released v0.210.0", True),
    ("deploy_target", "set deploy_target first", True),
    ("target", "set deploy_target first", True),
    ("2", "Top 2 priorities", True),
    ("k8s の設定", "deploy to k8s today", True),
    ("C#で書く", "written in C# and Go", True),
]


@pytest.mark.parametrize(("query", "document", "shared"), MIXED_WORDS)
def test_a_mixed_word_matches_as_a_word_not_by_its_letters_and_digits(query, document, shared):
    assert bool(set(build_fulltext_query(query).split()) & _after(document)) is shared


@pytest.mark.parametrize(
    ("query", "tokens"),
    [
        # Of a name with its number, the name and the whole word.
        ("oauth2", "oauth oauth2"),
        ("python3", "python python3"),
        ("Python3, python3", "python python3 python3,"),
        ("100mb", "mb 100mb"),
        ("abc123def", "abc123def"),
        ("python 3", "python 3"),
        ("yo2", "yo2"),
        ("21st 2nd", "21st 2nd"),
        ("#12", "12 #12"),
        ("k8s", "k8s"),
        ("k8s,", "k8s k8s,"),
        ("C#", "c#"),
        ("C++ (C#)", "c++ c# (c#)"),
        ("v0.210.0", "v0 210 0 v0.210.0"),
        ("k8s-based", "k8s based k8s-based"),
        ("(2)", "2 (2)"),
        ("C C#", "c c#"),
    ],
)
def test_query_terms_of_mixed_words(monkeypatch, query, tokens):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    assert build_fulltext_query(query) == tokens


#: ``(query with kana or kanji, its new terms, the pieces of the time before)``.
JAPANESE_QUERIES = [
    ("k8s の設定", "k8s 設定", "k 8 s"),
    ("k8sの設定", "k8s 設定", "k 8 s"),
    ("C#で書く", "c# 書く", "c"),
    ("C++ と C#", "c++ c#", "c"),
    ("oauth2 のログイン", "oauth2 ログイン", "oauth"),
    ("v0.210.0 を確認", "v0 210 0 確認", "v"),
    ("第21st回", "21st 回", "21 st"),
    ("k8s と k 8 s の違い", "k8s k 8 s 違い", ""),
    ("\uff2b\uff18\uff33の設定", "k8s 設定", "k 8 s"),
]


@pytest.mark.parametrize(("query", "terms", "pieces"), JAPANESE_QUERIES)
def test_a_japanese_query_also_carries_the_pieces(monkeypatch, query, terms, pieces):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    tokens = build_fulltext_query(query).split()
    assert set(terms.split()) | set(pieces.split()) <= set(tokens)
    assert len(tokens) == len(set(tokens))


@pytest.mark.parametrize(
    ("query", "tokens"),
    [
        ("iPhone15の価格", "iphone 15 iphone15 価格 アイフォーン カカク"),
        ("oauth2 の設定", "oauth 2 oauth2 設定 oauth セッテイ"),
        ("100MB の設定", "100 mb 100mb 設定 メガバイト セッテイ"),
    ],
)
def test_a_japanese_query_keeps_the_number_of_a_name_without_its_reading(
    monkeypatch, query, tokens
):
    """As written only: 15 is read イチゴ, as is 苺. It tells "Windows 11" from "Windows 10"."""
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    terms = build_fulltext_query(query).split()
    assert terms[: len(set(tokens.split()))] == list(dict.fromkeys(tokens.split()))
    assert not {"イチゴ", "ニ", "ヒャク"} & set(terms)


@pytest.mark.parametrize("query", ["iPhone15 price", "oauth2", "100MB file"])
def test_the_number_of_a_name_is_no_term_of_a_query_without_kana(monkeypatch, query):
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    assert not {"15", "2", "100"} & set(build_fulltext_query(query).split())


@pytest.mark.parametrize(
    ("query", "before", "shared"),
    [
        ("Python", "python 3 書く", True),
        ("python3", "python 3 書く", True),
        ("Python3 の本", "python 3 書く", True),
        # The row of a text without kana or kanji holds its words as written.
        ("python", "install python3 today", False),
        ("python3", "install python3 today", True),
        ("oauth2", "oauth 2 認証", True),
    ],
)
def test_a_name_with_its_number_and_rows_not_rebuilt_yet(query, before, shared):
    assert bool(set(build_fulltext_query(query).split()) & set(before.split())) is shared


@pytest.mark.parametrize(
    ("query", "document", "before"),
    [
        # As such rows were written before: mixed words in pieces.
        ("k8s の設定", "k8s の設定", "k 8 s 設定"),
        ("k8s を使う", "k8s で運用", "k 8 s 運用"),
        ("C#とは", "C#の勉強を始めた", "c 勉強 始める"),
        ("v0.217.1 とは", "v0.217.1 をリリースした", "v 0 217 1 リリース 為る"),
        ("第21st回", "21st の日", "21 st 日"),
    ],
)
def test_a_japanese_query_matches_a_japanese_document_before_and_after(query, document, before):
    terms = set(build_fulltext_query(query).split())
    assert terms & set(before.split()), "document not rebuilt yet"
    assert terms & _after(document), "rebuilt document"


def test_a_query_without_kana_or_kanji_gets_no_pieces(monkeypatch):
    """Such a query found no such row before either."""
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    assert build_fulltext_query("k8s cluster") == "k8s cluster"


def test_synonyms_of_the_joined_word_and_of_the_pieces(monkeypatch):
    monkeypatch.setattr(
        synonyms_module,
        "get_synonym_dict",
        lambda: {"8": ["eight"], "k8s": ["cluster"], "oauth": ["authorization"]},
    )
    assert build_fulltext_query("k8s oauth2").split() == (
        ["k8s", "oauth", "oauth2", "cluster", "authorization"]
    )
    assert build_fulltext_query("k8s oauth2 の").split() == (
        ["k8s", "oauth", "2", "oauth2", "k", "8", "s", "cluster", "authorization", "eight"]
    )


@pytest.mark.parametrize(
    ("name", "query"), [("python", "python3"), ("python", "Python3 の本"), ("usb", "USB3 hub")]
)
def test_the_name_in_a_name_with_its_number_expands_its_synonyms(name, query):
    synonyms = synonyms_module.expand_query_tokens(name).split()[1:]
    assert synonyms
    assert set(synonyms) <= set(build_fulltext_query(query).split())


def test_a_query_with_kana_or_kanji_gets_no_words_as_typed():
    assert "deploy_target" not in build_fulltext_query("deploy_target の変更").split()
    assert "v0.217.1" not in build_fulltext_query("v0.217.1 を確認").split()


def test_a_surface_word_the_synonym_dictionary_holds_is_expanded(monkeypatch):
    monkeypatch.setattr(
        synonyms_module, "get_synonym_dict", lambda: {"deploy": ["rollout"], "a_b": ["group"]}
    )
    assert build_fulltext_query("Deploy A_B c_d").split() == (
        ["deploy", "a", "b", "c", "d", "rollout", "group", "a_b", "c_d"]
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


@pytest.mark.parametrize("query", ["設定を確認する", "deploy_target の値", "東京 2026"])
def test_a_japanese_query_without_a_mixed_word_is_unchanged(query):
    lemmas, reading, morphemes = tokenize_and_reading(query)
    combined = " ".join(
        part
        for part in (lemmas, reading, augment_reading_tokens(query, sudachi_tokens=morphemes))
        if part
    )
    assert build_fulltext_query(query) == synonyms_module.expand_query_tokens(combined)
