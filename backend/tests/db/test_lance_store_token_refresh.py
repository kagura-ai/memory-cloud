"""#2986: the LanceDB full-text column follows a point's rewritten token fields.

The keyword rebuild writes a summary point's token fields through the store's
payload update; the store rebuilds the point's ``search_text`` from them. A
point indexed with the dictionary-form token of 引越し is not found by a query
for 引越し (now the normalized token 引っ越し) until its tokens are rewritten.
Runs against an on-disk store under ``tmp_path``; skipped without the ``lite``
extra.
"""

from __future__ import annotations

import re
from uuid import uuid4

import pytest

pytest.importorskip("lancedb")

from db.lance_store import (  # noqa: E402
    DEFAULT_COLLECTION,
    LanceVectorStore,
    _build_search_text,
    _fts_query,
)
from utils.tokenizer import build_fulltext_query, tokenize_for_search  # noqa: E402

WS = "11111111-1111-4111-8111-111111111111"
CTX = "22222222-2222-4222-8222-222222222222"
USER = "google-oauth2|456"


async def test_rewritten_token_fields_rebuild_the_full_text_column(tmp_path):
    store = LanceVectorStore(str(tmp_path / "lance"))
    memory_id = uuid4()
    await store.ensure_collection(4, DEFAULT_COLLECTION)
    await store.add_memory(
        user_id=USER,
        memory_id=memory_id,
        vector=[0.1, 0.2, 0.3, 0.4],
        # As written before #2986: the dictionary form of 引越し.
        payload={
            "summary": "引越しの手続き",
            "summary_tokens": "引越し 手続き",
            "type": "note",
            "scope": "working",
        },
        workspace_id=WS,
        context_id=CTX,
    )

    async def hits() -> list[str]:
        results = await store.search_fulltext(USER, "引越し", WS, CTX, limit=5)
        return [str(r["id"]) for r in results]

    assert str(memory_id) not in await hits()

    await store.update_payload(
        memory_id, {"summary_tokens": tokenize_for_search("引越しの手続き")}, DEFAULT_COLLECTION
    )

    assert str(memory_id) in await hits()


async def test_retrieve_payloads_reads_stored_payloads_and_skips_absent_rows(tmp_path):
    """The keyword rebuild compares the stored token fields before a rewrite
    (``db.qdrant.retrieve_keyword_points`` reads them here on LanceDB)."""
    store = LanceVectorStore(str(tmp_path / "lance"))
    memory_id = uuid4()
    await store.ensure_collection(4, DEFAULT_COLLECTION)
    await store.add_memory(
        user_id=USER,
        memory_id=memory_id,
        vector=[0.1, 0.2, 0.3, 0.4],
        payload={"summary": "手続き", "summary_tokens": "手続き", "type": "note"},
        workspace_id=WS,
        context_id=CTX,
    )

    found = await store.retrieve_payloads(DEFAULT_COLLECTION, [str(memory_id), str(uuid4())])

    assert list(found) == [str(memory_id)]
    assert found[str(memory_id)]["summary_tokens"] == "手続き"
    assert found[str(memory_id)]["context_id"] == CTX
    assert await store.retrieve_payloads(DEFAULT_COLLECTION, []) == {}


async def test_retrieve_keyword_points_reads_the_lance_store(monkeypatch, tmp_path):
    from db import qdrant

    store = LanceVectorStore(str(tmp_path / "lance"))
    memory_id = uuid4()
    await store.ensure_collection(4, DEFAULT_COLLECTION)
    await store.add_memory(
        user_id=USER,
        memory_id=memory_id,
        vector=[0.1, 0.2, 0.3, 0.4],
        payload={"summary": "手続き", "summary_tokens": "手続き"},
        workspace_id=WS,
        context_id=CTX,
    )
    monkeypatch.setattr(qdrant, "_active_store", lambda: store)

    points = await qdrant.retrieve_keyword_points([memory_id], DEFAULT_COLLECTION)

    assert points[str(memory_id)].payload["summary_tokens"] == "手続き"
    assert points[str(memory_id)].vector is None


async def test_a_query_reaches_identifiers_of_rows_not_rebuilt_yet(tmp_path):
    """#3307: the store's own tokenizer splits at punctuation, so a whole
    ``deploy_target`` in the query would count ``deploy`` and ``target`` twice."""
    store = LanceVectorStore(str(tmp_path / "lance"))
    await store.ensure_collection(4, DEFAULT_COLLECTION)
    ids = {}
    for text in (
        "the k8s cluster",
        "set deploy_target.",
        "acme released v0.217.1",
        "the 3rd floor",
    ):
        for state, tokens in (("old", text), ("new", tokenize_for_search(text))):
            ids[text, state] = uuid4()
            await store.add_memory(
                user_id=USER,
                memory_id=ids[text, state],
                vector=[0.1, 0.2, 0.3, 0.4],
                payload={"summary": text, "summary_tokens": tokens, "type": "note"},
                workspace_id=WS,
                context_id=CTX,
            )

    async def scores(query: str) -> dict[str, float]:
        results = await store.search_fulltext(USER, query, WS, CTX, limit=20)
        return {str(r["id"]): r["score"] for r in results}

    for query, text in (
        ("k8s", "the k8s cluster"),
        ("deploy_target", "set deploy_target."),
        ("v0.217.1", "acme released v0.217.1"),
        ("3rd", "the 3rd floor"),
    ):
        found = await scores(query)
        assert {str(ids[text, "old"]), str(ids[text, "new"])} <= found.keys(), query

    assert await scores("deploy_target") == await scores("deploy target")


async def _table(tmp_path, rows: list[tuple[str, str]]) -> tuple[LanceVectorStore, dict[str, str]]:
    """A store holding ``(text, token field)`` rows, and the text of each row's id."""
    store = LanceVectorStore(str(tmp_path / "lance"))
    await store.ensure_collection(4, DEFAULT_COLLECTION)
    texts = {}
    for text, tokens in rows:
        memory_id = uuid4()
        texts[str(memory_id)] = text
        await store.add_memory(
            user_id=USER,
            memory_id=memory_id,
            vector=[0.1, 0.2, 0.3, 0.4],
            payload={"summary": text, "summary_tokens": tokens, "type": "note"},
            workspace_id=WS,
            context_id=CTX,
        )
    return store, texts


MIXED_TEXTS = [
    "oauth2 login flow",
    "oauth token refresh",
    "Top 2 priorities for Q2: 2 hires",
    "deploy to k8s today",
    "keep 8 versions in S3",
    "written in C# and Go",
    "written in C++",
    "the C language",
    "released v0.210.0",
    "returns 0 on success",
    "set deploy_target first",
    "pi is 3.14.",
    "call AT&T support",
]

#: Query -> the texts it finds.
MIXED_HITS = [
    ("oauth2", {"oauth2 login flow", "oauth token refresh"}),
    ("k8s", {"deploy to k8s today"}),
    ("C#", {"written in C# and Go"}),
    ("C++", {"written in C++"}),
    ("v0.210.0", {"released v0.210.0"}),
    ("210", {"released v0.210.0"}),
    ("deploy_target", {"set deploy_target first", "deploy to k8s today"}),
    ("target", {"set deploy_target first"}),
    ("3.14", {"pi is 3.14."}),
    ("AT&T", {"call AT&T support"}),
    ("2", {"Top 2 priorities for Q2: 2 hires", "oauth2 login flow"}),
]


async def test_mixed_words_match_whole_in_the_full_text_index(tmp_path):
    """The index would cut ``c#`` to ``c`` and ``v0.210.0`` to its parts again."""
    store, texts = await _table(tmp_path, [(t, tokenize_for_search(t)) for t in MIXED_TEXTS])
    for query, wanted in MIXED_HITS:
        results = await store.search_fulltext(USER, query, WS, CTX, limit=50)
        assert {texts[str(r["id"])] for r in results} == wanted, query


@pytest.mark.parametrize("touched", [False, True])
async def test_mixed_words_find_rows_not_rebuilt_yet(tmp_path, touched):
    """As they were written, and after an update of another payload field (it
    builds the full-text column again from the old token fields)."""
    store, texts = await _table(tmp_path, [(t, t.lower()) for t in MIXED_TEXTS])
    if not touched:
        for row_id, text in texts.items():
            store._open(DEFAULT_COLLECTION).update(
                where=f"id = '{row_id}'", values={"search_text": text.lower()}
            )
    for query, text in (
        ("oauth2", "oauth2 login flow"),
        ("k8s", "deploy to k8s today"),
        ("C#", "written in C# and Go"),
        ("C++", "written in C++"),
        ("v0.210.0", "released v0.210.0"),
        ("deploy_target", "set deploy_target first"),
        ("3.14", "pi is 3.14."),
        ("2", "Top 2 priorities for Q2: 2 hires"),
    ):
        results = await store.search_fulltext(USER, query, WS, CTX, limit=50)
        assert text in {texts[str(r["id"])] for r in results}, query


async def test_japanese_rows_match_before_and_after_a_rewrite(tmp_path):
    """Rows written before keep the tokens as they are; the query has both forms."""
    old, new = "旧 k8s 3.14 の設定", "新 k8s 3.14 の設定"
    store, texts = await _table(tmp_path, [(t, tokenize_for_search(t)) for t in (old, new)])
    old_id = next(i for i, t in texts.items() if t == old)
    table = store._open(DEFAULT_COLLECTION)
    table.update(where=f"id = '{old_id}'", values={"search_text": tokenize_for_search(old)})
    for query in ("k8s を使う", "3.14 とは", "8"):
        results = await store.search_fulltext(USER, query, WS, CTX, limit=50)
        assert {texts[str(r["id"])] for r in results} == {old, new}, query


def test_a_whole_word_is_one_index_term_and_counts_its_fragments_once():
    text = _build_search_text({"content_tokens": tokenize_for_search("released v0.210.0 to k8s")})
    words = re.findall(r"[^\W_]+", text)
    assert text.split() == words  # nothing the index would cut further
    assert (words.count("210"), words.count("v0")) == (1, 0)
    assert len(words) == len(set(words)) + 1  # 0 twice, as in the text
    assert all(len(word) <= 40 for word in words)  # the index drops longer ones


@pytest.mark.parametrize("query", ["Set deploy_target first", "hello world", "引越しの手続き"])
def test_a_query_without_such_words_is_the_shared_one(query):
    assert _fts_query(query) == build_fulltext_query(query, surface_word=re.compile(r"[^\W_]{2,}"))


def test_a_query_repeats_no_term():
    terms = _fts_query("k8s 2 C# c v0.2.1 (k8s)").split()
    assert len(terms) == len(set(terms))
