"""Japanese-aware tokenizer for BM25 search.

Uses Sudachi for morphological analysis with lemmatization, for every
language: the sparse vector builder splits the tokens at whitespace only, so
punctuation and identifiers have to be taken apart here (#3307).

#2986: a Japanese morpheme's lemma is Sudachi's normalized form, which maps
spelling variants of one word to one spelling (引越し / 引っ越し -> 引っ越し,
サーバ / サーバー -> サーバー) and inflections to the dictionary form. Documents
and queries share ``_lemma``, so they always agree. A morpheme without a CJK
character (a Latin word) keeps its dictionary form, lowercased; readings are
unchanged.

#3307: text without kana or a CJK ideograph gets the tokens the same words have
inside Japanese text (``deploy_target`` -> ``deploy target``, ``bikes.`` ->
``bikes``), with two differences (``_tokenize_non_cjk``): accents are folded, and
words of a script the dictionary does not know (Hangul, Arabic, ...) are kept.
"""

import re
import unicodedata
from collections.abc import Iterator
from typing import Any

from utils.logger import get_logger

logger = get_logger(__name__)

# CJK Unicode ranges: Hiragana, Katakana, CJK Unified Ideographs
_CJK_PATTERN = re.compile(r"[\u3040-\u309f\u30a0-\u30ff\u4e00-\u9fff]")


def contains_cjk(text: str) -> bool:
    """Whether ``text`` has kana or a CJK ideograph (it then gets readings as well)."""
    return bool(_CJK_PATTERN.search(text))


def cjk_char_count(text: str) -> int:
    """How many kana and CJK ideographs ``text`` holds (full-width forms are not counted)."""
    return len(_CJK_PATTERN.findall(text))


# Parts of speech to exclude (functional words with low search value)
_STOP_POS = frozenset({"助詞", "助動詞", "補助記号", "空白"})

# Lazy-loaded Sudachi tokenizer
_sudachi_tokenizer = None


def _lemma(token: Any) -> str:
    """The keyword token of one Sudachi morpheme (#2986)."""
    if _CJK_PATTERN.search(token.surface()):
        return token.normalized_form().lower()
    return token.dictionary_form().lower()


def _get_sudachi():
    global _sudachi_tokenizer
    if _sudachi_tokenizer is None:
        from sudachipy import Dictionary

        _sudachi_tokenizer = Dictionary().create()
    return _sudachi_tokenizer


def _sudachi_extract(
    text: str, extractor, error_label: str = "tokenization", fallback: str | None = None
) -> str:
    """Shared Sudachi extraction: tokenize, filter stop words, extract attribute.

    Args:
        text: Input CJK text
        extractor: Function to call on each token (e.g., lambda t: t.dictionary_form())
        error_label: Label for error logging
        fallback: Value to return on error (default: text.lower() for search, "" for reading)

    Returns:
        Space-separated extracted tokens
    """
    try:
        tokenizer = _get_sudachi()
        tokens = tokenizer.tokenize(text)
        result = []
        for token in tokens:
            if token.part_of_speech()[0] in _STOP_POS:
                continue
            result.append(extractor(token))
        return " ".join(result)
    except Exception as e:
        logger.warning(
            f"sudachi_{error_label}_failed", text_length=len(text), error=str(e), exc_info=True
        )
        return fallback if fallback is not None else text.lower()


#: Sudachi refuses an input over 49,149 UTF-8 bytes; a character has at most 4.
_MAX_SUDACHI_CHARS = 12_000

#: An ASCII letter with its combining marks, in decomposed (NFD) text.
_ACCENTED_LATIN = re.compile(r"([A-Za-z])[\u0300-\u036f]+")


def _fold_accents(text: str) -> str:
    """``text`` without the accents of its Latin letters (café -> cafe)."""
    if text.isascii():
        return text
    folded = _ACCENTED_LATIN.sub(r"\1", unicodedata.normalize("NFD", text))
    return unicodedata.normalize("NFC", folded)


def _sudachi_pieces(text: str) -> Iterator[str]:
    """``text`` in pieces Sudachi accepts, cut at whitespace where there is any."""
    start = 0
    while len(text) - start > _MAX_SUDACHI_CHARS:
        end = start + _MAX_SUDACHI_CHARS
        cut = end
        while cut > start and not text[cut].isspace():
            cut -= 1
        if cut == start:
            cut = end
        yield text[start:cut]
        start = cut
    yield text[start:]


def _is_unknown_script_word(token: Any) -> bool:
    """Whether Sudachi filed a word of a script it does not know under symbols."""
    return token.part_of_speech()[:2] == ("補助記号", "一般") and any(
        not char.isascii() and (char.isalpha() or char.isdecimal()) for char in token.surface()
    )


def _tokenize_non_cjk(text: str, *, fold_accents: bool = True) -> str:
    """The keyword tokens of text without kana or a CJK ideograph (#3307).

    The tokens the same words get inside Japanese text, except that:

    - accents are folded first, so "cafe" finds "café". Japanese text keeps
      them: its stored tokens predate the folding;
    - words of a script the dictionary does not know (Hangul, Arabic, Thai,
      ...) are kept. Japanese text drops them as symbols; here they can be all
      the text has.

    A piece Sudachi fails on is lowercased, as Japanese text is.
    """
    tokens: list[str] = []
    for piece in _sudachi_pieces(_fold_accents(text) if fold_accents else text):
        try:
            tokens += [
                _lemma(token)
                for token in _get_sudachi().tokenize(piece)
                if token.part_of_speech()[0] not in _STOP_POS or _is_unknown_script_word(token)
            ]
        except Exception as e:
            logger.warning(
                "sudachi_tokenization_failed",
                text_length=len(piece),
                error=str(e),
                exc_info=True,
            )
            tokens.append(piece.lower())
    return " ".join(tokens)


def tokenize_and_reading(text: str) -> tuple[str, str, Any | None]:
    """Tokenize text and extract readings in a single Sudachi pass.

    Issue #73: Avoids double tokenization when both lemmas and readings
    are needed (e.g., in BM25 search query building).

    Args:
        text: Input text

    Returns:
        (lemma_tokens, reading_tokens, raw_sudachi_tokens) tuple.
        Lemmas/readings are space-separated. raw_sudachi_tokens is the
        Sudachi morpheme list for reuse by augment_reading_tokens.
        For non-CJK text: (``tokenize_for_search(text)``, "", None)
    """
    if not text:
        return "", "", None

    if not _CJK_PATTERN.search(text):
        return _tokenize_non_cjk(text), "", None

    try:
        tokenizer = _get_sudachi()
        tokens = tokenizer.tokenize(text)
        lemmas = []
        readings = []
        for token in tokens:
            if token.part_of_speech()[0] in _STOP_POS:
                continue
            lemmas.append(_lemma(token))
            readings.append(token.reading_form())
        return " ".join(lemmas), " ".join(readings), tokens
    except Exception as e:
        logger.warning(
            "sudachi_tokenization_failed",
            text_length=len(text),
            error=str(e),
            exc_info=True,
        )
        return text.lower(), "", None


def text_to_reading(text: str) -> str:
    """Convert text to space-separated katakana readings using Sudachi.

    Issue #73: For BM25 matching of full-hiragana queries (voice input, IME).

    Args:
        text: Input text (any script)

    Returns:
        Space-separated katakana reading tokens. Empty for non-CJK text.
    """
    if not text or not _CJK_PATTERN.search(text):
        return ""

    return _sudachi_extract(text, lambda t: t.reading_form(), "reading", fallback="")


_HIRAGANA_PATTERN = re.compile(r"[\u3041-\u3096]+")
_HIRA_TO_KATA = str.maketrans({chr(c): chr(c + 0x60) for c in range(0x3041, 0x3097)})
_MIN_HIRAGANA_RUN = 4


def augment_reading_tokens(text: str, sudachi_tokens: Any | None = None) -> str:
    """Generate additional reading tokens for hiragana query matching.

    Issue #75: Sudachi mis-segments continuous hiragana, producing different
    morpheme boundaries than the corresponding kanji text. Two strategies:

    1. Adjacent reading concatenation: group content tokens between stop-word
       boundaries and concatenate their readings. Fixes cases like
       ひよう → ヒ+ヨウ → ヒヨウ (matches doc's 費用 reading).

    2. Full hiragana→katakana conversion: convert contiguous hiragana runs
       directly to katakana without Sudachi. Fixes compound-word cases like
       はたらきかたかいかく → ハタラキカタカイカク (matches doc's 働き方改革).

    Args:
        text: Input query text
        sudachi_tokens: Pre-tokenized Sudachi morpheme list (avoids double tokenization)

    Returns:
        Space-separated additional tokens (may be empty)
    """
    if not text or not _HIRAGANA_PATTERN.search(text):
        return ""

    extra: list[str] = []

    try:
        tokens = sudachi_tokens if sudachi_tokens is not None else _get_sudachi().tokenize(text)
        group: list[str] = []
        for token in tokens:
            if token.part_of_speech()[0] in _STOP_POS:
                if len(group) >= 2:
                    extra.append("".join(group))
                group = []
            else:
                group.append(token.reading_form())
        if len(group) >= 2:
            extra.append("".join(group))
    except Exception as e:
        logger.warning("augment_reading_concat_failed", error=str(e), exc_info=True)

    for match in _HIRAGANA_PATTERN.finditer(text):
        hira_run = match.group()
        if len(hira_run) >= _MIN_HIRAGANA_RUN:
            extra.append(hira_run.translate(_HIRA_TO_KATA))

    return " ".join(extra)


def tokenize_for_search(text: str) -> str:
    """Tokenize text for BM25 search. Returns space-separated lemmas.

    For Japanese text: uses Sudachi morphological analysis to produce
    normalized dictionary-form tokens (e.g., "走った" → "走る", "引越し" →
    "引っ越し", #2986).

    For any other text: the tokens the same words have inside Japanese text,
    lowercased, with accents folded ("Set deploy_target." → "set deploy
    target", #3307). Nothing splits the result further than at its spaces.

    Args:
        text: Input text to tokenize

    Returns:
        Space-separated lemmatized tokens
    """
    if not text:
        return ""

    if not _CJK_PATTERN.search(text):
        return _tokenize_non_cjk(text)

    return _sudachi_extract(text, _lemma, "tokenization")


def normalize_term(text: str) -> str:
    """One term (a synonym dictionary entry) in the form the keyword tokens use (#2986).

    The lemmas of all of its morphemes, joined without a space: a one-morpheme
    term becomes the token documents and queries carry for it. Non-CJK text
    gives its keyword tokens, space-separated ("Blu-ray" -> "blu ray", #3307):
    an expansion to it adds each of them to the query. Its accents are kept, as
    in Japanese text: folded, a term is often another word (résumé / resume),
    whose queries it would expand. On a Sudachi failure the lowercased text.
    """
    if not text:
        return ""
    if not _CJK_PATTERN.search(text):
        return _tokenize_non_cjk(text, fold_accents=False)
    try:
        return "".join(_lemma(token) for token in _get_sudachi().tokenize(text))
    except Exception as e:
        logger.warning("sudachi_normalize_failed", text_length=len(text), error=str(e))
        return text.lower()


def build_fulltext_query(query: str) -> str:
    """Build the expanded BM25 query string from raw user text.

    Single Sudachi pass producing lemmas + readings, plus hiragana-run
    augmentation (Issue #75) and synonym expansion (Issue #69). Shared by the
    Qdrant sparse-vector path (``db.qdrant.search_memories_fulltext``) and the
    LanceDB FTS path (``db.lance_store``) so both backends tokenize queries
    identically — extracted to keep the two in lockstep.

    Args:
        query: Raw natural-language query.

    Returns:
        Space-separated expanded token string (may be empty).
    """
    from utils.synonyms import expand_query_tokens

    tokenized_query, query_reading, sudachi_tokens = tokenize_and_reading(query)
    combined = f"{tokenized_query} {query_reading}" if query_reading else tokenized_query
    augmented = augment_reading_tokens(query, sudachi_tokens=sudachi_tokens)
    if augmented:
        combined = f"{combined} {augmented}"
    return expand_query_tokens(combined)
