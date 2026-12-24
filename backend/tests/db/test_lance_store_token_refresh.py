"""#2986: the LanceDB full-text column follows a point's rewritten token fields.

The keyword rebuild writes a summary point's token fields through the store's
payload update; the store rebuilds the point's ``search_text`` from them. A
point indexed with the dictionary-form token of 引越し is not found by a query
for 引越し (now the normalized token 引っ越し) until its tokens are rewritten.
Runs against an on-disk store under ``tmp_path``; skipped without the ``lite``
extra.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

pytest.importorskip("lancedb")

from db.lance_store import DEFAULT_COLLECTION, LanceVectorStore  # noqa: E402
from utils.tokenizer import tokenize_for_search  # noqa: E402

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


async def _found(store: LanceVectorStore, texts: dict[str, str], query: str) -> set[str]:
    results = await store.search_fulltext(USER, query, WS, CTX, limit=50)
    return {texts[str(r["id"])] for r in results}


MIXED_TEXTS = [
    "oauth2 login flow",
    "oauth token refresh",
    "Top 2 priorities for Q2: 2 hires",
    "deploy to k8s today",
    "k8s-based deploy",
    "keep 8 versions in S3",
    "bought a new bike",
    "USB-C cable notes",
    "t-shirt size chart",
    "released v0.210.0",
    "set deploy_target first",
    "pi is 3.14.",
    "C#の勉強を始めた",
    "K8sの設定",
]

#: Query -> the texts it finds.
MIXED_HITS = [
    ("oauth2", {"oauth2 login flow", "oauth token refresh"}),
    ("oauth", {"oauth2 login flow", "oauth token refresh"}),
    ("k8s", {"deploy to k8s today", "k8s-based deploy", "K8sの設定"}),
    (
        "k8s を使う",
        {"deploy to k8s today", "k8s-based deploy", "K8sの設定", "keep 8 versions in S3"},
    ),
    ("what is a k8s operator", {"deploy to k8s today", "k8s-based deploy", "K8sの設定"}),
    ("usb", {"USB-C cable notes"}),
    ("shirt", {"t-shirt size chart"}),
    ("C#", {"C#の勉強を始めた", "USB-C cable notes"}),
    ("v0.210.0", {"released v0.210.0"}),
    ("210", {"released v0.210.0"}),
    ("target", {"set deploy_target first"}),
    ("3.14", {"pi is 3.14."}),
    ("s3", {"keep 8 versions in S3"}),
]


async def test_mixed_words_in_the_full_text_index(tmp_path):
    """The index cuts at punctuation, so ``C#`` and ``C`` are one word there."""
    store, texts = await _table(tmp_path, [(t, tokenize_for_search(t)) for t in MIXED_TEXTS])
    for query, wanted in MIXED_HITS:
        assert await _found(store, texts, query) == wanted, query


@pytest.mark.parametrize("touched", [False, True])
async def test_mixed_words_find_rows_not_rebuilt_yet(tmp_path, touched):
    """As they were written, and after an update of another payload field (it
    builds the full-text column again from the old token fields)."""
    url = "see https://example.com/a/b?q=1"
    store, texts = await _table(tmp_path, [(t, t.lower()) for t in [*MIXED_TEXTS, url]])
    if touched:
        for row_id in texts:
            await store.update_payload(row_id, {"importance": 0.9}, DEFAULT_COLLECTION)
    for query, text in (
        ("oauth2", "oauth2 login flow"),
        ("k8s", "deploy to k8s today"),
        ("k8s", "k8s-based deploy"),
        ("usb", "USB-C cable notes"),
        ("v0.210.0", "released v0.210.0"),
        ("deploy_target", "set deploy_target first"),
        ("target", "set deploy_target first"),
        ("3.14", "pi is 3.14."),
        ("2", "Top 2 priorities for Q2: 2 hires"),
        ("example", url),
    ):
        assert text in await _found(store, texts, query), query


async def test_japanese_rows_match_before_and_after_a_rewrite(tmp_path):
    old, new = "旧 k8s の設定", "新 k8s の設定"
    store, texts = await _table(tmp_path, [(old, "旧 k 8 s 設定"), (new, tokenize_for_search(new))])
    assert await _found(store, texts, "k8s を使う") == {old, new}
    # As before this change: without kana or kanji the query has no pieces.
    assert await _found(store, texts, "k8s") == {new}


async def test_a_query_with_a_mixed_word_counts_no_word_twice(tmp_path):
    store, _ = await _table(tmp_path, [(t, tokenize_for_search(t)) for t in MIXED_TEXTS])

    async def scores(query: str) -> list[float]:
        return [r["score"] for r in await store.search_fulltext(USER, query, WS, CTX, limit=50)]

    assert await scores("v0.210.0") == await scores("v0 210 0")
    assert await scores("k8s-based") == await scores("k8s based")


async def test_a_name_with_its_number_in_the_full_text_index(tmp_path):
    """The index does not cut ``python3`` itself: the row holds ``python`` as well."""
    japanese, english, rules = "Python3で書く", "install python3 today", "the 3 rules"
    store, texts = await _table(
        tmp_path, [(t, tokenize_for_search(t)) for t in (japanese, english, rules)]
    )
    for query in ("python", "Python", "python3"):
        assert await _found(store, texts, query) == {japanese, english}, query
    # A query with kana or kanji keeps the number, as it always did.
    assert await _found(store, texts, "Python3 の本") == {japanese, english, rules}
    assert await _found(store, texts, "3") == {japanese, english, rules}


@pytest.mark.parametrize(
    ("query", "terms"),
    [
        ("python3", "python python3"),
        ("python3, 100mb", "python python3 mb 100mb"),
        ("Python3.", "python python3"),
        ("x_python3", "x python python3"),
    ],
)
def test_no_term_of_a_name_with_its_number_is_counted_twice(monkeypatch, query, terms):
    import utils.synonyms as synonyms_module
    from db.lance_store import _FTS_WORD
    from utils.tokenizer import build_fulltext_query

    monkeypatch.setattr(synonyms_module, "get_synonym_dict", dict)
    expanded = build_fulltext_query(query, surface_word=_FTS_WORD)
    assert expanded == terms
    units = _FTS_WORD.findall(expanded)
    assert len(units) == len(set(units))
