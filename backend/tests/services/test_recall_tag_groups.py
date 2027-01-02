"""``filters.tag_groups`` in recall: checked first, handed to both searches unchanged.

The real ``MemoryService.recall`` and ``SearchService.hybrid_search`` with only
their IO mocked. What the stores select with it is judged on real engines in
``tests/integration/test_tag_groups_recall_qdrant.py``.
"""

from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.dialects import postgresql

from models.schemas import RecallRequest
from services.memory_listing import (
    compile_memory_filters,
    recall_row_predicates,
    tag_groups_predicates,
)
from services.memory_service import MemoryService
from services.recall_related_index import expand_recall
from services.user_facts_lane import lane_filters
from tests.services.sleep.test_related_index import pair, reader
from tests.services.test_recall_degraded_fallback import _search
from utils.exceptions import OpenAIError
from utils.tag_groups import CONFLICT_MESSAGE
from utils.tag_normalize import TAG_GROUPS_FILTER_KEY

GROUPS = [["A", "B"], ["C"]]


def _sql(predicates) -> list[tuple[str, dict[str, Any]]]:
    compiled = [p.compile(dialect=postgresql.dialect()) for p in predicates]
    return [(str(c), dict(c.params)) for c in compiled]


async def _recall(filters: dict[str, Any] | None, **kwargs: Any) -> tuple[MemoryService, Any]:
    # A bare MagicMock session skips the capacity reads (tests/conftest.py).
    service = MemoryService(MagicMock())
    service.search_service.hybrid_search = AsyncMock(return_value=[])  # type: ignore[method-assign]
    service._recall_check_agent_bindings = AsyncMock()  # type: ignore[method-assign]
    error = None
    with patch("services.tag_resolution.fetch_vocabulary_cached", AsyncMock(return_value={})):
        try:
            await service.recall(
                request=RecallRequest(query="q", k=5, filters=filters),
                user_id="u1",
                current_context_id=uuid4(),
                current_workspace_id=uuid4(),
                **kwargs,
            )
        except ValueError as exc:
            error = exc
    return service, error


@pytest.mark.asyncio
@pytest.mark.parametrize("many", [False, True])
async def test_the_search_gets_the_checked_groups_and_the_callers_filters_stay(many) -> None:
    sent = {"type": "note", "tag_groups": [["A", "B", "A"], ["C"], ["C"]]}
    before = deepcopy(sent)
    service, error = await _recall(sent, **({"context_ids": [uuid4(), uuid4()]} if many else {}))
    assert error is None
    search = service.search_service.hybrid_search
    assert search.await_args.kwargs["filters"] == {  # type: ignore[attr-defined]
        "type": "note",
        "tag_groups": [["A", "B"], ["C"], ["C"]],
    }
    assert sent == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filters", "message"),
    [
        ({"tag_groups": []}, "tag_groups must be a non-empty array of arrays of tags"),
        ({"tag_groups": None}, "tag_groups must be a non-empty array of arrays of tags"),
        ({"tag_groups": '[["A"]]'}, "tag_groups must be a non-empty array of arrays of tags"),
        ({"tag_groups": [["A"], []]}, "tag_groups[1] must be a non-empty array of tags"),
        ({"tag_groups": [["A", " "]]}, "tag_groups[0][1] must be a string that is not blank"),
        ({"tag_groups": [["A"]] * 11}, "tag_groups holds 11 groups; the limit is 10"),
        ({"tag_groups": [["A"] * 51]}, "tag_groups holds 51 tags; the limit is 50"),
        (
            {"tag_groups": [["x" * 101]]},
            "tag_groups[0][0] has 101 characters; the limit is 100",
        ),
        ({"tag_groups": GROUPS, "tags": []}, CONFLICT_MESSAGE),
        ({"tag_groups": GROUPS, "tags_match": "any"}, CONFLICT_MESSAGE),
        ({"tag_groups": GROUPS, "tags_normalize": False}, CONFLICT_MESSAGE),
    ],
)
async def test_a_bad_value_is_refused_before_any_work(filters, message) -> None:
    service, error = await _recall(filters)
    assert str(error) == message
    service.search_service.hybrid_search.assert_not_awaited()  # type: ignore[attr-defined]
    service._recall_check_agent_bindings.assert_not_awaited()  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_limits_themselves_are_accepted() -> None:
    groups = [[f"{g}-{t}".ljust(100, "x") for t in range(5)] for g in range(10)]
    service, error = await _recall({"tag_groups": groups})
    assert error is None
    search = service.search_service.hybrid_search
    assert search.await_args.kwargs["filters"] == {"tag_groups": groups}  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_internal_key_of_a_caller_has_no_effect() -> None:
    for filters in ({"tag_groups": GROUPS}, {"tags": ["A"]}):
        service, error = await _recall({**filters, TAG_GROUPS_FILTER_KEY: [["Z"]]})
        assert error is None
        search = service.search_service.hybrid_search
        assert search.await_args.kwargs["filters"] == filters  # type: ignore[attr-defined]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_identity_links")
async def test_both_searches_and_the_keyword_fallback_get_the_groups() -> None:
    from services.search_service import SearchService

    real = SearchService.hybrid_search

    async def with_groups(self, *args: Any, **kwargs: Any) -> Any:
        return await real(self, *args, **{**kwargs, "filters": {"tag_groups": GROUPS}})

    for error, mode in ((None, "hybrid"), (OpenAIError("down"), "hybrid")):
        vector, keyword = AsyncMock(return_value=[]), AsyncMock(return_value=[])
        degradation: dict[str, Any] = {}
        with patch.object(SearchService, "hybrid_search", new=with_groups):
            await _search(
                search_mode=mode,
                embed_error=error,
                degradation=degradation,
                fulltext=keyword,
                vector_search=vector,
            )
        assert keyword.await_args.kwargs["filters"] == {"tag_groups": GROUPS}
        if error is None:
            assert vector.await_args.kwargs["filters"] == {"tag_groups": GROUPS}
        else:
            vector.assert_not_awaited()
            assert degradation["degraded"] is True


# ------------------------------------------------- rows from outside the search


def test_a_row_read_outside_the_search_is_held_to_the_groups() -> None:
    filters = {"type": "note", "tag_groups": GROUPS}
    found = _sql(recall_row_predicates(filters))
    assert sorted(map(str, found)) == sorted(map(str, _sql(compile_memory_filters(filters))))
    assert sum("&&" in sql for sql, _ in found) == 2


def test_an_unchecked_value_never_reads_as_no_filter() -> None:
    with pytest.raises(ValueError, match="tag_groups"):
        recall_row_predicates({"tag_groups": []})


@pytest.mark.asyncio
async def test_the_related_index_reads_its_rows_with_the_groups_once(monkeypatch) -> None:
    monkeypatch.setenv("RECALL_RELATED_INDEX_ENABLED", "true")
    source, target, index = pair()
    service, args = reader(source, [target])
    args["filters"] = {"context_id": str(source.context_id), "tag_groups": GROUPS}
    with (
        patch("services.recall_related_index.candidate_links", AsyncMock(return_value=[index])),
        patch(
            "services.agent_binding_service.filter_memory_rows_by_binding",
            AsyncMock(return_value=([target], 0)),
        ),
        patch(
            "services.permission_service.PermissionService.can_access_memory",
            AsyncMock(return_value=True),
        ),
    ):
        hits, _rows = await expand_recall(service, **args)
    assert len(hits) == 1
    [(sql, params)] = _sql([service.db.scalars.await_args.args[0]])
    assert sql.count("&&") == len(tag_groups_predicates(GROUPS)) == 2
    assert [v for v in params.values() if isinstance(v, list)][-2:] == GROUPS


def test_the_user_facts_lane_keeps_its_own_filter() -> None:
    """As with ``tags``: the lane is a separate section, not the search's page."""
    for filters in ({"tags": ["A"]}, {"tag_groups": GROUPS}):
        request = SimpleNamespace(filters=filters)
        assert lane_filters(request) == {"type": "fact"}  # type: ignore[arg-type]


# ------------------------------------------------------------- the request model


@pytest.mark.parametrize("value", [GROUPS, None, "x"])
def test_the_key_beside_the_filters_is_refused(value) -> None:
    with pytest.raises(ValidationError, match="use filters.tag_groups"):
        RecallRequest.model_validate({"query": "q", "tag_groups": value})


def test_other_unknown_keys_stay_ignored() -> None:
    assert RecallRequest.model_validate({"query": "q", "tags": ["A"]}).filters is None


def test_the_published_schema_names_the_filter() -> None:
    filters = RecallRequest.model_json_schema()["properties"]["filters"]
    assert "tag_groups" in filters["description"]
