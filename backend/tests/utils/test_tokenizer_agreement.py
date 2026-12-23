"""#3307: a word gets the same keyword tokens whatever language surrounds it.

Text without kana or kanji used to be lowercased only, so ``deploy_target`` was
one token in English text and two in Japanese text. Both now go through the
same tokenizer; tokens of Japanese and mixed text did not change.
"""

from __future__ import annotations

import pytest

import utils.tokenizer as tokenizer_module
from utils.sparse_vector import build_query_sparse_vector, build_resource_sparse_vector
from utils.synonyms import expand_query_tokens, expand_synonyms, get_synonym_dict
from utils.tokenizer import (
    build_fulltext_query,
    normalize_term,
    tokenize_and_reading,
    tokenize_for_search,
)

#: ASCII (and ASCII-compatible) text and its tokens.
CASES = [
    ("Hello World", "hello world"),
    ("deploy_target", "deploy target"),
    ("__init__", "init"),
    ("file.py", "file py"),
    ("src/utils/tokenizer.py", "src utils tokenizer py"),
    ("state-of-the-art", "state of the art"),
    ("--flag", "flag"),
    ("user@example.com", "user @ example com"),
    ("a:b", "a b"),
    ("v0.217.1", "v 0 217 1"),
    ("3.14", "3.14"),
    ("1,000", "1,000"),
    ("12345", "12345"),
    ("2026-12-24", "2026 12 24"),
    ("OAuth2", "oauth 2"),
    ("100MB", "100 mb"),
    ("https://example.com/a/b?q=1&x=2#frag", "https example com a b q 1 x 2 frag"),
    ("CamelCase getUserById", "camelcase getuserbyid"),
    ("don't", "don't"),
    ("AT&T", "at&t"),
    ("Connection pooling, bikes.", "connection pooling bikes"),
    ("async def get_user(user_id: str)", "async def get user user id str"),
    ('"quoted" `code` *bold*', "quoted code bold"),
    ("\uff21\uff22\uff23\uff11\uff12\uff13", "abc 123"),
    ("\uff46\uff49\uff4c\uff45\uff0e\uff50\uff59", "file py"),
    ("🚀 ship it 🎉", "ship it"),
    ("привет, мир!", "привет мир"),
    ("★ → ✓", ""),
    ("...", ""),
    ("", ""),
    (" \t\n ", ""),
]

#: Japanese and mixed text: ``(text, tokens, readings, normalize_term)``,
#: captured before #3307. Stored vectors of such text stay valid.
UNCHANGED = [
    (
        "認証エラーを修正する",
        "認証 エラー 修正 為る",
        "ニンショウ エラー シュウセイ スル",
        "認証エラーを修正為る",
    ),
    (
        "引越しの手続きとサーバの移行",
        "引っ越し 手続き サーバー 移行",
        "ヒッコシ テツヅキ サーバ イコウ",
        "引っ越しの手続きとサーバーの移行",
    ),
    (
        "deploy_target を変更した",
        "deploy target 変更 為る",
        "deploy ターゲット ヘンコウ シ",
        "deploy_target を変更為るた",
    ),
    (
        "設定ファイルは src/utils/file.py です。",
        "設定 ファイル src utils file py",
        "セッテイ ファイル エスアールシー utils ファイル py",
        "設定ファイルは src/utils/file.py です。",
    ),
    (
        "問い合わせ先: user@example.com",
        "問い合わせ先 user @ example com",
        "トイアワセサキ ユーザー アット エグザンプル コム",
        "問い合わせ先: user@example.com",
    ),
    (
        "v0.217.1 をリリースした",
        "v 0 217 1 リリース 為る",
        "ボルト レイ ニイチナナ イチ リリース シ",
        "v0.217.1 をリリース為るた",
    ),
    (
        "円周率は3.14、人口は1,000人",
        "円周率 3.14 人口 1,000 人",
        "エンシュウリツ サン．イチヨン ジンコウ イチ,レイレイレイ ニン",
        "円周率は3.14、人口は1,000人",
    ),
    (
        "https://example.com/a/b?q=1&x=2#frag を参照",
        "https example com a b q 1 x 2 frag 参照",
        "https エグザンプル コム a b q イチ x ニ frag サンショウ",
        "https://example.com/a/b?q=1&x=2#frag を参照",
    ),
    (
        "CamelCase と getUserById の命名",
        "camelcase getuserbyid 命名",
        "camelcase getuserbyid メイメイ",
        "camelcase と getuserbyid の命名",
    ),
    (
        "state-of-the-art な手法",
        "state of the art 手法",
        "ステート オブ ザ アート シュホウ",
        "state-of-the-art だ手法",
    ),
    (
        "don't という単語",
        "don't 言う 単語",
        "ドント イウ タンゴ",
        "don't と言う単語",
    ),
    (
        "café résumé の訳",
        "café résumé 訳",
        "café résumé ワケ",
        "café résumé の訳",
    ),
    (
        "ＡＢＣ１２３の全角、ｆｉｌｅ．ｐｙ",
        "abc 123 全角 file py",
        "エービーシー イチニサン ゼンカク ファイル py",
        "abc123の全角、file.py",
    ),
    (
        "🚀 リリース 🎉",
        "リリース",
        "リリース",
        "🚀 リリース 🎉",
    ),
    (
        "한국어 と日本語",
        "日本語",
        "ニホンゴ",
        "한국어 と日本語",
    ),
    (
        "привет の意味",
        "привет 意味",
        "привет イミ",
        "привет の意味",
    ),
    (
        "½ カップの水",
        "カップ 水",
        "カップ ミズ",
        "½ カップの水",
    ),
    (
        "はたらきかたかいかく",
        "働く 方 厳い",
        "ハタラキ カタ イカク",
        "働く方か厳い",
    ),
    (
        "中文文本 with English words, too.",
        "中文 文本 with english words too",
        "チュウブン フミモト ウィズ イングリッシュ words too",
        "中文文本 with english words, too.",
    ),
    (
        "改行を\n含む\tテキスト  Tab",
        "改行 含む テキスト tab",
        "カイギョウ フクム テキスト タブ",
        "改行を\n含む\tテキスト  tab",
    ),
]


@pytest.mark.parametrize(("text", "expected"), CASES)
def test_tokens_of_text_without_kana_or_kanji(text, expected):
    assert tokenize_for_search(text) == expected
    assert tokenize_and_reading(text) == (expected, "", None)


@pytest.mark.parametrize("text", [text for text, _ in CASES])
def test_the_same_text_has_the_same_tokens_inside_japanese_text(text):
    prefix, *embedded = tokenize_for_search(f"設定 {text}").split()
    assert prefix == "設定"
    assert tokenize_for_search(text).split() == embedded


@pytest.mark.parametrize(("text", "tokens", "readings", "term"), UNCHANGED)
def test_tokens_of_japanese_and_mixed_text_are_unchanged(text, tokens, readings, term):
    assert tokenize_for_search(text) == tokens
    assert tokenize_and_reading(text)[:2] == (tokens, readings)
    assert normalize_term(text) == term


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("café résumé", "cafe resume"),
        ("cafe\u0301", "cafe"),
        ("Việt", "viet"),
        # Only marks on a Latin letter are folded: here they are other letters.
        ("Straße đ", "straße đ"),
        ("йод", "йод"),
    ],
)
def test_accents_are_folded(text, expected):
    assert tokenize_for_search(text) == expected


@pytest.mark.parametrize("text", ["한국어 텍스트", "สวัสดี ชาวโลก", "مرحبا بالعالم", "नमस्ते दुनिया"])
def test_words_of_scripts_the_dictionary_does_not_know_are_kept(text):
    """The dictionary files them under symbols; dropped, such a memory would
    have no keyword token at all."""
    assert tokenize_for_search(text) == text


def test_punctuation_around_such_words_is_dropped():
    assert tokenize_for_search("한국어, API를 (검색).") == "한국어 api 를 검색"


def test_text_longer_than_one_tokenizer_call_is_split_at_whitespace():
    """The tokenizer refuses more than 49,149 bytes; a resource document is not cut."""
    words = 20_000
    assert tokenize_for_search("deploy_target, " * words).split() == ["deploy", "target"] * words


def test_a_long_run_without_whitespace_is_tokenized():
    tokens = tokenize_for_search("a_" * 40_000).split()
    assert tokens == ["a"] * 40_000


def test_a_tokenizer_failure_falls_back_to_lowercase(monkeypatch):
    def broken():
        raise RuntimeError("no dictionary")

    monkeypatch.setattr(tokenizer_module, "_get_sudachi", broken)
    assert tokenize_for_search("Deploy target") == "deploy target"


@pytest.mark.parametrize(
    ("query", "document"),
    [
        ("deploy_target", "本番の deploy_target を変更した"),
        ("bikes", "We sell bikes."),
        ("bikes.", "自転車 (bikes) の話"),
        ("cafe", "The café is open"),
        ("deploy_target の変更", "Set deploy_target first."),
    ],
)
def test_a_query_overlaps_the_document_vector(query, document):
    doc, _ = build_resource_sparse_vector(document)
    indices, _ = build_query_sparse_vector(build_fulltext_query(query))
    wanted, _ = build_query_sparse_vector(tokenize_for_search(query.removesuffix(" の変更")))
    assert set(wanted) <= set(indices)
    assert set(wanted) <= set(doc)


def test_synonym_terms_have_the_form_of_the_keyword_tokens():
    assert normalize_term("Blu-ray") == "blu ray"
    assert "blu ray" in expand_synonyms("ブルーレイ")
    assert {"blu", "ray"} <= set(expand_query_tokens("ブルーレイ").split())


def test_a_synonym_term_keeps_its_accents():
    """Folded, "résumé" would expand every query with the verb "resume"."""
    assert normalize_term("résumé") == "résumé"
    assert expand_synonyms("resume") == ["resume"]
    assert "résumé" in expand_synonyms("概要")


def test_escaped_characters_of_the_synonym_file_are_decoded():
    assert "b/s" in expand_synonyms("貸借対照表")
    assert not any("\\u00" in term for term in get_synonym_dict())
