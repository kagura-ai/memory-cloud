"""Contract of the extra queries for the English stemming measurement (#3308).

The queries ask over the frozen kagura_L documents. What makes one a word-form
or a stem-risk query is checked against the texts themselves, without a
stemmer: the file was written before any variant existed.
"""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest
import yaml

from tests.eval.tools.corpus import load_corpus

_FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.fixture(scope="module")
def corpus():
    return load_corpus(_FIXTURES / "kagura_l.yaml")


@pytest.fixture(scope="module")
def queries():
    raw = yaml.safe_load((_FIXTURES / "stemming_queries.yaml").read_text(encoding="utf-8"))
    return raw["queries"]


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", text.lower()))


def test_counts_and_ids(corpus, queries):
    assert Counter(q["population"] for q in queries) == {"word-form": 20, "stem-risk": 20}
    assert {q["bucket"] for q in queries} == {"english-stemming"}
    assert {q["split"] for q in queries} == {"heldout"}
    ids = [q["id"] for q in queries]
    assert len(set(ids)) == len(ids)
    assert not set(ids) & {q.id for q in corpus.queries}
    assert not {q["text"] for q in queries} & {q.text for q in corpus.queries}
    for q in queries:
        assert q["relevant"], q["id"]
        assert set(q["relevant"]) <= set(corpus.docs_by_id), q["id"]


def test_word_form_queries_share_no_form_with_their_documents(corpus, queries):
    for q in (q for q in queries if q["population"] == "word-form"):
        assert q["query_word"] in _words(q["text"]), q["id"]
        for doc_id in q["relevant"]:
            words = _words(corpus.docs_by_id[doc_id].text)
            assert q["document_word"] in words, (q["id"], doc_id)
            assert q["query_word"] not in words, (q["id"], doc_id)


def test_stem_risk_queries_name_a_word_or_an_identifier(corpus, queries):
    risk = [q for q in queries if q["population"] == "stem-risk"]
    assert Counter("identifier" in q for q in risk) == {False: 12, True: 8}
    for q in risk:
        texts = {d: corpus.docs_by_id[d].text for d in q["relevant"]}
        if "identifier" in q:
            assert q["text"] == q["identifier"]
            holders = {d.id for d in corpus.documents if q["identifier"] in d.text}
            assert holders == set(q["relevant"]), q["id"]
            continue
        assert q["query_word"] in _words(q["text"]), q["id"]
        assert all(q["query_word"] in _words(text) for text in texts.values()), q["id"]
        other = _words(corpus.docs_by_id[q["other_document"]].text)
        assert q["other_document"] not in q["relevant"], q["id"]
        assert q["other_word"] in other, q["id"]
        assert q["query_word"] not in other, q["id"]
