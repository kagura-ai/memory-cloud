"""Guide and description text a client otherwise has to guess (#3211).

A manual test with several AI clients found four gaps: a ``supersedes`` that
dropped a part of the old fact still true, relative dates in another language,
a ``score`` that does not explain the order, and ``list_contexts`` counts that
read as the number of matches.
"""

from __future__ import annotations

from mcp_server.tools._definitions import get_tool_definitions
from mcp_server.tools.guide import GUIDE_INDEX, GUIDE_TOPICS


def _tool(name: str) -> dict:
    return next(tool for tool in get_tool_definitions() if tool["name"] == name)


def test_supersedes_parameter_asks_to_restate_what_still_holds():
    text = _tool("remember")["inputSchema"]["properties"]["supersedes"]["description"]
    assert "restate here all that still holds" in text
    # The rules it carried before stay.
    assert "not deleted" in text and "deleting the edge restores it" in text


def test_supersedes_guide_asks_for_the_whole_new_statement():
    topic = GUIDE_TOPICS["remember.supersedes"]
    assert "must restate every part of the old one that still holds" in topic
    assert "not just the changed part" in topic
    assert "remember.supersedes" in GUIDE_INDEX["remember"]


def test_remember_description_says_english_japanese_and_the_pair_for_any_other_phrase():
    description = _tool("remember")["description"]
    assert "the server resolves listed English/Japanese ones from observed_at" in description
    assert (
        "into event_start/event_end (else event_unresolved); for any other phrase pass them too."
        in (description)
    )


def test_recall_guide_says_score_is_before_the_rerank_and_the_order_is_the_answer():
    topic = GUIDE_TOPICS["recall.reading-results"]
    assert "• score — the relevance before the re-rank by feedback and use" in topic
    assert "the order can differ from the scores" in topic
    assert "The order is the answer" in topic


def test_recall_guide_breaks_a_date_tie_by_the_later_created_at():
    topic = GUIDE_TOPICS["recall.reading-results"]
    assert "for equal dates the later created_at wins" in topic


def test_list_contexts_returns_and_guide_name_matched():
    description = _tool("list_contexts")["description"]
    assert "total (page), count (all visible), matched? (filter matches)" in description
    topic = GUIDE_TOPICS["list_contexts.usage"]
    assert "matched = the contexts name_contains matches, across every page" in topic
    assert "(absent without a filter)" in topic
    assert "total = contexts in this response, this page only" in topic


def test_the_guide_says_an_already_current_memory_ignores_its_suggestion():
    """#3210: the carrier heads the chain; nothing to compare it with."""
    for name in ("recall.reading-results", "reference.returns"):
        topic = GUIDE_TOPICS[name]
        assert "already_current?" in topic, name
        assert "already_current: true" in topic, name
    assert (
        "it is the current version, so ignore the suggestion or dismiss it"
        in (GUIDE_TOPICS["recall.reading-results"])
    )


def test_remember_guide_names_the_content_long_lint_and_the_indexed_length():
    """#3306: the number in the guide is the indexer's own."""
    from config.constants import CONTENT_KEYWORD_INDEX_CHARS

    assert "content_long" in GUIDE_TOPICS["remember.returns"]
    layers = GUIDE_TOPICS["remember.layers"]
    assert f"first {CONTENT_KEYWORD_INDEX_CHARS:,} characters of content" in layers
    assert "content_long" in layers
