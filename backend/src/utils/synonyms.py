"""Sudachi synonym dictionary for query-time synonym expansion.

Issue #69: Lazy-loads Sudachi synonyms.txt on first use and provides
O(1) synonym lookup for BM25 query expansion.

Format: CSV with group_id as first column, surface form at column index 8.
Empty lines separate groups. All surfaces in the same group are synonyms.
Column 2 is SudachiDict's expansion-control flag: 0 (or empty) = always used
for expansion; 1 = not a trigger of its group's expansion, but still an
expansion of the group's other entries; 2 = never used (the file keeps such
entries as a deletion record).

#2986: the keyword tokens are Sudachi normalized forms, so each surface is
normalized once at load (``utils.tokenizer.normalize_term``) and the dictionary
is keyed by, and expands to, normalized forms: spelling variants in one group
collapse to one entry, and a token never expands to a variant of itself. A
Latin-script surface becomes its keyword tokens (#3307; a word with a number in
it the whole word only, "sk2"): one of several tokens
("blu ray") is an expansion of its group, but no single token equals it. Such a
surface, and one whose tokens differ from it otherwise ("€" has none), triggers
its group as written, lowercased ("blu-ray"), when it has no space: that is a
word of a query (``utils.tokenizer.build_fulltext_query``), and for a few
("fade-in") one token inside Japanese text.

Source: ``src/main/text/synonyms.txt`` of SudachiDict release v20261015
(tag ``v20261015``, commit 830bf9e1313f6f75235ba87ee041e144dbcad8c1, #2985), the
release of the locked ``sudachidict-core``:
https://github.com/WorksApplications/SudachiDict/blob/v20261015/src/main/text/synonyms.txt
Compare against a newer release's file before replacing it.
License: Apache License 2.0 (SudachiDict, Works Applications Co., Ltd.), the
license of the Sudachi dictionary itself.
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from pathlib import Path

from utils.logger import get_logger

logger = get_logger(__name__)

# Lazy-loaded singleton
_synonym_dict: dict[str, list[str]] | None = None

# Cap expanded tokens to prevent BM25 score distortion from large synonym groups
MAX_EXPANDED_TOKENS = 50

# Column 2 (expansion-control flag) values, see the module docstring
_EXPAND_ALWAYS = "0"
_EXPAND_TARGET_ONLY = "1"
_EXPAND_NEVER = "2"

# The file writes a comma, slash or quote inside a surface as an escape (\u002C)
_ESCAPE = re.compile(r"\\u([0-9A-Fa-f]{4})")

# Words of a synonym of several words that are not added to a query on their own
_FUNCTION_WORDS = frozenset(
    "a an and as at be by for in is it no of off on or out the to up".split()
)

# Default path: backend/src/data/sudachi_synonyms.txt (relative to this module)
_DEFAULT_PATH = Path(__file__).parent.parent / "data" / "sudachi_synonyms.txt"


def _load_synonyms(path: str | Path | None = None) -> dict[str, list[str]]:
    """Parse Sudachi synonyms.txt into {surface: [all_synonyms]} dict.

    Args:
        path: Path to synonyms.txt (default: backend/data/sudachi_synonyms.txt)

    Returns:
        Dict mapping each normalized form that triggers an expansion (flag 0),
        and each lowercased Latin-script surface that differs from it, to the
        other normalized forms of its group(s) (flag 0 or 1), in file order,
        without duplicates
    """
    from utils.tokenizer import contains_cjk, normalize_term

    filepath = Path(path) if path else _DEFAULT_PATH
    if not filepath.exists():
        logger.warning("sudachi_synonyms_not_found", path=str(filepath))
        return {}

    # Group the normalized surfaces by group_id; the group's triggers are the
    # terms with at least one surface flagged 0 (column 2). A flag-2 surface
    # is left out; a flag-1 one is a member (an expansion) only.
    groups: dict[str, list[str]] = defaultdict(list)
    triggers: dict[str, set[str]] = defaultdict(set)
    # As-written trigger -> its term, where the two differ (module docstring).
    written: dict[str, dict[str, str]] = defaultdict(dict)
    normalized: dict[str, str] = {}
    # Per group: the flag-0 surfaces as written (lowercased), plus the terms of
    # the flag-0 surfaces with kana or kanji, and the flag-1 surfaces without.
    # A term that only a differently written Latin or symbol surface
    # normalizes to (㎡ -> m2) is not a trigger when the group lists that
    # spelling as a target only; a reading's term (ピーアール -> pr) still is.
    literal: dict[str, set[str]] = defaultdict(set)
    target_only: dict[str, set[str]] = defaultdict(set)

    with open(filepath, encoding="utf-8") as f:
        reader = csv.reader(f)
        for row in reader:
            if not row or len(row) < 9:
                continue
            group_id = row[0].strip()
            surface = _ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), row[8]).strip()
            flag = row[2].strip() or _EXPAND_ALWAYS
            if not group_id or not surface or flag == _EXPAND_NEVER:
                continue
            term = normalized.get(surface)
            if term is None:
                term = normalized[surface] = normalize_term(surface)
            if term and term not in groups[group_id]:
                groups[group_id].append(term)
            word = surface.lower()
            if flag == _EXPAND_TARGET_ONLY:
                if not contains_cjk(word):
                    target_only[group_id].add(word)
            else:
                triggers[group_id].add(term)
                literal[group_id].add(term if contains_cjk(surface) else word)
                if word != term and len(word.split()) == 1 and not contains_cjk(word):
                    written[group_id][word] = term

    # Build reverse lookup: trigger term → the other terms of its group(s)
    synonym_dict: dict[str, list[str]] = {}
    for group_id, surfaces in groups.items():
        withheld = target_only[group_id] - literal[group_id]
        keys = {
            term: term for term in surfaces if term in triggers[group_id] and term not in withheld
        }
        for surface, term in (keys | written[group_id]).items():
            # Include all group members except self
            others = [s for s in surfaces if s not in (surface, term)]
            if not others:
                continue  # A group of one entry has no synonyms
            if surface in synonym_dict:
                # Surface appears in multiple groups — merge deterministically
                existing_list = synonym_dict[surface]
                for s in others:
                    if s not in existing_list:
                        existing_list.append(s)
            else:
                synonym_dict[surface] = others

    logger.info(
        "sudachi_synonyms_loaded",
        entries=len(synonym_dict),
        groups=len(groups),
        path=str(filepath),
    )
    return synonym_dict


def get_synonym_dict() -> dict[str, list[str]]:
    """Get the lazy-loaded synonym dictionary (singleton).

    Returns:
        Dict mapping surface forms to their synonyms
    """
    global _synonym_dict
    if _synonym_dict is None:
        _synonym_dict = _load_synonyms()
    return _synonym_dict


def expand_synonyms(token: str) -> list[str]:
    """Expand a token to include its synonyms.

    Args:
        token: A single keyword token (``tokenize_for_search``: a normalized form)

    Returns:
        List containing the token itself + any synonyms.
        Returns [token] if no synonyms found.
    """
    synonyms = get_synonym_dict().get(token, [])
    if synonyms:
        return [token, *synonyms]
    return [token]


def _expansion_pieces(synonym: str) -> list[str]:
    """The tokens a synonym adds to a query.

    Each token matches on its own, so one that matches text that has nothing
    to do with the synonym is left out (#3307): a single ASCII character, a
    bare number, and of several tokens ("on line shop", "fade in", "sold out",
    "mitsui o s k lines", "coronavirus 2") the short function words too.
    Where nothing else is left ("m a c"), the pieces joined ("mac") stand for
    it. A synonym of one token is added as it is.
    """
    pieces = synonym.split()
    if len(pieces) < 2:
        return pieces
    telling = [
        piece
        for piece in pieces
        if not (piece.isascii() and len(piece) == 1)
        and not piece.isdecimal()
        and piece not in _FUNCTION_WORDS
    ]
    return telling or ["".join(pieces)]


def expand_query_tokens(tokens_str: str) -> str:
    """Expand all tokens in a query with their synonyms.

    Args:
        tokens_str: Space-separated tokens (from tokenize_for_search)

    Returns:
        Space-separated expanded tokens (original + synonyms)
    """
    if not tokens_str:
        return ""

    tokens = tokens_str.split()

    # First: ensure all original tokens are always included
    seen: set[str] = set()
    result: list[str] = []
    for token in tokens:
        if token not in seen:
            seen.add(token)
            result.append(token)

    # Then: fill remaining capacity with synonyms (cap prevents BM25 distortion)
    for token in tokens:
        for synonym in expand_synonyms(token)[1:]:  # Skip token itself (already added)
            for piece in _expansion_pieces(synonym):
                if piece in seen:
                    continue
                if len(result) >= MAX_EXPANDED_TOKENS:
                    logger.debug("synonym_expansion_capped", token_count=len(result))
                    return " ".join(result)
                seen.add(piece)
                result.append(piece)

    return " ".join(result)
