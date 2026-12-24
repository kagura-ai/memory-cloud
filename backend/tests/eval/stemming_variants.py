"""Keyword-token variants for the English stemming measurement (#3308).

Evaluation only: nothing under ``src`` knows these. ``keyword_variant`` swaps the
tokenizer functions the Qdrant keyword path uses for the length of a ``with``
block, so documents (``tasks.keyword_rebuild``) and queries
(``db.qdrant.search_memories_fulltext``) get the same tokens.

- ``T0``: the tokenizer and the synonym module of the release before #3307, read
  from that release's git tag.
- ``T1``: the tokenizer of this checkout.
- the stemmed candidates: T1 with every English token stemmed. See
  ``docs/eval/english-stemming.md`` for what they are and how one of them
  becomes T2.

The Porter2 stemmer is ``snowballstemmer`` (pure Python, BSD-3-Clause), a
package of the ``dev`` extra only.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import patch

_BACKEND = Path(__file__).resolve().parents[2]
#: The last release before the consistent ASCII tokenization (#3307).
T0_TAG = "v0.217.1"

# An English token: words with a digit or a sign ("k8s", "c#") keep their form.
_ENGLISH = re.compile(r"[a-z]{3,}")


@lru_cache(maxsize=1)
def _porter2() -> Any:
    import snowballstemmer

    return snowballstemmer.stemmer("english")


@lru_cache(maxsize=65536)
def porter2(word: str) -> str:
    """The Snowball English (Porter2) stem of a lowercase word."""
    return _porter2().stemWord(word)


def plural(word: str) -> str:
    """Harman's S-stemmer: plural endings only, the first rule whose ending fits."""
    if word.endswith("ies"):
        return word if word.endswith(("eies", "aies")) else word[:-3] + "y"
    if word.endswith("es"):
        return word if word.endswith(("aes", "ees", "oes")) else word[:-1]
    if word.endswith("s"):
        return word if word.endswith(("us", "ss")) else word[:-1]
    return word


@dataclass(frozen=True)
class Variant:
    """One way to make the keyword tokens."""

    name: str
    stem: Callable[[str], str] | None = None
    #: Keep the token and add its stem after it, instead of replacing it.
    both: bool = False
    #: The git tag whose tokenizer is used instead of this checkout's.
    tag: str | None = None


T0 = Variant("T0", tag=T0_TAG)
T1 = Variant("T1")
#: In the order of docs/eval/english-stemming.md, which breaks ties.
CANDIDATES = (
    Variant("porter2", stem=porter2),
    Variant("porter2-both", stem=porter2, both=True),
    Variant("plural", stem=plural),
    Variant("plural-both", stem=plural, both=True),
)


def stem_tokens(tokens: str, variant: Variant) -> str:
    """The space-separated ``tokens`` with the English ones stemmed."""
    if variant.stem is None:
        return tokens
    out: list[str] = []
    for token in tokens.split():
        stem = variant.stem(token) if _ENGLISH.fullmatch(token) else token
        if variant.both and stem != token:
            out.append(token)
        out.append(stem)
    return " ".join(out)


def _source_at(tag: str, path: str) -> str:
    result = subprocess.run(
        ["git", "show", f"{tag}:backend/{path}"],
        cwd=_BACKEND,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"cannot read {path} at {tag} ({result.stderr.strip()}); run `git fetch --tags`"
        )
    return result.stdout


@lru_cache(maxsize=1)
def _modules_at(tag: str) -> tuple[ModuleType, ModuleType]:
    """The ``utils.tokenizer`` and ``utils.synonyms`` modules of the release ``tag``.

    They import each other when called, so each gets the other's old version.
    """
    import sys

    names = {"utils.tokenizer": "eval_t0_tokenizer", "utils.synonyms": "eval_t0_synonyms"}
    modules = []
    for current, old in names.items():
        path = f"src/{current.replace('.', '/')}.py"
        source = _source_at(tag, path)
        for a, b in names.items():
            source = source.replace(f"from {a} import", f"from {b} import")
        module = ModuleType(old)
        module.__file__ = str(_BACKEND / path)  # the synonym file is found from here
        sys.modules[old] = module
        exec(compile(source, f"{tag}:{path}", "exec"), module.__dict__)  # noqa: S102
        modules.append(module)
    return modules[0], modules[1]


def _tag_patches(tag: str) -> dict[str, Any]:
    tokenizer, _ = _modules_at(tag)

    def build_query(query: str, **_steps: Any) -> str:
        return tokenizer.build_fulltext_query(query)

    return {
        "utils.tokenizer.tokenize_for_search": tokenizer.tokenize_for_search,
        "utils.tokenizer.tokenize_and_reading": tokenizer.tokenize_and_reading,
        "db.qdrant.build_fulltext_query": build_query,
    }


def _stem_patches(variant: Variant) -> dict[str, Any]:
    from utils import tokenizer

    search, both, term = (
        tokenizer.tokenize_for_search,
        tokenizer.tokenize_and_reading,
        tokenizer.normalize_term,
    )

    def tokenize_for_search(text: str) -> str:
        return stem_tokens(search(text), variant)

    def tokenize_and_reading(text: str, *, in_query: bool = False) -> tuple[str, str, Any | None]:
        lemmas, reading, morphemes = both(text, in_query=in_query)
        return stem_tokens(lemmas, variant), reading, morphemes

    def normalize_term(text: str) -> str:
        # The form a synonym has to have to equal a token. With the original
        # token kept next to the stem, that is the original.
        return term(text) if variant.both else stem_tokens(term(text), variant)

    return {
        "utils.tokenizer.tokenize_for_search": tokenize_for_search,
        "utils.tokenizer.tokenize_and_reading": tokenize_and_reading,
        "utils.tokenizer.normalize_term": normalize_term,
        # Bound at import, and what ``search_memories_fulltext`` passes on.
        "db.qdrant.tokenize_and_reading": tokenize_and_reading,
    }


@contextmanager
def keyword_variant(variant: Variant) -> Iterator[None]:
    """Index and search with the tokens of ``variant`` (Qdrant memory points only).

    Resource points of a sync feed are not covered: the eval corpus has none.
    """
    import db.qdrant  # noqa: F401 - patched by name below
    import utils.synonyms as synonyms

    if variant.tag is not None:
        patches = _tag_patches(variant.tag)
    elif variant.stem is not None:
        patches = _stem_patches(variant)
    else:
        patches = {}
    patchers = [patch(target, new) for target, new in patches.items()]
    # The synonym dictionary is loaded once in tokenizer form: load it again
    # inside the block, and leave nothing of it behind.
    patchers.append(patch.object(synonyms, "_synonym_dict", None))
    for patcher in patchers:
        patcher.start()
    try:
        yield
    finally:
        for patcher in reversed(patchers):
            patcher.stop()
