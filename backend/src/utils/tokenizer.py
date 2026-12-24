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

#3307: text without kana or a CJK ideograph gets the tokens the same text has
inside Japanese text (``deploy_target`` -> ``deploy target``, ``bikes.`` ->
``bikes``), with two differences (``_non_cjk_words``). No word is dropped for
its part of speech: words of a script the dictionary does not know (Hangul,
Arabic, ...) and the ASCII words it takes for a particle or an emoticon ("Yo",
"ToT") are kept. And a word split into single letters or digits is indexed
whole as well, after its fragments (``k8s`` -> ``k 8 s k8s``, ``C#`` -> ``c
c#``); a query for it carries the whole word instead of those fragments
(``build_fulltext_query``). In either text a few words are segmented by their
neighbours ("Inc." alone -> ``inc``, "Acme Inc. filed" keeps ``inc.``);
``build_fulltext_query`` says how a query allows for them. Ordinals were such
words; their fragments are joined again (``_join_ordinals``), the one change to
the tokens of Japanese text under Sudachi's input limit (a longer one used to
be lowercased only).
"""

import re
import unicodedata
from collections.abc import Callable, Iterator
from dataclasses import dataclass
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


@dataclass(frozen=True)
class _Ordinal:
    """The fragments of one ordinal as a single morpheme (the methods used here).

    Its reading is the ordinal itself, as for any word the dictionary has no
    reading for: those of the fragments (ニ + ファースト) are not its reading.
    """

    text: str
    word: str
    start: int

    def begin(self) -> int:
        return self.start

    def surface(self) -> str:
        return self.text

    def dictionary_form(self) -> str:
        return self.word

    def normalized_form(self) -> str:
        return self.word

    def reading_form(self) -> str:
        return self.word

    def part_of_speech(self) -> tuple[str, ...]:
        return ("名詞", "普通名詞", "一般", "*", "*", "*")


_ORDINAL = re.compile(r"[0-9]+(?:st|nd|rd|th)", re.ASCII | re.IGNORECASE)

#: Without it no ordinal is in the text, in either width.
_ORDINAL_HINT = re.compile(r"\d[snrtｓｎｒｔ]", re.IGNORECASE)


def _join_ordinals(morphemes: list[Any]) -> list[Any]:
    """``morphemes`` with the fragments of each ordinal joined into one (#3307).

    The dictionary holds some ordinals only and cuts the others by what stands
    next to them: "3rd" alone is 3 + rd, "the 21st century" has 2 + 1st. An
    ordinal is a whole run of adjacent letter-and-digit morphemes, so nothing
    is joined across a space and "21sts" or "v21st" is none. (A "#" the
    dictionary took together with a digit, #9 + 1st, stands before the run.)
    """
    result: list[Any] = []
    run: list[Any] = []
    word = ""
    end = -1

    def close() -> None:
        if len(run) > 1 and _ORDINAL.fullmatch(word):
            text = "".join(morpheme.surface() for morpheme in run)
            result.append(_Ordinal(text, word.lower(), run[0].begin()))
        else:
            result.extend(run)

    for morpheme in morphemes:
        form = unicodedata.normalize("NFKC", morpheme.surface())
        starts = form.startswith("#")
        form = form.removeprefix("#")
        joins = form.isascii() and form.isalnum()
        if starts or not joins or morpheme.begin() != end:
            close()
            run, word = [], ""
        end = morpheme.end()
        if joins:
            run.append(morpheme)
            word += form
        else:
            result.append(morpheme)
    close()
    return result


def _morphemes(text: str) -> list[Any]:
    """The Sudachi morphemes of ``text``, ordinals whole; raises where Sudachi does."""
    morphemes = list(_get_sudachi().tokenize(text))
    return _join_ordinals(morphemes) if _ORDINAL_HINT.search(text) else morphemes


#: Sudachi refuses an input over 49,149 UTF-8 bytes, and one over 65,535 bytes
#: after its own normalization (which can lengthen a text: ㌔ -> キロ).
_MAX_SUDACHI_BYTES = 49_149

#: Characters per piece of a longer text; a character has at most 4 bytes.
_MAX_PIECE_CHARS = 12_000


def _cut_point(text: str, start: int, end: int) -> int:
    """The last place after ``start`` and up to ``end`` where a cut splits no word.

    Before whitespace (a line break included) or after 。 or 、. Without one,
    after any other character that is no letter or digit (！, ", a comma: text
    such as minified JSON). Without that either, ``end`` itself.
    """
    for cut in range(end, start, -1):
        if text[cut].isspace() or text[cut - 1] in "。、":
            return cut
    for cut in range(end, start, -1):
        if not text[cut - 1].isalnum():
            return cut
    return end


def _sudachi_pieces(text: str) -> Iterator[str]:
    """``text`` whole when Sudachi accepts its length, else in pieces it accepts."""
    if len(text.encode("utf-8", "surrogatepass")) <= _MAX_SUDACHI_BYTES:
        yield text
        return
    start = 0
    while len(text) - start > _MAX_PIECE_CHARS:
        cut = _cut_point(text, start, start + _MAX_PIECE_CHARS)
        yield text[start:cut]
        start = cut
    yield text[start:]


def _analyze(
    text: str, error_label: str = "tokenization"
) -> Iterator[tuple[str, list[Any] | None]]:
    """Each piece of ``text`` with its Sudachi morphemes, ``None`` where Sudachi failed.

    A piece it fails on is retried once in halves, so one bad passage (or a
    piece that normalization makes too long) does not cost the whole piece its
    tokens. When both halves fail as well, the piece comes back undivided.
    """
    for piece in _sudachi_pieces(text):
        try:
            yield piece, _morphemes(piece)
            continue
        except Exception as e:
            error = e
        halves: list[tuple[str, list[Any] | None]] = []
        if len(piece) > 1:
            # In the middle third: a cut near an end leaves the other part too long.
            middle = _cut_point(piece, len(piece) // 3, len(piece) // 2)
            for half in (piece[:middle], piece[middle:]):
                try:
                    halves.append((half, _morphemes(half)))
                except Exception as e:
                    error = e
                    halves.append((half, None))
        failed = [half for half, morphemes in halves if morphemes is None]
        if halves and not failed:
            yield from halves
            continue
        logger.warning(
            f"sudachi_{error_label}_failed",
            text_length=len(failed[0]) if len(failed) == 1 else len(piece),
            error=str(error),
            exc_info=error,
        )
        if len(failed) == 1:
            yield from halves
        else:
            yield piece, None


def _sudachi_extract(
    text: str,
    extractor: Callable[[Any], str],
    error_label: str = "tokenization",
    fallback: str | None = None,
) -> str:
    """Shared Sudachi extraction: tokenize, filter stop words, extract attribute.

    Args:
        text: Input CJK text
        extractor: Function to call on each token (e.g., lambda t: t.dictionary_form())
        error_label: Label for error logging
        fallback: What a piece Sudachi fails on contributes (default: the
            lowercased piece for search, "" for reading)

    Returns:
        Space-separated extracted tokens
    """
    result: list[str] = []
    for piece, morphemes in _analyze(text, error_label):
        if morphemes is None:
            failed = piece.lower() if fallback is None else fallback
            if failed:
                result.append(failed)
            continue
        result += [extractor(m) for m in morphemes if m.part_of_speech()[0] not in _STOP_POS]
    return " ".join(result)


def _is_tiny(token: str) -> bool:
    """A single ASCII letter or digit, or digits only: no evidence of the word it is from."""
    return (len(token) == 1 and token.isascii() and token.isalnum()) or token.isdecimal()


def is_noise_fragment(token: str) -> bool:
    """Whether a query leaves ``token`` out when it is a fragment of a longer word.

    The tiny ones but for numbers of three or more digits: the 210 of
    ``v0.210.0`` tells something, its zeros match any text with a 0 (#3307).
    """
    return _is_tiny(token) and len(token) < 3


def _is_word_char(char: str) -> bool:
    """A letter, a digit or other number, or a mark (the vowel signs of some scripts)."""
    return unicodedata.category(char)[0] in "LNM"


def whole_word(word: str) -> str:
    """The form in which a split word is indexed whole (#3307).

    Lowercased and in the width of its fragments (NFKC), without the
    punctuation around it, except that a run of + or # right after it stays:
    ``(v0.210.0)`` -> ``v0.210.0``, ``C++,`` -> ``c++``.
    """
    form = "".join(unicodedata.normalize("NFKC", word).lower().split())
    held = [index for index, char in enumerate(form) if _is_word_char(char)]
    if not held:
        return ""
    end = held[-1] + 1
    while end < len(form) and form[end] in "+#":
        end += 1
    return form[held[0] : end]


#: Everything between two spaces: the words of a text before #3307.
_SPACED_WORD = re.compile(r"\S+")

#: A run of printable ASCII: where a query with kana or kanji can hold a word
#: that text without them indexes whole (``k8s`` in "k8s の設定").
_ASCII_RUN = re.compile(r"[!-~]+")

#: The longest word indexed whole next to its fragments. A longer one is an
#: encoded blob or a hash, which nobody types as a query word.
_WHOLE_WORD_MAX_CHARS = 64


def _is_kept(morpheme: Any) -> bool:
    """Whether a morpheme of text without kana or a CJK ideograph is a token.

    The parts of speech dropped from Japanese text are its functional words and
    symbols. Here a word can be filed under them too: "Yo" and "ToT" (a
    particle, an emoticon), and any word of a script the dictionary does not
    know. Only what holds no letter or digit is dropped.
    """
    return morpheme.part_of_speech()[0] not in _STOP_POS or any(
        map(str.isalnum, morpheme.surface())
    )


def _located_tokens(morphemes: list[Any]) -> Iterator[tuple[int, str]]:
    """Each keyword token with the place in the text of a character of its word."""
    for morpheme in morphemes:
        if not _is_kept(morpheme):
            continue
        begin, tokens = morpheme.begin(), _lemma(morpheme).split()
        if len(tokens) == 1:
            yield begin, tokens[0]
            continue
        # A name the dictionary holds with its space ("New York").
        places = [begin + match.start() for match in _SPACED_WORD.finditer(morpheme.surface())]
        for index, token in enumerate(tokens):
            yield places[min(index, len(places) - 1)], token


def _non_cjk_words(text: str) -> Iterator[tuple[list[str], str]]:
    """The tokens of text without kana or a CJK ideograph, with whole split words (#3307).

    Yields ``(tokens, whole)``. ``tokens`` are those the same text has inside
    Japanese text (and the words ``_is_kept`` adds). Where they are the
    fragments of one space-separated word and one of them is tiny, ``whole`` is
    that word (``whole_word``); else it is empty: for a word that is not
    split, or only into real words (``deploy_target``), and for one that the
    input limit cut in two (only text without spaces is).
    """
    position = 0
    for piece, morphemes in _analyze(text):
        start, position = position, position + len(piece)
        if morphemes is None:
            yield piece.lower().split(), ""
            continue
        located = list(_located_tokens(morphemes))
        if not any(_is_tiny(token) for _, token in located):
            yield [token for _, token in located], ""
            continue
        index = 0
        for match in _SPACED_WORD.finditer(piece):
            first = index
            while index < len(located) and located[index][0] < match.end():
                index += 1
            tokens = [token for _, token in located[first:index]]
            if not tokens:
                continue
            whole = ""
            if any(map(_is_tiny, tokens)):
                before, after = start + match.start() - 1, start + match.end()
                cut = (before >= 0 and not text[before].isspace()) or (
                    after < len(text) and not text[after].isspace()
                )
                if not cut and len(match.group()) <= _WHOLE_WORD_MAX_CHARS:
                    whole = whole_word(match.group())
            yield tokens, "" if whole in tokens else whole


def _tokenize_non_cjk(text: str) -> str:
    """The keyword tokens of a document without kana or a CJK ideograph (#3307)."""
    result: list[str] = []
    for tokens, whole in _non_cjk_words(text):
        result += tokens
        if whole:
            result.append(whole)
    return " ".join(result)


def tokenize_and_reading(text: str) -> tuple[str, str, Any | None]:
    """Tokenize text and extract readings in a single Sudachi pass.

    Issue #73: Avoids double tokenization when both lemmas and readings
    are needed (e.g., in BM25 search query building).

    Args:
        text: Input text

    Returns:
        (lemma_tokens, reading_tokens, raw_sudachi_tokens) tuple.
        Lemmas/readings are space-separated. raw_sudachi_tokens is the
        morpheme list (ordinals joined) for reuse by augment_reading_tokens.
        For non-CJK text: (``tokenize_for_search(text)``, "", None)
    """
    if not text:
        return "", "", None

    if not _CJK_PATTERN.search(text):
        return _tokenize_non_cjk(text), "", None

    lemmas: list[str] = []
    readings: list[str] = []
    tokens: list[Any] = []
    analyzed = False
    for piece, morphemes in _analyze(text):
        if morphemes is None:
            lemmas.append(piece.lower())
            continue
        analyzed = True
        tokens += morphemes
        for token in morphemes:
            if token.part_of_speech()[0] in _STOP_POS:
                continue
            lemmas.append(_lemma(token))
            readings.append(token.reading_form())
    return " ".join(lemmas), " ".join(readings), tokens if analyzed else None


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
        tokens = (
            sudachi_tokens
            if sudachi_tokens is not None
            else [m for _, morphemes in _analyze(text) for m in morphemes or ()]
        )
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

    For any other text: the tokens the same text has inside Japanese text,
    lowercased ("Set deploy_target." → "set deploy target", #3307), and each
    word that was split into single letters or digits once more as a whole
    ("Use k8s." → "use k 8 s k8s"). Nothing splits the result further than at
    its spaces.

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
    gives its keyword tokens, space-separated ("Blu-ray" -> "blu ray", #3307),
    without the whole form of a split word ("COVID-19" -> "covid 19"): an
    expansion to it adds them to the query (``synonyms.expand_query_tokens``).
    On a Sudachi failure the lowercased text.
    """
    if not text:
        return ""
    if not _CJK_PATTERN.search(text):
        return " ".join(token for tokens, _ in _non_cjk_words(text) for token in tokens)
    try:
        return "".join(_lemma(token) for token in _morphemes(text))
    except Exception as e:
        logger.warning("sudachi_normalize_failed", text_length=len(text), error=str(e))
        return text.lower()


def _surface_words(query: str, tokens: str, pattern: re.Pattern[str]) -> list[str]:
    """The lowercased words of ``query`` that are not among ``tokens``, each once."""
    held = set(tokens.split())
    words = dict.fromkeys(pattern.findall(query.lower()))
    return [word for word in words if word not in held]


def _fragments_left_out(query: str) -> set[str]:
    """The tokens of a query without kana or kanji that only fragments of split words are.

    Their whole word stands for them. "c" and "2" stay when the query also has
    them as words of their own ("C C#").
    """
    dropped: set[str] = set()
    held: set[str] = set()
    for tokens, whole in _non_cjk_words(query):
        for token in tokens:
            (dropped if whole and is_noise_fragment(token) else held).add(token)
    return dropped - held


def build_fulltext_query(
    query: str,
    *,
    surface_word: re.Pattern[str] = _SPACED_WORD,
    tokenize: Callable[[str], tuple[str, str, Any | None]] = tokenize_and_reading,
    augment: Callable[..., str] = augment_reading_tokens,
    expand: Callable[[str], str] | None = None,
) -> str:
    """Build the expanded BM25 query string from raw user text.

    Single Sudachi pass producing lemmas + readings, plus hiragana-run
    augmentation (Issue #75) and synonym expansion (Issue #69). Shared by the
    Qdrant sparse-vector path (``db.qdrant.search_memories_fulltext``) and the
    LanceDB FTS path (``db.lance_store``) so both backends tokenize queries
    identically — extracted to keep the two in lockstep.

    #3307: of a word that is split into single letters or digits, a query
    without kana or kanji carries the whole word and the fragments that tell
    something (``oauth2`` -> ``oauth oauth2``, ``v0.210.0`` -> ``210 v0.210.0``,
    ``C#`` -> ``c#``), not the others: each term matches on its own, and a "2"
    or a "c" matches text that has nothing to do with the word. A query with
    kana or kanji keeps all fragments, the only form Japanese documents hold,
    and adds the whole word, the form that text without kana or kanji holds
    ("k8s の設定" -> ``k 8 s ... k8s``).

    A query without kana or kanji also carries the previous form of its words,
    the lowercased text split at spaces, where the new tokens lack it. Only the
    query does, never a document:

    - documents indexed before the keyword rebuild, and those of feed-managed
      contexts the rebuild leaves alone, hold ``deploy_target`` as one token,
      and still have to match a query for it;
    - the dictionary segments some words by their neighbours: "Inc." alone is
      ``inc`` but "Acme Inc. filed" keeps ``inc.``. The surface form covers
      those.

    They are added after the synonyms, which are those of all tokens, the
    fragments left out included. A word the synonym dictionary holds as
    written ("blu-ray", whose tokens ``blu ray`` are two) is expanded too.

    Args:
        query: Raw natural-language query.
        surface_word: What one word of the previous form is. A store whose
            index splits its text further passes its own pattern.
        tokenize: ``tokenize_and_reading``; this and the next two are
            parameters so that a caller can pass its own module's names.
        augment: ``augment_reading_tokens``.
        expand: ``utils.synonyms.expand_query_tokens`` (the default).

    Returns:
        Space-separated expanded token string (may be empty).
    """
    if expand is None:
        from utils.synonyms import expand_query_tokens as expand

    tokenized_query, query_reading, sudachi_tokens = tokenize(query)
    combined = f"{tokenized_query} {query_reading}" if query_reading else tokenized_query
    augmented = augment(query, sudachi_tokens=sudachi_tokens)
    if augmented:
        combined = f"{combined} {augmented}"
    if contains_cjk(query):
        expanded = expand(combined)
        held = set(expanded.split())
        wholes = dict.fromkeys(
            whole
            for run in _ASCII_RUN.findall(query)
            for _, whole in _non_cjk_words(run)
            if whole and whole not in held
        )
        return " ".join([expanded, *wholes]) if wholes else expanded
    left_out: set[str] = set()
    if any(map(is_noise_fragment, combined.split())):
        left_out = _fragments_left_out(query)
    from utils.synonyms import get_synonym_dict

    synonyms = get_synonym_dict()
    triggers = [w for w in _surface_words(query, combined, _SPACED_WORD) if w in synonyms]
    left_out.update(triggers)
    expanded = " ".join(
        token for token in expand(" ".join([combined, *triggers])).split() if token not in left_out
    )
    return " ".join([*expanded.split(), *_surface_words(query, expanded, surface_word)])
