"""``?profile=muse`` is an alias of the ``google`` view (#3335).

A Muse connector's review reads the hints of the search tool and asks for
``readOnlyHint: true``, ``destructiveHint: false``, ``idempotentHint: true``
and ``openWorldHint: false``. On the default view those would be untrue:
``recall`` reweights and prunes its own edges and promotes memories. The
``google`` view (#2773) already serves a ``recall`` that makes no learning
writes, with exactly those hints, so ``muse`` is that view under a third name
(like ``microsoft``, #2778). These tests hold the alias to the places that read
the google view; ``test_google_profile`` pins the view itself.
"""

from __future__ import annotations

import contextlib
from uuid import uuid4

import pytest

from mcp_server.tools._annotations import TOOL_ANNOTATIONS
from mcp_server.tools._google_profile import GOOGLE_INSTRUCTIONS_BASE
from mcp_server.tools._helpers import _mcp_tool_view_query
from mcp_server.tools._profiles import (
    GOOGLE_TOOLS,
    GOOGLE_VIEW_PROFILES,
    MUSE_PROFILE,
    PROFILES,
    is_google_view,
    not_listed_reason,
    select_tool_definitions,
)
from tests.mcp_server.test_google_profile import (  # noqa: F401 - fixtures
    _instructions,
    _recall_kwargs,
    digest,
)
from tests.mcp_server.test_transport_tool_profiles import _legacy, _stateless

MUSE = b"profile=muse"


@contextlib.contextmanager
def _view(query: bytes):
    token = _mcp_tool_view_query.set(query)
    try:
        yield
    finally:
        _mcp_tool_view_query.reset(token)


def test_muse_is_a_profile_with_the_google_tools():
    assert MUSE_PROFILE == "muse"
    assert PROFILES["muse"] == PROFILES["google"] == GOOGLE_TOOLS
    assert GOOGLE_VIEW_PROFILES == {"google", "microsoft", "muse"}


@pytest.mark.parametrize(
    "suffix",
    [b"", b"&add_tools=explore", b"&add_tools=describe_tools,guide", b"&context=abc"],
)
def test_the_muse_list_is_the_google_list(suffix):
    assert select_tool_definitions(MUSE + suffix) == select_tool_definitions(
        b"profile=google" + suffix
    )


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (b"profile=muse", True),
        (b"profile=%20muse%20&context=x", True),
        ("profile=muse", True),
        (b"profile=Muse", False),
        (b"tools=recall&profile=muse", False),
        (b"profile=core&profile=muse", False),  # the first value wins
    ],
)
def test_the_muse_url_is_the_google_view(query, expected):
    assert is_google_view(query) is expected


def test_recall_declares_the_four_read_only_hints():
    recall = {t["name"]: t["annotations"] for t in select_tool_definitions(MUSE)}["recall"]
    assert recall["readOnlyHint"] is True
    assert recall["destructiveHint"] is False
    assert recall["idempotentHint"] is True
    assert recall["openWorldHint"] is False


def test_the_default_view_keeps_recall_s_write_hints():
    """The hints follow what the call does: only the view without learning is read-only."""
    for query in (b"", b"profile=core", b"profile=full"):
        recall = {t["name"]: t["annotations"] for t in select_tool_definitions(query)}["recall"]
        assert recall == TOOL_ANNOTATIONS["recall"], query
    assert TOOL_ANNOTATIONS["recall"]["readOnlyHint"] is False
    assert TOOL_ANNOTATIONS["recall"]["destructiveHint"] is True


def test_every_other_tool_keeps_its_own_hints():
    for tool in select_tool_definitions(MUSE):
        if tool["name"] != "recall":
            assert tool["annotations"] == TOOL_ANNOTATIONS[tool["name"]], tool["name"]


@pytest.mark.asyncio
async def test_muse_recall_asks_the_service_for_no_learning(monkeypatch):
    from mcp_server.tools.memory import handle_recall

    seen = _recall_kwargs(monkeypatch)
    with _view(MUSE), contextlib.suppress(RuntimeError):  # the fake stops the call
        await handle_recall({"query": "q", "context_id": str(uuid4())}, "u", uuid4())
    assert seen["learning"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("drive", [_legacy, _stateless], ids=["session", "stateless"])
async def test_both_transports_serve_the_google_list(drive):
    muse, google = await drive(MUSE), await drive(b"profile=google")
    assert muse.status == google.status == 200
    assert muse.body["result"]["tools"] == google.body["result"]["tools"]


@pytest.mark.asyncio
async def test_the_instructions_are_the_google_instructions(digest):  # noqa: F811
    assert await _instructions(MUSE) == (GOOGLE_INSTRUCTIONS_BASE, False)
    assert digest.digest_reads == 0


def test_a_hidden_tool_reason_is_the_google_reason():
    assert not_listed_reason("explore", MUSE) == not_listed_reason("explore", b"profile=google")
