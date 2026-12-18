"""``also_current`` on a recall row (#3217): where it sits and when it is absent.

The service marks a row that heads one of two or more current chains of a
fact (``tests/integration/test_3217_also_current_db.py``). Here: the three
MCP shapes carry it right after the summary (``summary_cut``), before content;
it is absent on every unmarked row and from REST / explore bodies; the
small-budget fit still holds; bootstrap rows never carry it.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import pytest

from mcp_server.tools import memory as mcp_memory
from mcp_server.tools._helpers import _dumps
from models.schemas import ALSO_CURRENT_HINT, AlsoCurrent, MemoryResponse, RecallResponse
from tests.mcp_server.test_recall_minimal_reply import _context, _heavy_shell
from utils.recall_projection import recall_result_item

OTHER = UUID(int=99)


def _memory(n: int = 1, **overrides: Any) -> MemoryResponse:
    fields: dict[str, Any] = {
        "memory_id": UUID(int=n),
        "summary": f"Breakfast moved from 7 to 8, version {n}",
        "context_summary": "When planning the morning",
        "type": "fact",
        "importance": 0.6,
        "scope": "persistent",
        "created_at": datetime(2026, 8, 1, 9, 30, tzinfo=UTC),
        "updated_at": None,
        "client": "mcp",
        "tags": ["morning"],
        "context": None,
        "score": 0.8,
    }
    fields.update(overrides)
    return MemoryResponse(**fields)


def _marked(**overrides: Any) -> MemoryResponse:
    return _memory(
        also_current=AlsoCurrent(
            memory_ids=[OTHER], dates=["2026-12-16"], own_date="2026-08-01T09:30:00Z"
        ),
        **overrides,
    )


EXPECTED = {
    "memory_ids": [str(OTHER)],
    "dates": ["2026-12-16"],
    "own_date": "2026-08-01T09:30:00Z",
    "hint": ALSO_CURRENT_HINT,
}


@pytest.mark.parametrize("verbosity", ["full", "compact", "minimal"])
def test_the_mark_follows_the_summary_before_content(verbosity):
    item = recall_result_item(_marked(content="body"), verbosity)

    keys = list(item)
    assert keys[:3] == ["memory_id", "summary", "also_current"]
    assert keys.index("also_current") < keys.index("content")
    assert item["also_current"] == EXPECTED


@pytest.mark.parametrize("verbosity", ["compact", "minimal"])
def test_a_cut_summary_keeps_summary_cut_first(verbosity):
    item = recall_result_item(_marked(summary="word " * 80), verbosity)

    assert list(item)[:4] == ["memory_id", "summary", "summary_cut", "also_current"]


@pytest.mark.parametrize("verbosity", ["full", "compact", "minimal"])
def test_an_unmarked_row_has_no_key(verbosity):
    assert "also_current" not in recall_result_item(_memory(), verbosity)


def test_the_hint_names_both_next_steps_within_its_budget():
    assert "edge_type='supersedes'" in ALSO_CURRENT_HINT
    assert "'related_to'" in ALSO_CURRENT_HINT
    assert len(ALSO_CURRENT_HINT) <= 300


def test_the_hint_says_which_version_to_keep_and_how_to_undo():
    # #3228: the source is the version that holds now; the dates decide, the
    # text when they are equal; deleting the edge brings the other one back.
    assert "source_id=<kept>" in ALSO_CURRENT_HINT
    assert "later observed_at, else created_at" in ALSO_CURRENT_HINT
    assert "equal: the text decides" in ALSO_CURRENT_HINT
    assert "delete_edge undoes it" in ALSO_CURRENT_HINT
    assert "own_date" in ALSO_CURRENT_HINT


def test_a_minimal_row_carries_its_own_date_to_compare():
    # A minimal row drops created_at; without observed_at it would have no
    # date of its own to hold against also_current.dates.
    item = recall_result_item(_marked(), "minimal")

    assert "created_at" not in item
    assert "observed_at" not in item
    assert item["also_current"]["own_date"] == "2026-08-01T09:30:00Z"


def test_own_date_is_left_out_when_unset():
    item = recall_result_item(_memory(also_current=AlsoCurrent(memory_ids=[OTHER])), "minimal")

    assert list(item["also_current"]) == ["memory_ids", "hint"]


@pytest.mark.parametrize("verbosity", ["full", "compact", "minimal"])
def test_the_dates_follow_the_ids_in_their_order(verbosity):
    # #3228: each other version's observed_at (else created_at), so the
    # client compares without another read; memory_ids is unchanged.
    also = AlsoCurrent(
        memory_ids=[OTHER, UUID(int=98)], dates=["2026-12-16", "2026-08-01T09:30:00Z"]
    )
    item = recall_result_item(_memory(also_current=also), verbosity)

    assert item["also_current"] == {
        "memory_ids": [str(OTHER), str(UUID(int=98))],
        "dates": ["2026-12-16", "2026-08-01T09:30:00Z"],
        "hint": ALSO_CURRENT_HINT,
    }
    assert list(item["also_current"]) == ["memory_ids", "dates", "hint"]


def test_rest_and_explore_bodies_leave_the_key_out_when_unset():
    # REST recall serializes with exclude_none; explore without it.
    assert "also_current" not in _memory().model_dump(mode="json")
    assert "also_current" not in _memory().model_dump(mode="json", exclude_none=True)
    assert _marked().model_dump(mode="json")["also_current"] == EXPECTED


@pytest.mark.parametrize("verbosity", ["compact", "minimal"])
@pytest.mark.parametrize("budget", [2_000, 3_000])
def test_marked_rows_still_fit_a_small_budget(verbosity, budget):
    rows = [
        _memory(
            i,
            summary="s " * 200,
            content="x" * 1_500,
            also_current=AlsoCurrent(memory_ids=[UUID(int=100 + j) for j in range(5)]),
        )
        for i in range(1, 6)
    ]
    reply = mcp_memory._recall_reply(_heavy_shell(rows), _context(), verbosity, budget)

    assert len(_dumps(reply)) <= budget
    assert reply["results"]
    assert reply["results"][0]["also_current"]["memory_ids"][0] == str(UUID(int=100))


def test_the_envelope_carries_it():
    envelope = mcp_memory._recall_envelope(
        RecallResponse(results=[_marked(), _memory(2)]), _context(), "compact"
    )

    assert envelope["results"][0]["also_current"] == EXPECTED
    assert "also_current" not in envelope["results"][1]


# --------------------------------------------------------------------------
# The guide describes the mark and the calls that answer it
# --------------------------------------------------------------------------


def _flat(text: str) -> str:
    return " ".join(text.split())


def test_the_guide_explains_the_mark_and_its_next_steps():
    from mcp_server.tools.guide import GUIDE_TOPICS

    reading = _flat(GUIDE_TOPICS["recall.reading-results"])
    assert "also_current {memory_ids, dates, own_date, hint}" in reading
    assert "own_date: this row's, read the same way" in reading
    # #3228: which one to keep, and the undo that was checked on Postgres
    # (test_deleting_a_wrong_edge_brings_both_versions_and_the_mark_back).
    assert (
        "The right one holds now: usually the later observed_at (else created_at), own_date against dates"
        in reading
    )
    assert "on equal dates the text decides" in reading
    assert 'describe_tools(["delete_edge"]) has its schema) brings both back, marked' in reading
    assert "edge_type='supersedes'" in reading
    assert "create_edge(edge_type='related_to') between them" in reading
    assert "the order is not affected" in reading
    # It sits between superseded_by and folded.
    assert reading.index("• superseded_by") < reading.index("• also_current")
    assert reading.index("• also_current") < reading.index("• folded")


def test_the_guide_lists_the_key_in_every_shape_and_its_absence_rule():
    from mcp_server.tools.guide import GUIDE_TOPICS

    returns = _flat(GUIDE_TOPICS["recall.returns"])
    assert returns.count("summary_cut?, also_current?, content?") == 2  # compact, minimal
    assert "summary, also_current?, content?" in returns  # full
    assert "also_current unless another memory you may see" in returns


def test_the_guide_states_the_non_repetition_rule_everywhere():
    """#3234: an id the row already names elsewhere is not in also_current, so
    the mark's absence is no proof of a single current version."""
    from mcp_server.tools.guide import GUIDE_TOPICS

    named = "supersede_candidate, target_superseded_by, contradicts or folded"
    reading = _flat(GUIDE_TOPICS["recall.reading-results"])
    also = reading[reading.index("• also_current") : reading.index("• folded")]
    assert f"An id the row already names in {named} is not repeated here" in also
    assert "a row without also_current can still have another current version" in also
    returns = _flat(GUIDE_TOPICS["recall.returns"])
    assert f"and the row does not already name it in {named};" in returns


def test_the_guide_says_how_a_folded_version_retires():
    from mcp_server.tools.guide import GUIDE_TOPICS

    reading = _flat(GUIDE_TOPICS["recall.reading-results"])
    folded = reading[reading.index("• folded") : reading.index("• explore_hints")]
    assert "Folding writes no link: a folded version is not superseded" in folded
    assert "Accepting the row's supersede_candidate retires the version it names" in folded
    assert (
        "create_edge(source_id=<this row>, target_id=<folded id>, edge_type='supersedes') "
        "retires any one" in folded
    )
    assert "include_superseded=true shows every version as a row with its own marks" in folded


def test_the_guide_explains_equal_scores_and_target_superseded_by():
    from mcp_server.tools.guide import GUIDE_TOPICS

    reading = _flat(GUIDE_TOPICS["recall.reading-results"])
    score = reading[reading.index("• score") : reading.index("• updated_at")]
    assert "Equal scores are common under rank fusion" in score
    assert "say nothing about which row is current: compare dates as below" in score
    assert "is compared with the row that id names, not with the candidate" in score
    assert "it can be the older or the newer of the two" in score
    assert "is the older wording" not in score


def test_the_guide_says_a_declared_edge_replaces_an_automatic_one():
    from mcp_server.tools.guide import GUIDE_TOPICS

    existing = _flat(GUIDE_TOPICS["create_edge.existing"])
    assert "stays 'semantic'" not in existing
    assert "it becomes origin 'declared'" in existing
    types = _flat(GUIDE_TOPICS["create_edge.types"])
    assert "between two memories marked also_current it says both are right" in types
