"""#3317: the point existence lookup of ``db.qdrant`` on both backends.

"No such point", "no such collection" and "the read failed" must stay apart: a
scan re-queues what the first one says.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
from qdrant_client.http.exceptions import UnexpectedResponse

from db import qdrant
from utils.exceptions import QdrantError

CTX = "22222222-2222-4222-8222-222222222222"


def _answer(status: int) -> UnexpectedResponse:
    return UnexpectedResponse(status, "reason", b"{}", httpx.Headers())


@pytest.fixture
def client(monkeypatch) -> MagicMock:
    client = MagicMock()
    client.retrieve = AsyncMock(return_value=[])
    client.scroll = AsyncMock(return_value=([], None))
    monkeypatch.setattr(qdrant, "_active_store", lambda: None)
    monkeypatch.setattr(qdrant, "get_qdrant_client", lambda: client)
    return client


async def test_the_points_that_exist_come_back_with_their_context(client):
    client.retrieve.return_value = [
        SimpleNamespace(id="a", payload={"context_id": CTX}),
        SimpleNamespace(id="b", payload={}),
    ]

    assert await qdrant.retrieve_point_contexts("c", ["a", "b", "x"]) == {"a": CTX, "b": None}

    kwargs = client.retrieve.await_args.kwargs
    assert (kwargs["with_payload"], kwargs["with_vectors"]) == (["context_id"], False)


async def test_no_ids_read_nothing(client):
    assert await qdrant.retrieve_point_contexts("c", []) == {}
    client.retrieve.assert_not_awaited()


async def test_a_collection_that_does_not_exist_is_none(client):
    client.retrieve.side_effect = client.scroll.side_effect = _answer(404)
    assert await qdrant.retrieve_point_contexts("c", ["a"]) is None
    assert await qdrant.collection_has_context_points("c", CTX) is False


@pytest.mark.parametrize("error", [_answer(500), RuntimeError("timed out")])
async def test_a_failed_read_is_an_error_not_a_missing_point(client, error):
    client.retrieve.side_effect = client.scroll.side_effect = error
    with pytest.raises(QdrantError):
        await qdrant.retrieve_point_contexts("c", ["a"])
    with pytest.raises(QdrantError):
        await qdrant.collection_has_context_points("c", CTX)


async def test_the_lance_store_answers_and_sees_what_another_handle_wrote(monkeypatch, tmp_path):
    pytest.importorskip("lancedb")
    from db.lance_store import DEFAULT_COLLECTION, LanceVectorStore

    async def write(store, memory_id) -> None:
        await store.add_memory(
            user_id="u",
            memory_id=memory_id,
            vector=[0.1, 0.2, 0.3, 0.4],
            payload={"summary": "手続き", "type": "note"},
            workspace_id="11111111-1111-4111-8111-111111111111",
            context_id=CTX,
        )

    writer, reader = (LanceVectorStore(str(tmp_path / "lance")) for _ in range(2))
    monkeypatch.setattr(qdrant, "_active_store", lambda: reader)
    first, later = uuid4(), uuid4()
    ids = [str(first), str(later)]

    # No table yet: absent, as a Qdrant collection, and the read creates none.
    assert await qdrant.retrieve_point_contexts(DEFAULT_COLLECTION, ids) is None
    assert await reader.list_collections() == []
    assert await qdrant.collection_has_context_points(DEFAULT_COLLECTION, CTX) is False

    await write(writer, first)
    assert await qdrant.retrieve_point_contexts(DEFAULT_COLLECTION, ids) == {str(first): CTX}
    await write(writer, later)
    assert await qdrant.retrieve_point_contexts(DEFAULT_COLLECTION, ids) == {
        str(first): CTX,
        str(later): CTX,
    }
    assert await qdrant.collection_has_context_points(DEFAULT_COLLECTION, CTX) is True
    assert await qdrant.collection_has_context_points(DEFAULT_COLLECTION, str(uuid4())) is False
