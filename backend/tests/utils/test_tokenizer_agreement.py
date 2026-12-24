"""#3307: a text gets the same keyword tokens on its own and inside Japanese text.

Text without kana or kanji used to be lowercased only, so ``deploy_target`` was
one token in English text and two in Japanese text. Both now go through the
same tokenizer. A run of ASCII letters and digits is a token in either text
(``JOINED``: ``k8s``, the analyzer cuts it to ``k 8 s``), next to its pieces
where these are words and numbers (``PARTED``: ``python 3 python3``), and keeps
the + or # after it (``c#``). Apart from such words and texts over the analyzer's input
limit, tokens of Japanese and mixed text did not change (``UNCHANGED``).

One declared difference: only text without kana or kanji keeps words the
dictionary files under a part of speech that is dropped from Japanese text
(``STOP_CLASS_WORDS``: ``ToT``, ``Yo``).

A few words still depend on their neighbours, in either language
(``CONTEXT_DEPENDENT``): the dictionary segments the whole text, not word by
word. ``tests/utils/test_query_surface_words.py`` covers what a query does
about them.
"""

from __future__ import annotations

import re
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

import utils.tokenizer as tokenizer_module
from services.memory_service import memory_keyword_tokens
from utils.sparse_vector import build_query_sparse_vector, build_resource_sparse_vector
from utils.synonyms import (
    _load_synonyms,
    expand_query_tokens,
    expand_synonyms,
    get_synonym_dict,
)
from utils.text import normalize_for_search
from utils.tokenizer import (
    augment_reading_tokens,
    build_fulltext_query,
    normalize_term,
    text_to_reading,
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
    ("3.14", "3.14"),
    ("1,000", "1,000"),
    ("12345", "12345"),
    ("CamelCase getUserById", "camelcase getuserbyid"),
    ("don't", "don't"),
    ("AT&T", "at&t"),
    ("Connection pooling, bikes.", "connection pooling bikes"),
    ("async def get_user(user_id: str)", "async def get user user id str"),
    ('"quoted" `code` *bold*', "quoted code bold"),
    ("\uff46\uff49\uff4c\uff45\uff0e\uff50\uff59", "file py"),
    ("🚀 ship it 🎉", "ship it"),
    ("привет, мир!", "привет мир"),
    ("café résumé", "café résumé"),
    ("Việt Straße đ йод", "việt straße đ йод"),
    ("★ → ✓", ""),
    ("...", ""),
    ("", ""),
    (" \t\n ", ""),
]

#: ``(text, tokens)``: a run whose pieces are words and numbers keeps them and
#: adds the whole word after them.
PARTED = [
    ("python3", "python 3 python3"),
    ("Python3", "python 3 python3"),
    ("oauth2", "oauth 2 oauth2"),
    ("iPhone15", "iphone 15 iphone15"),
    ("Windows11", "windows 11 windows11"),
    ("MD5", "md 5 md5"),
    ("IPv6", "ipv 6 ipv6"),
    ("base64", "base 64 base64"),
    ("utf8", "utf 8 utf8"),
    ("mp3", "mp 3 mp3"),
    ("html5", "html 5 html5"),
    ("100MB", "100 mb 100mb"),
    ("2FA", "2 fa 2fa"),
    ("1Docker", "1 docker 1docker"),
    ("python3 python3", "python 3 python3 python 3 python3"),
    ("(python3), oauth2.", "python 3 python3 oauth 2 oauth2"),
    ("python3-based", "python 3 python3 based"),
    ("#python3", "python 3 python3"),
    ("#9ab", "9 ab 9ab"),  # "#9" is one morpheme at the start of a text
    ("python3+", "python 3 python3"),  # "or later": the word is found by itself
    ("10th2", "10th2"),
    ("\uff30\uff59\uff54\uff48\uff4f\uff4e\uff13", "python 3 python3"),
    # A particle to the dictionary: only the whole word is kept, in any text.
    ("yo2", "2 yo2"),
    # Two words, the second a decimal: no run.
    ("python3.11", "python 3.11"),
]

#: ``(text, tokens)``: a run of letters and digits with a single letter in it is
#: one token, punctuation separates, and a run of + or # stays with the word it
#: follows.
JOINED = [
    *PARTED,
    ("2k8s", "2k8s"),
    ("H2O", "h2o"),
    ("a4", "a4"),
    ("a1b2c3", "a1b2c3"),
    ("k8s", "k8s"),
    ("K8s", "k8s"),
    ("OAuth2.0", "oauth 2.0"),  # 2.0 is one number to the dictionary
    ("e2e", "e2e"),
    ("S3", "s3"),
    ("x86", "x86"),
    ("x86_64", "x86 64"),
    ("v0", "v0"),
    ("v0.210.0", "v0 210 0"),
    ("(v0.217.1)", "v0 217 1"),
    ("h264", "h264"),
    ("i18n", "i18n"),
    ("p99", "p99"),
    ("3D", "3d"),
    ("w3c", "w3c"),
    ("Q2", "q2"),
    ("0x1F", "0x1f"),
    ("1e10", "1e10"),
    ("iPhone15s", "iphone 15 s iphone15s"),
    ("a1b2c3d4e5f6", "a1b2c3d4e5f6"),
    ("k8s-based", "k8s based"),
    ("S3/GCS", "s3 gcs"),
    ("/api/v2/users", "api v2 users"),
    ("[k8s](k8s.md)", "k8s k8s md"),
    ("key=k8s,", "key k8s"),
    ("user's", "user s"),
    ("2026-12-24", "2026 12 24"),
    ("192.168.0.1", "192 168 0 1"),
    ("10:00am", "10 00 am 00am"),
    ("k8s k8s", "k8s k8s"),
    ("k 8 s", "k 8 s"),
    ("New York2 hotels", "new york 2 hotels"),  # a name kept with its space
    # Full-width forms.
    ("\uff21\uff22\uff23\uff11\uff12\uff13", "abc 123 abc123"),
    ("\uff2b8\uff33", "k8s"),
    ("\uff23\uff0b\uff0b", "c++"),
    ("\uff23\uff03", "c#"),
    # A footnote mark is no part of the word before it.
    ("word\u00b9", "word 1"),
    # What the dictionary keeps whole.
    ("USB-C", "usb-c"),
    ("t-shirt", "t-shirt"),
    ("3.14", "3.14"),
    # + and # after a word.
    ("C++", "c++"),
    ("C#", "c#"),
    ("F#", "f#"),
    ("g++", "g++"),
    ("k8s+", "k8s"),
    ("5G+", "5g"),
    ("abc123def", "abc123def"),  # an id: no name with its number
    ("utf8mb4", "utf 8 mb 4 utf8mb4"),
    ("f1a0bad3", "f1a0bad3"),
    ("5abc8f67", "5abc8f67"),
    ("G+", "g"),  # one "+" is "and" or "or more"
    ("Disney+", "disney"),  # a word of the dictionary, cut before the sign in other text
    ("(C++), C#.", "c++ c#"),
    ("C++)", "c++"),
    ("C#/F#", "c# f#"),
    ("C++-like", "c++ like"),
    ("C+", "c"),
    ("C C#", "c c#"),
    # Not where a letter or digit follows, nor in front of a word.
    ("C++11", "c 11"),
    ("C#7", "c 7"),
    ("a+b", "a b"),
    ("g+b", "g b"),
    ("g++b", "g b"),
    ("a1+b2", "a1 b2"),
    ("2+3", "2 3"),
    ("#tag", "tag"),
    ("issue #12", "issue 12"),
    ("repo#12", "repo 12"),
    ("C #", "c"),
    ("2 + 3", "2 3"),
    ("- + #", ""),
    ("++i", "i"),
]

#: Words of the classes dropped from Japanese text: a sentence-final particle
#: and "emoticons" of letters.
STOP_CLASS_WORDS = [
    ("Use ToT prompting", "use tot prompting"),
    ("Yo quiero agua", "yo quiero agua"),
    ("orz", "orz"),
    ("OTL", "otl"),
    ("TOT", "tot"),
]

#: Japanese and mixed text: ``(text, tokens, readings, normalize_term)``,
#: captured before #3307: stored vectors of such text stay valid. The two words
#: of ``JOINED_IN_JAPANESE`` are the exception.
JOINED_IN_JAPANESE = {
    "v0.217.1 をリリースした": "v 0 217 1 リリース 為る",
    "ＡＢＣ１２３の全角、ｆｉｌｅ．ｐｙ": "abc 123 全角 file py",
}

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
        "v0 217 1 リリース 為る",
        "v0 ニイチナナ イチ リリース シ",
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
        "abc 123 abc123 全角 file py",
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


@pytest.mark.parametrize(("text", "expected"), JOINED)
def test_tokens_of_a_run_of_letters_and_digits(text, expected):
    assert tokenize_for_search(text) == expected
    assert tokenize_and_reading(text) == (expected, "", None)


@pytest.mark.parametrize(
    "template", ["設定 {}", "設定 {} を使う", "「{}」の設定", "deploy {} today の件", "{}の設定"]
)
@pytest.mark.parametrize(("text", "expected"), JOINED)
def test_a_run_has_the_same_tokens_inside_japanese_text(text, expected, template):
    around = tokenize_for_search(template.format(" ")).split()
    tokens = tokenize_for_search(template.format(text)).split()
    index = around.index("today") if "today" in around else len(around)
    before = {"設定 {}": 1, "設定 {} を使う": 1, "deploy {} today の件": 1}.get(template, 0)
    assert index >= before
    assert tokens == [*around[:before], *expected.split(), *around[before:]]
    assert tokenize_and_reading(template.format(text))[0].split() == tokens


def test_a_joined_word_next_to_kana_or_kanji():
    assert tokenize_for_search("k8sの設定") == "k8s 設定"
    assert tokenize_for_search("MP3プレーヤー") == "mp 3 mp3 プレーヤー"
    assert tokenize_for_search("A4用紙") == "a4 用紙"
    assert tokenize_for_search("C#で書く") == "c# 書く"
    assert tokenize_for_search("C++とC#の違い") == "c++ c# 違い"
    assert tokenize_for_search("第2回") == "第 2 回"


def test_the_pieces_keep_their_readings_and_the_whole_word_adds_none():
    text = "Python3で書く"
    lemmas, readings, morphemes = tokenize_and_reading(text)
    assert (lemmas, readings) == ("python 3 python3 書く", "パイソン サン カク")
    assert text_to_reading(text) == readings
    assert morphemes is not None
    assert "".join(m.surface() for m in morphemes) == text
    # A query's run of readings leaves out the number, as the query does.
    assert augment_reading_tokens("Python3の本", morphemes) == ""
    assert augment_reading_tokens("Python3設定の本") == "パイソンセッテイ"


def test_a_joined_word_has_one_reading_the_word_itself():
    text = "設定 k8s を C# で使う"
    lemmas, readings, morphemes = tokenize_and_reading(text)
    assert (lemmas, readings) == ("設定 k8s c# 使う", "セッテイ k8s c# ツカウ")
    assert text_to_reading(text) == readings
    assert morphemes is not None
    assert "".join(m.surface() for m in morphemes) == text


@pytest.mark.parametrize(("text", "expected"), STOP_CLASS_WORDS)
def test_a_word_is_kept_whatever_its_part_of_speech(text, expected):
    assert tokenize_for_search(text) == expected


@pytest.mark.parametrize("path", ["docs/concepts.md", "backend/src/utils/tokenizer.py"])
def test_no_letter_or_digit_of_ascii_text_is_dropped(path):
    """Each word's tokens hold all of its letters and digits, in order.

    A word with a number in it can hold them twice, as pieces and as a whole.
    """
    text = (Path(__file__).parents[3] / path).read_text(encoding="utf-8")
    words = {word for word in text.split() if word.isascii() and re.search("[A-Za-z0-9]", word)}
    assert len(words) > 300
    for word in words:
        wanted = re.sub("[^a-z0-9]", "", word.lower())
        kept = re.sub("[^a-z0-9]", "", tokenize_for_search(word))
        if kept != wanted:
            assert re.search("[a-z][0-9]|[0-9][a-z]", word.lower()), word
            rest = iter(kept)
            assert all(char in rest for char in wanted), word


@pytest.mark.parametrize("text", [text for text, _ in CASES])
def test_the_same_text_has_the_same_tokens_inside_japanese_text(text):
    prefix, *embedded = tokenize_for_search(f"設定 {text}").split()
    assert prefix == "設定"
    assert tokenize_for_search(text).split() == embedded


def test_the_words_of_japanese_text_that_did_change():
    changed = {text: tokens for text, tokens, *_ in UNCHANGED if text in JOINED_IN_JAPANESE}
    assert changed.keys() == JOINED_IN_JAPANESE.keys()
    assert all(changed[text] != before for text, before in JOINED_IN_JAPANESE.items())


@pytest.mark.parametrize(("text", "tokens", "readings", "term"), UNCHANGED)
def test_tokens_of_japanese_and_mixed_text(text, tokens, readings, term):
    assert tokenize_for_search(text) == tokens
    assert tokenize_and_reading(text)[:2] == (tokens, readings)
    assert normalize_term(text) == term


#: ``(alone, its tokens, a text around it, that text's tokens)``: the same
#: word, segmented differently by its neighbours.
CONTEXT_DEPENDENT = [
    # Abbreviations with a final period.
    ("Inc.", "inc", "Acme Inc. filed", "acme inc. filed"),
    # A symbol that opens the text, or stands next to a space.
    ("^user", "^ user", "a ^user", "a user"),
    ("me@example", "me @ example", "me @ example", "me example"),
    # An ordinal with a thousands separator.
    ("1,001st", "1,001 st", "the 1,001st day", "the 1 001st day"),
    # A decimal right before a sentence-final period.
    ("3.14", "3.14", "pi is 3.14.", "pi is 3 14"),
]

#: Of these, the words a query for them alone does not find in the text.
NOT_REACHED = {"1,001st", "3.14"}


@pytest.mark.parametrize(("alone", "tokens", "text", "text_tokens"), CONTEXT_DEPENDENT)
def test_words_whose_tokens_depend_on_their_neighbours(alone, tokens, text, text_tokens):
    """Documented, not wanted: a change here is a change of the dictionary."""
    assert tokenize_for_search(alone) == tokens
    assert tokenize_for_search(text) == text_tokens
    # The neighbours decide, not the language: Japanese text around it agrees.
    assert tokenize_for_search(f"設定 {text}") == f"設定 {text_tokens}"
    # A query for the word alone reaches the text, but for two.
    reached = set(build_fulltext_query(alone).split()) & set(text_tokens.split())
    assert bool(reached) is (alone not in NOT_REACHED)


#: ``(text, tokens)``. The dictionary cuts an ordinal by its neighbours ("3rd"
#: alone -> 3 + rd, "the 21st century" -> 2 + 1st); the fragments are joined.
ORDINALS = [
    ("3rd", "3rd"),
    ("3RD", "3rd"),
    ("the 3rd floor", "the 3rd floor"),
    ("the 21st century", "the 21st century"),
    ("on the 101st day", "on the 101st day"),
    ("(21st)", "21st"),
    ("21st.", "21st"),
    ("21st-century", "21st century"),
    ("x_21st", "x 21st"),
    ("#91st", "91st"),
    ("1st/22nd", "1st 22nd"),
    ("\uff12\uff11\uff53\uff54 floor", "21st floor"),
    # Not across whitespace; a longer word is one token as well.
    ("21 st", "21 st"),
    ("2 1st", "2 1st"),
    ("v21st", "v21st"),
    ("21sts", "21 sts 21sts"),
    ("1.5th", "1.5 th"),
]


@pytest.mark.parametrize(("text", "tokens"), ORDINALS)
def test_an_ordinal_is_one_token_whatever_stands_next_to_it(text, tokens):
    assert tokenize_for_search(text) == tokens
    assert tokenize_for_search(f"設定 {text}") == f"設定 {tokens}"
    assert tokenize_and_reading(f"設定 {text}")[0] == f"設定 {tokens}"


@pytest.mark.parametrize("template", ["{}", "the {} day", "on the {}.", "{}-x", "第{}回", "{}の日"])
def test_ordinals_of_every_ending_are_joined(template):
    for number in range(1, 125):
        teen = 10 <= number % 100 <= 20
        ending = "th" if teen else {1: "st", 2: "nd", 3: "rd"}.get(number % 10, "th")
        ordinal = f"{number}{ending}"
        assert ordinal in tokenize_for_search(template.format(ordinal)).split()


def test_a_joined_ordinal_has_one_reading_the_ordinal_itself():
    """One reading per token; the fragments' readings (ニ + ファースト) say nothing."""
    lemmas, readings, morphemes = tokenize_and_reading("第21st回の会議")
    assert lemmas == "第 21st 回 会議"
    assert readings == "ダイ 21st カイ カイギ"
    assert text_to_reading("第21st回の会議") == readings
    assert morphemes is not None
    assert [m.surface() for m in morphemes] == ["第", "21st", "回", "の", "会議"]
    assert augment_reading_tokens("第21st回のひ", morphemes) == "ダイ21stカイ"
    # One the dictionary has as a word keeps its reading.
    assert tokenize_and_reading("設定 the 3rd floor")[1] == "セッテイ ザ サード フロア"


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


def test_long_text_keeps_each_mixed_word_whole():
    words = 20_000
    assert tokenize_for_search("k8s, " * words).split() == ["k8s"] * words


@pytest.mark.parametrize(
    "text",
    [
        "Use k8s and v0.210.0, then C# in deploy_target.\n" * 1_500,
        "引越しの設定ファイルを k8s で確認しました。" * 1_500,
        "0.1234,56.789,k8s,-3\n" * 2_000,
        "x" * 11_990 + " C++ k8s 3rd " + "y" * 11_990,
    ],
)
def test_tokens_of_a_long_text_are_those_of_its_pieces(text):
    pieces = list(tokenizer_module._sudachi_pieces(text))
    assert "".join(pieces) == text
    assert len(pieces) > 1
    assert all(0 < len(piece) <= 12_000 for piece in pieces)
    concatenated = [t for piece in pieces for t in tokenize_for_search(piece).split()]
    assert tokenize_for_search(text).split() == concatenated


def test_no_tokenizer_call_gets_more_than_one_piece(monkeypatch):
    """The analyzer's time grows faster than the text on number-heavy input."""
    real, sizes = tokenizer_module._get_sudachi(), []

    class Counting:
        def tokenize(self, text):
            sizes.append(len(text))
            return real.tokenize(text)

    monkeypatch.setattr(tokenizer_module, "_get_sudachi", Counting)
    text = "0.1234,56.789\n" * 3_000
    tokenize_for_search(text)
    tokenize_and_reading("設定 " + text)
    text_to_reading("設定 " + text)
    assert max(sizes) <= 12_000


def test_threads_can_tokenize_at_the_same_time():
    """One analyzer cannot be shared by threads: a call that fails would
    silently index the lowercased text."""
    text = "Set deploy_target, k8s の設定。" * 400
    wanted = tokenize_for_search(text)
    results: list[str] = []

    def work() -> None:
        results.extend(tokenize_for_search(text) for _ in range(10))

    threads = [threading.Thread(target=work) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 40
    assert set(results) == {wanted}


def test_a_long_run_without_whitespace_is_tokenized():
    tokens = tokenize_for_search("a_" * 40_000).split()
    assert tokens == ["a"] * 40_000


def _one_call(text: str) -> tuple[str, str]:
    """Tokens and readings of one tokenizer call over the whole text."""
    kept = [
        token
        for token in tokenizer_module._get_sudachi().tokenize(text)
        if token.part_of_speech()[0] not in tokenizer_module._STOP_POS
    ]
    return (
        " ".join(tokenizer_module._lemma(token) for token in kept),
        " ".join(token.reading_form() for token in kept),
    )


SENTENCE = "引越しの設定ファイルを確認しました。"


@pytest.mark.parametrize(
    "text",
    [
        SENTENCE,
        "short text with 漢字 and deploy_target",
        "認証設定" * 3_000,
        "あ" * 12_000,
    ],
)
def test_a_text_of_one_piece_is_one_tokenizer_call(text):
    assert len(text) <= 12_000
    lemmas, readings = _one_call(text)
    assert tokenize_for_search(text) == lemmas
    assert tokenize_and_reading(text)[:2] == (lemmas, readings)
    assert text_to_reading(text) == readings


@pytest.mark.parametrize("sentence", [SENTENCE, SENTENCE[:-1] + "、", SENTENCE[:-1] + "\n"])
def test_long_japanese_text_gets_real_tokens_and_readings(sentence):
    """Cut after 。 or 、 or at a line break, so no word is split."""
    count = 60_000 // len(sentence.encode()) + 1
    text = sentence * count
    assert len(text.encode()) > 60_000
    lemmas, readings = _one_call(sentence)
    assert tokenize_for_search(text).split() == lemmas.split() * count
    long_lemmas, long_readings, morphemes = tokenize_and_reading(text)
    assert long_lemmas.split() == lemmas.split() * count
    assert long_readings.split() == readings.split() * count
    assert morphemes
    assert text_to_reading(text) == long_readings


def test_long_japanese_text_without_a_break_is_cut_hard():
    tokens = tokenize_for_search("認証設定" * 6_000).split()
    assert set(tokens) == {"認証", "設定"}
    assert len(tokens) == 12_000


@pytest.mark.parametrize(
    "record",
    [
        '{"名前":"設定","値":"deploy_target","list":[1,2,3]},',
        "これは設定です！次の文です？",
        "「引越しの確認」",
    ],
)
def test_long_text_without_whitespace_is_cut_after_punctuation(record):
    text = record * 3_000
    assert len(text.encode()) > 49_149
    assert tokenize_for_search(text).split() == tokenize_for_search(record).split() * 3_000


def test_a_word_of_long_text_is_not_split_at_a_piece_border():
    words = 12_000
    assert (
        tokenize_for_search("設定 " + "deployment " * words).split()
        == ["設定"] + ["deployment"] * words
    )


def test_a_piece_that_grows_past_the_limit_is_retried_in_halves():
    """The library normalizes first (one character here becomes four) and
    refuses more than 65,535 bytes after it."""
    text = "は" + "㍿ " * 5_900
    assert len(text) <= 12_000
    with pytest.raises(Exception, match="65535"):
        tokenizer_module._get_sudachi().tokenize(text)
    lemmas, readings, _ = tokenize_and_reading(text)
    assert lemmas == tokenize_for_search(text)
    assert lemmas.split().count("株式会社") == 5_900
    assert readings.split().count("カブシキガイシャ") == 5_900


def test_a_retried_piece_is_cut_near_its_middle():
    """The only space is at its start: cut there, the other half fails again."""
    text = "あ " + "㍿" * 10_900
    assert len(text) <= 12_000
    tokens = tokenize_for_search(text).split()
    assert "㍿" not in "".join(tokens)
    assert "株式会社" in tokens[-1]


@pytest.mark.parametrize("prefix", ["", "設定 "])
def test_only_the_half_that_fails_twice_is_lowercased(monkeypatch, prefix):
    real = tokenizer_module._get_sudachi()

    class Picky:
        def tokenize(self, text):
            if "Broken_word" in text:
                raise RuntimeError("no")
            return real.tokenize(text)

    monkeypatch.setattr(tokenizer_module, "_get_sudachi", Picky)
    tokens = tokenize_for_search(prefix + "deploy_target and more words here Broken_word").split()
    assert tokens[-1] == "broken_word"
    assert "deploy" in tokens and "deploy_target" not in tokens


def test_a_tokenizer_failure_falls_back_to_lowercase(monkeypatch):
    def broken():
        raise RuntimeError("no dictionary")

    monkeypatch.setattr(tokenizer_module, "_get_sudachi", broken)
    assert tokenize_for_search("Deploy target") == "deploy target"
    assert tokenize_for_search("Deploy の設定") == "deploy の設定"
    assert tokenize_and_reading("Deploy の設定") == ("deploy の設定", "", None)
    assert text_to_reading("Deploy の設定") == ""


@pytest.mark.parametrize(
    ("query", "document"),
    [
        ("deploy_target", "本番の deploy_target を変更した"),
        ("bikes", "We sell bikes."),
        ("bikes.", "自転車 (bikes) の話"),
        ("café", "The café is open"),
        ("café", "駅前の café で会う"),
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


@pytest.mark.parametrize(
    ("query", "synonyms"),
    [
        ("Blu-ray", {"ブルーレイ"}),
        ("buy a blu-ray disc", {"ブルーレイ"}),
        ("€", {"ユーロ"}),
        ("COVID-19", {"新型コロナウイルス感染症"}),
        ("3rd", {"サード"}),
        ("the 3rd floor", {"サード"}),
        ("3rd の予選", {"サード"}),
        ("今日は3rdの試合", {"サード"}),
        # One token inside Japanese text, two in the term's own form.
        ("fade-in の設定", {"フェードイン"}),
    ],
)
def test_a_synonym_trigger_written_with_punctuation_fires(query, synonyms):
    assert synonyms <= set(build_fulltext_query(query).split())


def test_a_surface_trigger_expands_like_its_term():
    synonyms = get_synonym_dict()
    assert synonyms["blu-ray"] == synonyms["blu ray"]
    assert "blu ray" not in synonyms["blu-ray"]


def test_a_target_only_surface_is_no_trigger(tmp_path):
    path = tmp_path / "synonyms.txt"
    path.write_text(
        "000001,1,0,1,1,0,0,(),ディスク,,\n"
        "000001,1,1,1,1,0,0,(),Blu-ray,,\n"
        "000001,1,0,1,1,0,0,(),Sold-Out,,\n"
        "000001,1,0,1,1,0,0,(),On-line shop,,\n",
        encoding="utf-8",
    )
    loaded = _load_synonyms(path)
    assert "blu-ray" not in loaded
    assert loaded["sold-out"] == ["ディスク", "blu ray", "on line shop"]
    assert "on-line shop" not in loaded  # no query word is that


def test_synonym_terms_of_mixed_words():
    assert normalize_term("COVID-19") == "covid 19"
    assert normalize_term("k8s") == "k8s"
    assert normalize_term("C#") == "c#"


@pytest.mark.parametrize(
    "query",
    ["NACK5", "nack5 radio", "NACK5の番組", "nack5 を聴く", "\uff2e\uff21\uff23\uff2b\uff15"],
)
def test_a_mixed_word_triggers_its_synonyms_as_one_token(query):
    synonyms = get_synonym_dict()["nack5"]
    assert synonyms
    for synonym in synonyms:
        assert synonym in build_fulltext_query(query).split()


def test_a_synonym_term_keeps_its_accents():
    assert normalize_term("résumé") == "résumé"
    assert expand_synonyms("resume") == ["resume"]
    assert "résumé" in expand_synonyms("概要")


def test_escaped_characters_of_the_synonym_file_are_decoded():
    assert "b/s" in expand_synonyms("貸借対照表")
    assert not any("\\u00" in term for term in get_synonym_dict())


def test_marginal_pieces_of_a_multi_token_synonym_are_not_added(monkeypatch):
    """A single letter or a bare number is no evidence of the synonym."""
    import utils.synonyms as synonyms_module

    groups = {
        "鉄道": ["jr h"],
        "海運": ["mitsui o s k lines", "mitsui bussan"],
        "感染症": ["coronavirus 2", "19"],
        "略号": ["x 1"],
    }
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", lambda: groups)
    assert expand_query_tokens("鉄道") == "鉄道 jr"
    assert expand_query_tokens("海運") == "海運 mitsui lines bussan"
    # A one-token synonym is the synonym itself: it stays.
    assert expand_query_tokens("感染症") == "感染症 coronavirus 19"
    # Nothing would be left: the pieces joined.
    assert expand_query_tokens("略号") == "略号 x1"
    # The query's own tokens are never dropped.
    assert expand_query_tokens("k 8 s") == "k 8 s"


def test_function_words_of_a_multi_token_synonym_are_not_added(monkeypatch):
    """ "on" and "in" match English text that has nothing to do with the synonym."""
    import utils.synonyms as synonyms_module

    groups = {"通販": ["on line shop", "sold out"], "演出": ["fade in"], "外": ["out"]}
    monkeypatch.setattr(synonyms_module, "get_synonym_dict", lambda: groups)
    assert expand_query_tokens("通販") == "通販 line shop sold"
    assert expand_query_tokens("演出") == "演出 fade"
    assert expand_query_tokens("外") == "外 out"  # one token: the synonym itself


def test_a_long_run_of_digits_is_tokenized_quickly():
    import time

    from utils.tokenizer import build_fulltext_query

    started = time.perf_counter()
    build_fulltext_query("1" * 7999 + "a")
    assert time.perf_counter() - started < 0.3


@pytest.mark.parametrize(
    ("text", "tokens"),
    [
        ("\u2460Docker\u3092\u8d77\u52d5", "1 docker \u8d77\u52d5"),  # a circled list number
        ("step \u2460docker compose up", "step 1 docker compose up"),
        ("100\u338f", "100 kg"),  # one character for kg
        ("1000+ events", "1000 events"),
        ("10+\u4eba", "10 \u4eba"),
        ("x+=1", "x 1"),
    ],
)
def test_a_sign_next_to_a_word_does_not_hide_the_word(text: str, tokens: str) -> None:
    """Only ASCII and full-width letters and digits are joined; a number keeps no "+"."""
    from utils.tokenizer import tokenize_for_search

    assert tokenize_for_search(text) == tokens


class TestNormalizedText:
    """Summaries and queries are NFKC-normalized before they are split (#3307)."""

    @pytest.mark.parametrize(
        ("text", "tokens"),
        [
            ("\u2460Docker の設定", "1 docker 1docker 設定"),
            ("Docker\u00b2 の脚注", "docker 2 docker2 脚注"),
            ("100\u338f", "100 kg 100kg"),
            ("H\u2082O is water", "h2o is water"),
            # A known miss: with single letters in it, the run is one token,
            # so the list number hides the word behind it.
            ("\u2461k8s の設定", "2k8s 設定"),
        ],
    )
    def test_a_sign_that_became_a_digit_leaves_the_word(self, text: str, tokens: str) -> None:
        assert tokenize_for_search(normalize_for_search(text) or "") == tokens

    def test_a_memory_summary_keeps_the_word_next_to_a_list_number(self) -> None:
        memory = SimpleNamespace(
            summary="\u2460Docker の設定", context_summary="\u2461Redis の設定", content=""
        )
        tokens = memory_keyword_tokens(memory)  # type: ignore[arg-type]
        assert tokens.normalized_summary == "1Docker の設定"
        assert "docker" in tokens.summary_tokens.split()
        assert "redis" in tokens.context_summary_tokens.split()

    @pytest.mark.parametrize("document", ["H2O is water", "H\u2082O formula", "H\u2082O の式"])
    def test_a_query_with_a_subscript_finds_both_spellings(self, document: str) -> None:
        query = build_fulltext_query(normalize_for_search("H\u2082O") or "")
        assert "h2o" in query.split()
        assert "h2o" in tokenize_for_search(document).split()


class TestIssueNumbers:
    @pytest.mark.parametrize("text", ["#9", "#9 broke the build", "fix for #9 today", "see (#9)"])
    def test_a_number_after_a_hash_is_the_number_wherever_it_stands(self, text: str) -> None:
        from utils.tokenizer import tokenize_for_search

        assert "9" in tokenize_for_search(text).split()
        assert "#9" not in tokenize_for_search(text).split()


class TestSurfaceWordsOfAStoreThatCutsAtPunctuation:
    @pytest.mark.parametrize(
        "query", ["3.14 points", "USB-C cable", "t-shirt tie", "e-mail", "python3 on 100mb"]
    )
    def test_a_part_a_kept_token_already_gives_is_not_added(self, query: str) -> None:
        import re

        from utils.tokenizer import build_fulltext_query

        pattern = re.compile(r"[^\W_]+")
        # Without synonyms: an expansion may repeat a word on its own ("usb type-c").
        terms = build_fulltext_query(query, surface_word=pattern, expand=lambda t: t).split()
        units = [unit for term in terms for unit in pattern.findall(term)]
        for word in pattern.findall(query.lower()):
            assert units.count(word) == 1, (word, terms)


class TestNamesWithANumberAndALetter:
    """A run that holds a word of two or more letters keeps its parts (#3307)."""

    @pytest.mark.parametrize(
        ("text", "tokens"),
        [
            (
                "iPhone6s\u3092\u8cfc\u5165\u3057\u305f",
                "iphone 6 s iphone6s \u8cfc\u5165 \u70ba\u308b",
            ),
            ("log4j", "log 4 j log4j"),
            ("upgrade to gpt4o today", "upgrade to gpt 4 o gpt4o today"),
            ("k8s e2e s3 2k8s a1b2c3 3d", "k8s e2e s3 2k8s a1b2c3 3d"),
        ],
    )
    def test_document_tokens(self, text: str, tokens: str) -> None:
        from utils.tokenizer import tokenize_for_search

        assert tokenize_for_search(text) == tokens

    @pytest.mark.parametrize(
        ("query", "document"),
        [
            ("iPhone", "iPhone6s\u3092\u8cfc\u5165\u3057\u305f"),
            ("iPhone\u306e\u4fa1\u683c", "iPhone6s\u3092\u8cfc\u5165\u3057\u305f"),
            ("log", "the log4j upgrade"),
            ("log4j", "the log4j upgrade"),
            ("Windows", "Windows10S\u306b\u3059\u308b"),
        ],
    )
    def test_the_name_finds_the_word(self, query: str, document: str) -> None:
        from utils.tokenizer import build_fulltext_query, tokenize_for_search

        shared = set(build_fulltext_query(query).split()) & set(
            tokenize_for_search(document).split()
        )
        assert shared

    @pytest.mark.parametrize(
        ("query", "document"),
        [("iPhone6s", "has 6 items and s"), ("log4j", "top 4 j items"), ("gpt4o", "4 o clock")],
    )
    def test_a_query_leaves_out_numbers_and_single_letters(self, query: str, document: str) -> None:
        from utils.tokenizer import build_fulltext_query, tokenize_for_search

        assert not set(build_fulltext_query(query).split()) & set(
            tokenize_for_search(document).split()
        )


class TestReviewRoundEight:
    """Cases a review of #3307 named."""

    @pytest.mark.parametrize(
        ("text", "tokens"),
        [
            # A sign between a word and kana or kanji joins two words.
            ("Python+\u6a5f\u68b0\u5b66\u7fd2", "python \u6a5f\u68b0\u5b66\u7fd2"),
            ("AI\uff0b\u4eba\u9593", "ai \u4eba\u9593"),
            ("GitHub#\u8ab2\u984c", "github \u8ab2\u984c"),
            # A single letter keeps it there.
            ("C#\u306f\u826f\u3044", "c# \u826f\u3044"),
            ("C++\u306e\u672c", "c++ \u672c"),
            ("Disney+ notepad++ end", "disney notepad end"),
            # A hexadecimal id is one token; a short or two-part word is a name.
            ("f1a0bad3 5abc8f67 9f678a07a1", "f1a0bad3 5abc8f67 9f678a07a1"),
            ("Dec2025 FF14 250cc", "dec 2025 dec2025 ff 14 ff14 250 cc 250cc"),
            # A name with its number and more: the name and the number find it.
            ("iPhone15Pro", "iphone 15 pro iphone15pro"),
            ("GTX1080Ti", "gtx 1080 ti gtx1080ti"),
            # One "+" before kana or kanji joins two words; "#" and "++" stay.
            ("\u30d3\u30bf\u30df\u30f3C+\u9244", "\u30d3\u30bf\u30df\u30f3 c \u9244"),
            ("C#\uc744 \uc0ac\uc6a9", "c# \uc744 \uc0ac\uc6a9"),
            ("ec2 db2", "ec 2 ec2 db 2 db2"),
            # Words of signs only are no tokens, as inside Japanese text.
            ("great job \U0001f44d and => done", "great job and done"),
        ],
    )
    def test_document_tokens(self, text: str, tokens: str) -> None:
        from utils.tokenizer import tokenize_for_search

        assert tokenize_for_search(text) == tokens

    def test_a_japanese_query_keeps_the_number_of_a_name(self) -> None:
        from utils.tokenizer import build_fulltext_query, tokenize_for_search

        terms = build_fulltext_query("Windows11 \u306e\u8a2d\u5b9a").split()
        assert terms[:3] == ["windows", "11", "windows11"]
        this = set(tokenize_for_search("Windows 11 \u306e\u8a2d\u5b9a\u65b9\u6cd5").split())
        other = set(tokenize_for_search("Windows 10 \u306e\u8a2d\u5b9a\u65b9\u6cd5").split())
        assert len(set(terms) & this) > len(set(terms) & other)

    def test_a_query_without_kana_leaves_the_number_out(self) -> None:
        from utils.tokenizer import build_fulltext_query

        assert build_fulltext_query("oauth2").split()[:2] == ["oauth", "oauth2"]

    def test_a_query_for_a_hexadecimal_id_is_the_id(self) -> None:
        from utils.tokenizer import build_fulltext_query

        assert build_fulltext_query("5abc8f67") == "5abc8f67"
