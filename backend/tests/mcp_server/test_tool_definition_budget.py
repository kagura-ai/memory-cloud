"""Size budgets and a structural snapshot for the MCP tool definitions (#1602).

``tools/list`` is paid for by every client on every session, and most of it is
prose: tool descriptions and parameter descriptions. #1602 trimmed that prose to
what an agent needs to call a tool correctly and moved tutorials to
``docs/mcp-tools.md`` and the plugin's ``guide`` skill. Two guards keep it that
way:

* **Budgets** — sizes are measured the way an agent reads a definition: compact
  JSON, UTF-8 (``ensure_ascii=False``). Each budget has a ceiling and a floor:
  a definition may not grow past its ceiling, and a ceiling may not sit more
  than ``MAX_SLACK`` above the measured size, so the constants have to follow
  the text down instead of drifting into a number nobody checks.
* **Skeleton** — trimming is a text-only change. Every definition with its
  ``description`` strings removed must equal the committed snapshot, which was
  generated from the registry *before* any text was touched. Names, types,
  ``required``, enums, bounds, ``additionalProperties`` and ``readOnly`` flags
  are therefore pinned, in order. The ``title`` and ``annotations`` of #1683
  are left out too: they come from one table, ``TOOL_ANNOTATIONS``, which
  ``test_tool_annotations`` pins.

A deliberate schema change (a new tool or parameter) regenerates the snapshot::

    UPDATE_TOOL_SKELETON=1 pytest tests/mcp_server/test_tool_definition_budget.py

and the diff of ``fixtures/tool_schema_skeleton.json`` is reviewed like code.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import pytest

from mcp_server.tools import get_tool_definitions
from mcp_server.tools._profiles import CORE_TOOLS, WRITE_TOOLS

SKELETON_PATH = Path(__file__).parent / "fixtures" / "tool_schema_skeleton.json"

# Ceilings, in characters of compact UTF-8 JSON. Measured after the trim: full
# list 81,834 (was 110,608), core list 28,254 (was 44,513), recall 6,362 (was
# 11,298), remember 5,904 (was 10,361).
#
# The full list was aimed at 78,000 and stops at 81,834: what is left is the
# schema skeleton (21,391), the "Returns:" contracts, one line of meaning per
# parameter and the rules an agent must not lose (SECURITY, supersedes, trust
# tier, error codes). Going lower means cutting those, not prose.
#
# #1683 added a title and the four standard annotations to every definition,
# about 160 characters each, and #1685 added reference()'s selection and
# paging parameters: full list 95,445, core list 31,932, recall 6,503,
# remember 6,092.
#
# #1721 reworded delivery_mode and feedback to user-directed text: full list
# 95,522, core list 31,954, recall 6,479, remember 6,143. Every ceiling still
# sits within MAX_SLACK of its measure, so none moved.
#
# #1743 bounded the remaining unbounded tool results: new paging and budget
# parameters (limit / cursor / max_chars / include_details on eleven tools)
# and one line per tool naming the truncation flags. Schema, not prose: full
# list 99,472, core list 33,113, recall 6,782, remember 6,176.
#
# #1749 named the side effect of recall, secret_put and update_context's
# resource_id in one sentence each: full list 99,686, core list 33,186, recall
# 6,855. Every ceiling still holds, so none moved.
#
# #1850 moved the manual out of the core descriptions into the ``guide`` tool
# (3-5 lines each, Returns keys only, one-line parameters): full list 91,334,
# core list 24,646 (13 tools incl. guide), recall 3,722, remember 3,687.
#
# #1849 added describe_tools (core 25,884) and #1852 list + changes_since: full list
# 96,664, core list 29,976 (16 tools).
# #2043 list_revisions and #2044 rollback_session joined, and each trimmed the
# reference / changes_since text it added so the core list stays at its
# ceiling: full list 109,336, core list 41,499.
# #2117 moved detail out of the longest core descriptions (update_memory,
# reference, changes_since, list, remember_batch, bootstrap, explore) into their guide
# topics and wrote the context envelope as context_{...}: full list 106,284,
# core list 38,447 — about 3,050 of headroom under an unchanged ceiling.
# #2126 added bootstrap's format parameter and one line on the index rows
# (bootstrap 1,987, +449): full list 106,699, core list 38,946 — 2,554 of
# headroom under an unchanged ceiling.
# #3095 added update_search_config's user_fact_mark (paid in part by its
# content_chunks_enabled text): full list 110,321.
# #3216 added restore_memory (one memory back after forget) and named it in forget's
# text: full list 111,506.
# #3245 (PR 3 and 4) named the lane and bundle actions in get_sleep_report and
# rollback_sleep_run: full list 111,939. #3245 PR 5 added lane_questions (1,266,
# non-core: the core, write, Google and Microsoft lists do not change) and named
# lane_ask and its three counters in rollback_sleep_run: full list 113,314
# (+1,375). The ceiling rises by 1,400, over a need of 1,314 above the old one.
# #3344 added list_measurement_metrics and list_measurements (non-core: the core,
# write, Google and Microsoft lists do not change): full list 115,616 (+2,302).
# #3345 added remember's observations / idempotency_key (+458) and the tag filter and
# memory_id of the two measurement lists: full list 116,806.
# #3346 added source_ref to the two measurement lists and to list's filters and Returns
# line (core list 42,087, under its unchanged ceiling): full list 117,031.
# #3345 named the observations in merge_contexts' text and Returns line (non-core):
# full list 117,068, under its unchanged ceiling.
# #3368 named list_contexts in bootstrap's text, paid for inside that description:
# full list 117,083, core list 42,102; no ceiling moved.
# The two measurement lists took tag_groups (non-core): full list 117,376 (+293).
# The filters of recall and list name it too, paid for in part by list's "(ISO 8601)":
# full list 117,393, the core list under its unchanged ceiling.
FULL_LIST_BUDGET = 117_400  # was 117,100 (#3346), 116,900 (#3345), 115,700 (#3344)
# #1973 added create_context / update_context / delete_context: core list 39,575.
# #2353 added create_edge (1,398) and moved Returns detail of reference, remember
# and bootstrap into the guide: core list 41,331 under an unchanged ceiling.
# #2313 owner guidance plus create_edge trim: core list 41,381 (119 chars spare).
# #2470 took explore out of core: core list 39,751, and the ceiling came down with it
# so that the room it freed does not pay for the next tool.
# #2585 added update_memory's add_tags / remove_tags / details_patch and paid for
# them by trimming update_memory's own text (the semantics live in the guide topic
# update_memory.modes): core list 39,840 under an unchanged ceiling.
# #3013 (remember's user-conversation line), #3015 (what recall's order='date'
# returns) and #3014 (user_facts? in recall's Returns line): core list 40,268.
# #3020 (what superseded_by means, paid for by tightening recall's order='date' text;
# changes_since reworded): core list 40,291 under an unchanged ceiling.
# #3091 (update_context's store_turns / store_turns_ack, include_turns on
# changes_since and bootstrap, store_turns in get_context_info's Returns line), paid
# for by dropping the repeated maxLength notes and list_tags' examples: core list 40,275.
# #3104 removed store_turns_ack (turning store_turns on is web-only) and shortened
# store_turns' text: the core list shrinks under an unchanged ceiling.
# #3149 added recall's semantic_weight / bm25_weight (two parameters, 0-1 bounds,
# one line of meaning; owner decision to take them on MCP recall): core list 40,407.
# #3216 added restore_memory to core so a client that just ran forget can call it
# (owner decision on the raise): core list 41,476.
# #3345 added remember's observations / idempotency_key: core list 42,078.
CORE_LIST_BUDGET = 42_150  # (#3345) was 41,500 (#3216), 40,500 (#3149); 22 core tools
# #3107: the ``write`` profile (remember, remember_batch, update_memory, forget),
# measured 12,199. Pinned so that the four tools a write-only agent pays for do
# not grow unnoticed.
# #3345 (remember's two parameters): 12,779.
WRITE_LIST_BUDGET = 12_850  # (#3345) was 12,400 (#3107); 4 write tools
# #2755 named the event fields in recall's Returns line (+49) and added the
# within-row date rule (+141, already tightened); the rest of the text is pinned
# or carries meaning, so recall is 4,174 and the core list stays under its
# unchanged ceiling.
# #3015 spelled out what order='date' returns (+191) and #3014 named user_facts?
# in the Returns line: recall is 4,364.
# #3020 named what superseded_by means (paid for by a tighter order='date' sentence
# and order parameter): recall is 4,398 under its unchanged ceiling.
# #3149 added semantic_weight / bm25_weight (+222, schema bounds and one short
# line; the Returns line does not name hybrid_weights?): recall is 4,620.
# #3155 added verbosity='minimal' (one enum value and one Returns clause naming
# what it drops; max_chars' minimum 10000 -> 2000). The rest of the text is pinned
# by the tests below, so the ceiling moved by what it costs: recall is 4,712 and
# the core list 40,499, under its unchanged ceiling.
RECALL_BUDGET = 4_720  # (#3155) was 4,650 (#3149), 4,400 (#3015, #3014), 4,200 (#2755)
# #3013 added the user-conversation line (+198): remember is 4,938.
# #3345 added observations (an array of objects: most of it schema) and
# idempotency_key, one line of text each; the contract is guide(["remember"]):
# remember is 5,458.
REMEMBER_BUDGET = 5_500  # (#3345) was 5,000 (#3013), 4,800 (#1853)
PER_TOOL_BUDGET = 5_500  # (#3345) the largest definition (remember)

# A ceiling more than this far above the measured size is a stale constant.
MAX_SLACK = 0.15

# The ``core`` profile (#1601); ``test_tool_profiles`` pins its membership and
# its size on the wire (``json.dumps``), this file its size as an agent reads it.
CORE_TOOL_NAMES = frozenset(CORE_TOOLS)


def _size(obj: Any) -> int:
    """Characters of ``obj`` as compact UTF-8 JSON."""
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def _tool(name: str) -> dict:
    return next(tool for tool in get_tool_definitions() if tool["name"] == name)


def _strip_descriptions(node: Any) -> Any:
    """Copy ``node`` without its ``description`` *strings*.

    A JSON Schema annotation is ``"description": "<text>"``. A parameter that is
    itself named ``description`` (``create_context`` has one) maps to a schema
    object, not a string, so it stays in the skeleton.
    """
    if isinstance(node, dict):
        return {
            key: _strip_descriptions(value)
            for key, value in node.items()
            if not (key == "description" and isinstance(value, str))
        }
    if isinstance(node, list):
        return [_strip_descriptions(item) for item in node]
    return node


# Attached at the exit from ``TOOL_ANNOTATIONS`` and pinned by
# ``test_tool_annotations``; a copy here would be a second place to update.
_NOT_IN_SKELETON = frozenset({"title", "annotations"})


def _skeleton() -> list[dict]:
    return [
        _strip_descriptions(
            {key: value for key, value in tool.items() if key not in _NOT_IN_SKELETON}
        )
        for tool in get_tool_definitions()
    ]


def _assert_within(size: int, budget: int, what: str) -> None:
    assert size <= budget, (
        f"{what} is {size} characters (budget {budget}). Trim the text, or move a "
        "tutorial to docs/mcp-tools.md — do not just raise the budget."
    )
    floor = int(budget * (1 - MAX_SLACK))
    assert size >= floor, (
        f"{what} is {size} characters, more than {MAX_SLACK:.0%} under its budget of "
        f"{budget}. Lower the budget so it keeps guarding the size."
    )


# --------------------------------------------------------------------- budgets


def test_full_list_stays_within_its_budget():
    _assert_within(_size(get_tool_definitions()), FULL_LIST_BUDGET, "the full tools/list")


def test_core_list_stays_within_its_budget():
    core = [tool for tool in get_tool_definitions() if tool["name"] in CORE_TOOL_NAMES]
    assert {tool["name"] for tool in core} == CORE_TOOL_NAMES
    _assert_within(_size(core), CORE_LIST_BUDGET, "the core tools/list")


def test_write_list_stays_within_its_budget():
    write = [tool for tool in get_tool_definitions() if tool["name"] in WRITE_TOOLS]
    assert {tool["name"] for tool in write} == set(WRITE_TOOLS)
    _assert_within(_size(write), WRITE_LIST_BUDGET, "the write tools/list")


@pytest.mark.parametrize(
    ("name", "budget"),
    [("recall", RECALL_BUDGET), ("remember", REMEMBER_BUDGET)],
)
def test_the_two_largest_tools_stay_within_their_budgets(name, budget):
    _assert_within(_size(_tool(name)), budget, f"the {name} definition")


def test_no_single_tool_exceeds_the_per_tool_budget():
    sizes = {tool["name"]: _size(tool) for tool in get_tool_definitions()}
    over = {name: size for name, size in sizes.items() if size > PER_TOOL_BUDGET}
    assert over == {}, f"tools over {PER_TOOL_BUDGET} characters: {over}"
    largest = max(sizes, key=lambda name: sizes[name])
    _assert_within(sizes[largest], PER_TOOL_BUDGET, f"the largest definition ({largest})")


# -------------------------------------------------------------------- skeleton


def test_schema_structure_matches_the_committed_skeleton():
    """Descriptions may change; nothing else in a definition may.

    Compared as serialized text so key order counts too — a client sees
    parameters in the order the registry lists them.
    """
    current = json.dumps(_skeleton(), ensure_ascii=False, indent=2) + "\n"
    if os.environ.get("UPDATE_TOOL_SKELETON") == "1":
        SKELETON_PATH.parent.mkdir(parents=True, exist_ok=True)
        SKELETON_PATH.write_text(current, encoding="utf-8")
    committed = SKELETON_PATH.read_text(encoding="utf-8")
    if current != committed:
        expected = {tool["name"]: tool for tool in json.loads(committed)}
        actual = {tool["name"]: tool for tool in _skeleton()}
        changed = sorted(
            name
            for name in expected.keys() | actual.keys()
            if expected.get(name) != actual.get(name)
        )
        order = "" if changed else " (same content, different order)"
        pytest.fail(
            f"tool definitions changed structurally: {changed}{order}. If that is "
            "intended, regenerate the snapshot (see this module's docstring)."
        )


def test_every_tool_and_parameter_still_has_a_description():
    """The skeleton test ignores description text, so an emptied one needs its own guard."""

    def undescribed(schema: dict, path: str) -> list[str]:
        missing = []
        for param, spec in (schema.get("properties") or {}).items():
            where = f"{path}.{param}"
            if not (isinstance(spec.get("description"), str) and spec["description"].strip()):
                missing.append(where)
        return missing

    missing = []
    for tool in get_tool_definitions():
        if not tool.get("description", "").strip():
            missing.append(tool["name"])
        missing += undescribed(tool.get("inputSchema", {}), tool["name"])
    assert missing == [], f"definitions without a description: {missing}"


# ------------------------------------------------------------------- keep-list


def _all_text(name: str) -> str:
    """A tool's description plus every top-level parameter description."""
    tool = _tool(name)
    props = tool.get("inputSchema", {}).get("properties", {})
    return "\n".join([tool["description"], *(p.get("description", "") for p in props.values())])


@pytest.mark.parametrize("name", ["remember", "update_memory"])
def test_write_tools_keep_the_security_rule_and_the_location_exception(name):
    text = _all_text(name)
    assert "SECURITY" in text
    for term in ("secrets", "PII", "redact"):
        assert term in text, f"{name}: SECURITY rule lost {term!r}"
    assert "details.location" in text and "never in context" in text


def test_recall_keeps_the_signals_an_agent_acts_on():
    text = _all_text("recall")
    for term in (
        "trust_tier='trusted'",
        "degraded",
        "high|moderate|low|none",
        "external source",
        "dismiss_supersede_candidate",
        "accept_supersede_candidate",  # #2308
        "absent, never null",
    ):
        assert term in text, f"recall lost {term!r}"


def test_tool_selection_guidance_names_the_neighbours():
    recall = _tool("recall")["description"]
    for neighbour in ("reference(", "load_pinned(", "recall_upcoming("):
        assert neighbour in recall
    # #2470: explore is opt-in, so recall no longer sends a core client to it.
    assert "explore(" not in recall
    assert "update_memory" in _tool("remember")["description"]
    assert "remember" in _tool("update_memory")["description"]


@pytest.mark.parametrize(
    "rule",
    [
        "read every result, not only the top ones",
        "recall once more per kind found",
        "`list` with a tag or type filter naming the set",
        "answer with all of them",
        'filters={"event_after": ..., "event_before": ...}',
        "the event's own days, event_start/event_end",
        "rows without one: `observed_after`/`observed_before` around it with a margin",
        "`observed_at` = the date a fact was stated",
        "nothing matches: recall again without the filter",
        "recall again on concrete entities and category words (brand, sponsor, shop, friend)",
        '`search_mode="keyword"` for surfaced names',
        "answer with the best-supported inference, name the memory",
        "mark it as an inference",
        "decline only at `confidence.level` `none`/`low`",
        # The plain "not recorded" case: a second search by the subject first.
        "Not recorded: first recall again with the subject's name and the fact's key noun",
        "`list` with a tag naming the subject",
        "a row that states it answers — name it",
        'A general statement beats single instances for "how often"',
    ],
)
def test_recall_description_carries_answering_rules(rule):
    assert rule in _tool("recall")["description"]


@pytest.mark.parametrize(
    "rule",
    [
        "start summaries with the subject's name",
        "record both people and direction",
        "attribute facts to their speaker",
        "check subjects against speaker labels",
    ],
)
def test_remember_description_carries_speaker_attribution(rule):
    assert rule in _tool("remember")["description"]


# ID parameters that told the agent not to invent a UUID before the trim. The
# example UUID went; the warning stays — a fabricated ID is a wasted call on a
# read and the wrong thing to guess at on a write.
ANTI_FABRICATION_PARAMS = [
    ("remember", "context_id"),
    ("update_memory", "memory_id"),
    ("update_memory", "context_id"),
    ("recall", "context_id"),
    ("reference", "memory_id"),
    ("reference", "context_id"),
    ("recall_upcoming", "context_id"),
    ("recall_nearby", "context_id"),
    ("load_pinned", "context_id"),
    ("load_guardrails", "context_id"),
    ("forget", "memory_id"),
    ("forget", "context_id"),
    ("explore", "memory_id"),
    ("explore", "context_id"),
    ("get_context_info", "context_id"),
    ("update_context", "context_id"),
    ("delete_context", "context_id"),
    ("update_search_config", "context_id"),
]


@pytest.mark.parametrize(("name", "param"), ANTI_FABRICATION_PARAMS)
def test_id_parameters_keep_the_anti_fabrication_warning(name, param):
    description = _tool(name)["inputSchema"]["properties"][param]["description"]
    assert "Do NOT guess or fabricate" in description, f"{name}.{param} lost the warning"


def test_descriptions_carry_no_issue_numbers():
    """Provenance belongs in commits and docs; an agent cannot resolve ``#1208``."""
    offenders = []
    for tool in get_tool_definitions():
        text = json.dumps(tool, ensure_ascii=False)
        offenders += [f"{tool['name']}: {hit}" for hit in re.findall(r"(?:Issue )?#\d{2,}", text)]
    assert offenders == []
