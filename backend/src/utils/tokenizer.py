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
``bikes``), except that no word is dropped for its part of speech: words of a
script the dictionary does not know (Hangul, Arabic, ...) and the ASCII words it
takes for a particle or an emoticon ("Yo", "ToT") are kept (``_is_kept``).

The dictionary cuts at every border of a letter and a digit (``k8s`` -> k + 8 +
s) and before a symbol (``C#`` -> C + #). In either text those are joined again
(``_join_runs``): a run of ASCII letters and digits is one token, with the + or
# right after it. Such words and texts over the analyzer's input limit (they
used to be lowercased only) are the changes to the tokens of Japanese text.

In either text a few words are segmented by their neighbours ("Inc." alone ->
``inc``, "Acme Inc. filed" keeps ``inc.``); ``build_fulltext_query`` says how a
query allows for them.
"""

import re
import threading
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

# Lazy-loaded Sudachi dictionary, and one tokenizer per thread: a tokenizer
# raises when two threads use it at the same time (long texts are tokenized in
# worker threads, #3307), the dictionary can be shared.
_sudachi_dictionary: Any = None
_dictionary_lock = threading.Lock()
_thread = threading.local()


def _lemma(token: Any) -> str:
    """The keyword token of one Sudachi morpheme (#2986)."""
    if _CJK_PATTERN.search(token.surface()):
        return token.normalized_form().lower()
    return token.dictionary_form().lower()


def _get_sudachi() -> Any:
    """This thread's Sudachi tokenizer."""
    global _sudachi_dictionary
    tokenizer = getattr(_thread, "tokenizer", None)
    if tokenizer is None:
        with _dictionary_lock:
            if _sudachi_dictionary is None:
                from sudachipy import Dictionary

                _sudachi_dictionary = Dictionary()
            tokenizer = _thread.tokenizer = _sudachi_dictionary.create()
    return tokenizer


@dataclass(frozen=True)
class _Joined:
    """Adjacent morphemes as a single one (the methods used here).

    Its reading is the word itself, as for any word the dictionary has no
    reading for: those of the pieces (キロ + ハチ + s) are not its reading.
    """

    text: str
    word: str
    pieces: tuple[Any, ...]

    def begin(self) -> int:
        return self.pieces[0].begin()

    def end(self) -> int:
        return self.begin() + len(self.text)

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


#: A run of + or # (in either width), which belongs to the word right before it.
_MARKS = re.compile("[+#\uff0b\uff03]+")


def _ascii_form(surface: str) -> str:
    """``surface`` in ASCII when it is ASCII or its full-width form, else "".

    Only those are parts of a mixed word. A circled list number, a superscript
    footnote mark or a unit sign next to a word is a token of its own, so that
    the word is still found ("①Docker" holds ``docker``).
    """
    if surface.isascii():
        return surface
    if all(c.isascii() or unicodedata.decomposition(c).startswith("<wide>") for c in surface):
        return unicodedata.normalize("NFKC", surface)
    return ""


def _marks_after(text: str, end: int) -> str:
    """The run of + or # at ``end`` when it belongs to the word before it (``C++``, ``C#``).

    It does not where a letter or digit follows (``a+b``, ``repo#12``) nor
    before "=" (``x+=1``). Kana and kanji do not count as such: ``C#`` stands
    next to them without a space.
    """
    match = _MARKS.match(text, end)
    if match is None or text[match.end() : match.end() + 1] in ("=", "\uff1d"):
        return ""
    after = unicodedata.normalize("NFKC", text[match.end() : match.end() + 1])
    return "" if after[:1].isalnum() and not contains_cjk(after) else match.group()


def _join_runs(text: str, morphemes: list[Any]) -> list[Any]:
    """``morphemes`` of ``text`` with the pieces of mixed words joined (#3307).

    Adjacent morphemes of ASCII letters and digits only become one (``k8s``,
    ``oauth2``, ``21st``), with a run of + or # after them (``_marks_after``).
    Nothing is joined across a space or punctuation, and what the dictionary
    keeps whole (``USB-C``, ``3.14``) stays as it is. Without this the pieces
    say little, and an ordinal is cut by what stands next to it: "3rd" alone is
    3 + rd, "the 21st century" has 2 + 1st. (A "#" the dictionary took together
    with a digit, #9 + 1st, stands before the run; the "+" it took together with
    a letter in 「g++」, G+ + +, is one of the marks after it.)
    """
    result: list[Any] = []
    run: list[Any] = []
    word = ""
    end = -1  # of the last morpheme
    stop = -1  # of the run, without the marks its last morpheme holds
    marked = -1  # of the last run with its marks

    def close() -> None:
        nonlocal marked
        if not run:
            return
        begin, held = run[0].begin(), run[-1].end() - stop
        # A number keeps none: "1000+" and "10+人" are found by their number.
        marks = _marks_after(text, stop) if any(map(str.isalpha, word)) else ""
        if marks:
            marked = stop + len(marks)
        # "#9" is one morpheme at the start of a text and two after a space.
        hashed = _ascii_form(run[0].surface()).startswith("#")
        if len(run) > 1 or len(marks) != held or hashed:
            form = (word + unicodedata.normalize("NFKC", marks)).lower()
            result.append(_Joined(text[begin : stop + len(marks)], form, tuple(run)))
        else:
            result.extend(run)

    for morpheme in morphemes:
        form = _ascii_form(morpheme.surface())
        starts = form.startswith("#")
        form = form.removeprefix("#")
        name = form.rstrip("+#")
        joins = name.isascii() and name.isalnum()
        if starts or not joins or morpheme.begin() != end:
            close()
            run, word = [], ""
        end = morpheme.end()
        if joins:
            run.append(morpheme)
            word += name
            stop = end - (len(form) - len(name))
            if stop != end:
                close()
                run, word = [], ""
        elif end > marked:
            result.append(morpheme)
    close()
    return result


def _morphemes(text: str) -> list[Any]:
    """The Sudachi morphemes of ``text``, mixed words whole; raises where Sudachi does."""
    return _join_runs(text, list(_get_sudachi().tokenize(text)))


#: Characters per tokenizer call. Sudachi refuses an input over 49,149 UTF-8
#: bytes (a character has at most 4), and its time grows faster than the text
#: where that is mostly numbers (49,000 characters of CSV take five times as
#: long in one call as in pieces of this size).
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
    """``text`` in pieces of at most ``_MAX_PIECE_CHARS`` characters."""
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
    tokens. (Sudachi also refuses more than 65,535 bytes after its own
    normalization, which can lengthen a text: ㍿ -> 株式会社.) When both halves
    fail as well, the piece comes back undivided.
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


def _tokenize_non_cjk(text: str) -> str:
    """The keyword tokens of text without kana or a CJK ideograph (#3307)."""
    tokens: list[str] = []
    for piece, morphemes in _analyze(text):
        if morphemes is None:
            tokens.append(piece.lower())
        else:
            tokens += [_lemma(morpheme) for morpheme in morphemes if _is_kept(morpheme)]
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
        morpheme list (mixed words joined) for reuse by augment_reading_tokens.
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
    lowercased ("Set deploy_target." → "set deploy target", #3307). Nothing
    splits the result further than at its spaces.

    In both, a run of ASCII letters and digits is one token, with the + or #
    after it ("k8s", "c#", ``_join_runs``).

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
    an expansion to it adds them to the query (``synonyms.expand_query_tokens``).
    On a Sudachi failure the lowercased text.
    """
    if not text:
        return ""
    if not _CJK_PATTERN.search(text):
        return _tokenize_non_cjk(text)
    try:
        return "".join(_lemma(token) for token in _morphemes(text))
    except Exception as e:
        logger.warning("sudachi_normalize_failed", text_length=len(text), error=str(e))
        return text.lower()


#: The words of a text before #3307: everything between two spaces.
_SPACED_WORD = re.compile(r"\S+")


def _surface_words(query: str, tokens: str, pattern: re.Pattern[str]) -> list[str]:
    """The lowercased words of ``query`` that are not among ``tokens``, each once."""
    # Also what ``pattern`` makes of the tokens: a store that cuts ``usb-c`` at
    # the hyphen already holds ``usb`` and ``c`` through that token.
    held = {*tokens.split(), *pattern.findall(tokens)}
    words = dict.fromkeys(pattern.findall(query.lower()))
    return [word for word in words if word not in held]


def _joined_pieces(morphemes: Any | None) -> list[str]:
    """The tokens Japanese text held before #3307 for its joined words, each once."""
    return list(
        dict.fromkeys(
            _lemma(piece)
            for morpheme in morphemes or ()
            if isinstance(morpheme, _Joined)
            for piece in morpheme.pieces
            if piece.part_of_speech()[0] not in _STOP_POS
        )
    )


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

    #3307: next to its tokens a query carries the previous form of its words,
    where the tokens lack it. Only the query does, never a document:

    - A query without kana or kanji carries its words as typed, the lowercased
      text split at spaces. Documents without them that were indexed before the
      keyword rebuild, and those of feed-managed contexts the rebuild leaves
      alone, hold ``deploy_target`` as one token, and still have to match a
      query for it. The dictionary also segments some words by their
      neighbours: "Inc." alone is ``inc`` but "Acme Inc. filed" keeps
      ``inc.``. The typed form covers those. (A decimal before a final period
      is cut in a third way, "pi is 3.14." -> ``pi is 3 14``, which a query for
      "3.14" misses.) These words are added after the synonyms. One the synonym
      dictionary holds as written ("blu-ray", whose tokens ``blu ray`` are two)
      is expanded too.
    - A query with kana or kanji carries the pieces of its mixed words
      ("k8s の設定" -> ``k8s 設定 ... k 8 s``), as it did before they were
      joined: documents with kana or kanji held only those. The pieces can go
      once every row is rebuilt.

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
        held = set(combined.split())
        pieces = [piece for piece in _joined_pieces(sudachi_tokens) if piece not in held]
        return expand(" ".join([combined, *pieces]) if pieces else combined)
    from utils.synonyms import get_synonym_dict

    synonyms = get_synonym_dict()
    triggers = [w for w in _surface_words(query, combined, _SPACED_WORD) if w in synonyms]
    expanded = " ".join(
        token for token in expand(" ".join([combined, *triggers])).split() if token not in triggers
    )
    return " ".join([*expanded.split(), *_surface_words(query, expanded, surface_word)])
