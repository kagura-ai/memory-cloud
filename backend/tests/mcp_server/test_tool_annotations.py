"""Every MCP tool carries a title and accurate standard annotations (#1683).

The classification rule lives in ``mcp_server.tools._annotations``'s docstring.
Here: the metadata contract every definition must meet, a table that covers
exactly the registry, the classifications a reviewer would question (deletes,
overwrites, argument-controlled branches, ``recall``'s learning writes), and
that tool profiles keep the metadata. The transport half — both ``tools/list``
paths — is in ``test_transport_tool_profiles``.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from mcp_server.tools import _annotations, get_tool_definitions
from mcp_server.tools._annotations import TOOL_ANNOTATIONS, annotate_tool_definitions
from mcp_server.tools._profiles import CORE_TOOLS, select_tool_definitions

HINTS = ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")

# The one sentence that says what a recall changes. A keyword-only or degraded
# recall runs no Hebbian learning (#1760), so the description, the guide topic
# and the docs all carry the qualifier (#1883).
RECALL_SIDE_EFFECT = (
    "Searches may also strengthen associations (not keyword-only or degraded recalls) "
    "and promote returned memories"
)
MCP_TOOLS_DOC = Path(__file__).resolve().parents[3] / "docs" / "mcp-tools.md"


def _by_name() -> dict[str, dict]:
    return {tool["name"]: tool for tool in get_tool_definitions()}


def _hints(name: str) -> dict:
    return _by_name()[name]["annotations"]


# -------------------------------------------------------------------- contract


def test_every_tool_has_a_title_and_all_four_hints():
    for tool in get_tool_definitions():
        name = tool["name"]
        title = tool.get("title")
        assert isinstance(title, str) and title.strip(), f"{name}: no title"
        annotations = tool.get("annotations")
        assert isinstance(annotations, dict), f"{name}: no annotations"
        assert set(annotations) == {"title", *HINTS}, f"{name}: {sorted(annotations)}"
        assert annotations["title"] == title, f"{name}: title and annotations.title differ"
        for hint in HINTS:
            assert isinstance(annotations[hint], bool), f"{name}.{hint} is not a boolean"


def test_names_are_unique_and_within_the_64_character_limit():
    names = [tool["name"] for tool in get_tool_definitions()]
    assert len(names) == len(set(names))
    assert max(len(name) for name in names) <= 64


def test_titles_are_unique():
    titles = [tool["title"] for tool in get_tool_definitions()]
    assert len(titles) == len(set(titles))


def test_the_table_covers_exactly_the_registry():
    """No stale entry for a removed tool, no missing entry for a new one.

    This is the gate for a new tool: at runtime a missing entry only logs.
    """
    assert set(TOOL_ANNOTATIONS) == {tool["name"] for tool in get_tool_definitions()}


def test_a_tool_without_an_entry_is_served_bare_and_logged(monkeypatch):
    """A missing entry must not take the server down: ``get_tool_definitions()``
    also runs when the tools package is imported, so a raise would fail every
    ``tools/call``. The tool goes out without metadata — the spec's conservative
    defaults — and without a legacy ``readOnly`` that would contradict them.
    """
    logger = MagicMock()
    monkeypatch.setattr(_annotations, "logger", logger)
    tools = [
        {"name": "no_such_tool", "inputSchema": {}, "readOnly": True},
        {"name": "forget", "inputSchema": {}},
    ]

    annotate_tool_definitions(tools)

    assert tools[0] == {"name": "no_such_tool", "inputSchema": {}}
    assert tools[1]["annotations"] == TOOL_ANNOTATIONS["forget"]
    logger.error.assert_called_once_with("mcp_tool_annotations_missing", tools=["no_such_tool"])


def test_hints_are_coherent():
    """A read-only tool is trivially non-destructive and idempotent."""
    for tool in get_tool_definitions():
        annotations = tool["annotations"]
        if annotations["readOnlyHint"]:
            assert annotations["destructiveHint"] is False, tool["name"]
            assert annotations["idempotentHint"] is True, tool["name"]


def test_legacy_read_only_mirrors_read_only_hint():
    """Kept for clients that read it; present (and true) exactly when readOnlyHint is."""
    for tool in get_tool_definitions():
        assert tool.get("readOnly", False) is tool["annotations"]["readOnlyHint"], tool["name"]


def test_each_call_returns_fresh_annotation_objects():
    first = get_tool_definitions()
    name = first[0]["name"]
    first[0]["annotations"]["readOnlyHint"] = "mutated"
    first[0]["title"] = "mutated"
    second = get_tool_definitions()
    assert isinstance(TOOL_ANNOTATIONS[name]["readOnlyHint"], bool)
    assert second[0]["annotations"] == TOOL_ANNOTATIONS[name]
    assert second[0]["title"] == TOOL_ANNOTATIONS[name]["title"]


# -------------------------------------------------------------------- semantics

# Named in the issue: every delete / revoke / rollback / merge, and the
# argument-controlled ingest_events delete / upsert.
ISSUE_DESTRUCTIVE = [
    "forget",
    "delete_edge",
    "delete_context",
    "merge_contexts",
    "rollback_sleep_run",
    "ingest_events",
    "delete_file",
    "delete_agent",
    "unbind_agent_context",
    "secret_revoke_grant",
]

# Overwrite an existing value (soft delete and overwrite are not additive).
OVERWRITES = [
    "update_memory",
    "create_edge",
    "update_edge",
    "update_context",
    "update_search_config",
    "set_state",
    "update_agent",
    "update_agent_binding",
    "secret_put",
]

# Destructive and not safe to repeat, often on a branch the arguments pick:
# forget(query=) deletes the next top-k, update_memory(external_id=) replaces
# the memory again, merge_contexts copies again, ingest_events appends events,
# set_state(ttl_seconds=) restarts the expiry, secret_put mints a version and
# revokes unlisted grants.
CONDITIONAL_NON_IDEMPOTENT = [
    "forget",
    "update_memory",
    "merge_contexts",
    "ingest_events",
    "set_state",
    "secret_put",
]

# Only add rows.
ADDITIVE = [
    "remember",
    "create_context",
    "setup_resource",
    "setup_connector",
    "analyze_context",
    "init_file_upload",
    "complete_file_upload",
    "feedback",
    "record_measurement",
    "register_agent",
    "bind_agent_context",
    "secret_register_pubkey",
]

CLEAR_READS = [
    "list_contexts",
    "get_context_info",
    "list_tags",
    "reference",
    "explore",
    "list_edges",
    "load_pinned",
    "load_guardrails",
    "recall_upcoming",
    "recall_nearby",
    "get_state",
    "recall_series",
    "list_measurement_metrics",
    "list_measurements",
    "get_usage",
    "list_files",
    "get_file_download_url",
    "list_my_bindings",
    "describe_binding",
    "secret_list",
]


@pytest.mark.parametrize("name", ISSUE_DESTRUCTIVE + OVERWRITES)
def test_deletes_and_overwrites_are_destructive(name):
    hints = _hints(name)
    assert hints["readOnlyHint"] is False
    assert hints["destructiveHint"] is True


@pytest.mark.parametrize("name", CONDITIONAL_NON_IDEMPOTENT)
def test_argument_controlled_branches_are_destructive_and_not_idempotent(name):
    hints = _hints(name)
    assert hints["destructiveHint"] is True
    assert hints["idempotentHint"] is False


@pytest.mark.parametrize("name", ADDITIVE)
def test_additive_writes_are_neither_read_only_nor_destructive(name):
    hints = _hints(name)
    assert hints["readOnlyHint"] is False
    assert hints["destructiveHint"] is False


@pytest.mark.parametrize("name", CLEAR_READS)
def test_clear_reads_are_read_only(name):
    assert _hints(name)["readOnlyHint"] is True


@pytest.mark.parametrize("name", ["recall", "get_agent_bootstrap"])
def test_recall_is_destructive_because_it_learns(name):
    """recall persists Hebbian graph updates and promotes working memories it
    returns (``MemoryService._recall_run_hebbian_learning`` /
    ``_recall_record_access``); both change later results, so it is not read-only.
    The learning pass also overwrites and removes existing edges
    (``HebbianLearner.apply_updates``): it rewrites the weight of a hebbian
    edge, a seed or a declared edge it touches (#3018: an edge Sleep or
    another producer owns keeps its values), deletes a hebbian edge or seed
    that decays below ``prune_threshold``, and evicts the weakest automatic
    edges past ``top_m_edges``. Under the same rule that makes ``create_edge`` destructive,
    so is recall; a repeat changes the weights again, so it is not idempotent.
    get_agent_bootstrap runs the same recall when given a query. The legacy
    ``readOnly`` flag used to say true for both.
    """
    hints = _hints(name)
    assert hints["readOnlyHint"] is False
    assert hints["destructiveHint"] is True
    assert hints["idempotentHint"] is False
    assert "readOnly" not in _by_name()[name]


@pytest.mark.parametrize(
    ("name", "param", "phrase"),
    [
        ("recall", None, RECALL_SIDE_EFFECT),
        ("secret_put", None, "not listed in grant_pubkey_ids are revoked"),
        (
            "update_context",
            "resource_id",
            "revokes every resource token of the old slug",
        ),
    ],
)
def test_destructive_descriptions_name_their_side_effect(name, param, phrase):
    """A destructiveHint says a change happens; the description must say which
    (#1749, Directory Policy 2.B)."""
    tool = _by_name()[name]
    assert tool["annotations"]["destructiveHint"] is True
    text = tool["inputSchema"]["properties"][param]["description"] if param else tool["description"]
    assert phrase in text


def test_recall_side_effect_wording_is_the_same_in_the_guide():
    from mcp_server.tools.guide import GUIDE_TOPICS

    assert RECALL_SIDE_EFFECT in GUIDE_TOPICS["recall.which-tool"]


@pytest.mark.skipif(not MCP_TOOLS_DOC.exists(), reason="docs/ is not shipped in the image")
def test_recall_side_effect_wording_is_the_same_in_the_docs():
    row = next(
        line
        for line in MCP_TOOLS_DOC.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `recall` |")
    )
    assert RECALL_SIDE_EFFECT in row


def test_an_audited_read_stays_read_only():
    """secret_get writes a tamper-evident audit entry and nothing else; audit
    logging does not count as modifying the environment."""
    assert _hints("secret_get")["readOnlyHint"] is True


def test_open_world_tools_reach_or_open_to_outside_parties():
    """setup_connector reads a chat platform; update_context can publish a context
    (is_public) or open it to outside writers (resource_id), and setup_resource
    creates a public context with a token for them (#2290)."""
    open_world = sorted(
        tool["name"] for tool in get_tool_definitions() if tool["annotations"]["openWorldHint"]
    )
    assert open_world == ["setup_connector", "setup_resource", "update_context"]


def test_update_context_resource_id_reads_as_inbound():
    """resource_id names Kagura's own ingestion endpoint, not an outbound call
    (#2279); the tool is open-world for is_public, not for this field (#2290)."""
    tool = _by_name()["update_context"]
    text = tool["inputSchema"]["properties"]["resource_id"]["description"]
    assert "Kagura's own ingestion API" in text
    assert "makes no outbound call" in text
    assert "external" not in text.lower()


# --------------------------------------------------------------------- profiles


@pytest.mark.parametrize(
    "query",
    [None, b"profile=full", b"profile=core", b"tools=forget,recall,secret_get,setup_connector"],
)
def test_profiles_keep_the_metadata(query):
    selected = select_tool_definitions(query)
    assert selected
    for tool in selected:
        assert tool["annotations"] == TOOL_ANNOTATIONS[tool["name"]], tool["name"]
        assert tool["title"] == TOOL_ANNOTATIONS[tool["name"]]["title"]


def test_the_core_profile_keeps_its_destructive_tool_marked():
    core = {tool["name"]: tool for tool in select_tool_definitions(b"profile=core")}
    assert set(core) == set(CORE_TOOLS)
    assert core["forget"]["annotations"]["destructiveHint"] is True
