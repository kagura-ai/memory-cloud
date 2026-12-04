"""The ``write`` tool profile and its server instructions (#3107).

``?profile=write`` lists the four tools an agent that only saves memories
calls. The instructions on that view name those four and no other tool (the
core how-to names ``list_contexts``, ``bootstrap``, ``recall`` and
``changes_since``, which the view does not list) and keep the sentences on
typing and writing what the user says about themself. The list itself and its
budgets are pinned in ``test_tool_profiles`` and ``test_tool_definition_budget``.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest

from mcp_server.tools import get_tool_definitions
from mcp_server.tools._profiles import WRITE_TOOLS, is_write_view
from mcp_server.transport import (
    SERVER_INSTRUCTIONS_BASE,
    USER_FACTS_TYPING,
    USER_FACTS_TYPING_SENTENCE,
    WRITE_INSTRUCTIONS_BASE,
    WRITE_INSTRUCTIONS_HOWTO,
    instructions_howto,
    write_default_context_instructions,
)
from tests.mcp_server.test_transport_tool_profiles import (
    DRIVERS,
    _legacy,
    _legacy_request,
    _listed,
    _modern_request,
)

REGISTRY = [tool["name"] for tool in get_tool_definitions()]
_NAME = re.compile(
    r"\b(" + "|".join(sorted(map(re.escape, REGISTRY), key=len, reverse=True)) + r")\b"
)
WRITE = b"profile=write"


def _tools_named(text: str) -> set[str]:
    return set(_NAME.findall(text))


# ------------------------------------------------------------------ the view


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (b"profile=write", True),
        ("profile=%20write", True),
        (b"profile=write&add_tools=guide", True),
        (b"profile=write&tools=remember", False),  # tools= wins over profile
        (b"profile=core", False),
        (b"", False),
        (None, False),
    ],
)
def test_the_write_view_is_profile_write_without_tools(query, expected):
    assert is_write_view(query) is expected


# --------------------------------------------------------------- instructions


def test_the_write_heads_name_only_the_listed_tools_and_fit_the_budget():
    for head in (WRITE_INSTRUCTIONS_HOWTO, write_default_context_instructions("n" * 200)):
        assert len(head) <= 240, head
        assert _tools_named(head) == set(WRITE_TOOLS), head
        text = f"{head} {USER_FACTS_TYPING}"
        assert len(text) <= 512
        assert _tools_named(text) <= set(WRITE_TOOLS), text
    assert WRITE_INSTRUCTIONS_BASE == f"{WRITE_INSTRUCTIONS_HOWTO} {USER_FACTS_TYPING}"
    assert "Default context: proj-alpha" in write_default_context_instructions("proj-alpha")
    assert write_default_context_instructions("\n\t") == WRITE_INSTRUCTIONS_HOWTO


def test_the_core_text_names_tools_the_write_view_does_not_list():
    """Why the view has its own head: the core one points at unlisted tools."""
    assert _tools_named(SERVER_INSTRUCTIONS_BASE) - set(WRITE_TOOLS) >= {
        "list_contexts",
        "bootstrap",
        "recall",
        "changes_since",
    }


@pytest.mark.parametrize(
    ("query", "howto_is_write"),
    [(WRITE, True), (b"profile=write&add_tools=recall", True), (b"tools=remember", False)],
)
def test_instructions_howto_follows_the_view(query, howto_is_write):
    assert (instructions_howto(query) == WRITE_INSTRUCTIONS_HOWTO) is howto_is_write


@pytest.fixture
def reads(monkeypatch):
    """Patch the two instruction reads; record whether the digest was read."""
    import mcp_server.transport as transport

    state = SimpleNamespace(digest_reads=0, name="proj-alpha")

    async def fake_digest(**_kwargs):
        state.digest_reads += 1
        return SimpleNamespace(
            entries=["x"], context_id=uuid4(), truncated=False, workspace_suspended=False
        )

    async def fake_name(**_kwargs):
        return state.name

    monkeypatch.setattr(transport, "_read_digest", fake_digest)
    monkeypatch.setattr(transport, "_read_default_context_name", fake_name)
    return state


async def _instructions(query: bytes) -> tuple[str, bool]:
    from mcp_server.transport import build_instructions

    return await build_instructions(
        user_id="user-1", query_string=query, key_workspace_id=None, era="stateless"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query", [b"profile=write&guardrails=off", b"profile=write&add_tools=guide&guardrails=off"]
)
async def test_the_write_view_gets_the_write_base_text(reads, query):
    assert await _instructions(query) == (WRITE_INSTRUCTIONS_BASE, True)
    assert reads.digest_reads == 0


@pytest.mark.asyncio
async def test_the_tools_form_keeps_the_core_text(reads):
    """``tools=`` is an exact allowlist, not the write view: the core head."""
    text, _ = await _instructions(
        b"tools=remember,remember_batch,update_memory,forget&guardrails=off"
    )
    assert text == SERVER_INSTRUCTIONS_BASE


@pytest.mark.asyncio
async def test_the_write_view_names_its_default_context(reads):
    text, private = await _instructions(
        b"profile=write&guardrails=off&context=" + str(uuid4()).encode()
    )
    expected = f"{write_default_context_instructions('proj-alpha')} {USER_FACTS_TYPING}"
    assert (text, private) == (expected, True)


@pytest.mark.asyncio
async def test_a_digest_on_the_write_view_is_built_on_the_write_head(reads):
    with patch("services.guardrail_digest.render_instructions", return_value="digest") as render:
        text, _ = await _instructions(b"profile=write&guardrails=" + str(uuid4()).encode())
    assert text == "digest"
    assert render.call_args.args[0] == WRITE_INSTRUCTIONS_BASE
    assert render.call_args.kwargs["head"] == WRITE_INSTRUCTIONS_HOWTO
    assert render.call_args.kwargs["tail"] == USER_FACTS_TYPING
    assert render.call_args.kwargs["short_tail"] == USER_FACTS_TYPING_SENTENCE
    assert render.call_args.kwargs["tool_names"] == frozenset(WRITE_TOOLS)
    assert reads.digest_reads == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("digest_enabled", [True, False])
async def test_the_rest_preview_of_a_write_url_uses_the_write_head(monkeypatch, digest_enabled):
    import services.guardrail_digest as digest_mod
    from api.routes.memory import guardrail_digest
    from config.settings import get_settings
    from services.guardrail_digest import DigestEntries, DigestEntry

    monkeypatch.setattr(get_settings(), "mcp_guardrail_digest_enabled", digest_enabled)
    ctx = uuid4()
    entries = DigestEntries(
        context_id=ctx,
        entries=[DigestEntry(str(uuid4()), "a rule", 0.8, True, "manual")],
        total_available=1,
        truncated=False,
        tool_triggered_version="0123456789abcdef",
    )
    monkeypatch.setattr(digest_mod, "fetch_entries", AsyncMock(return_value=entries))

    response = await guardrail_digest(
        user={"user_id": "u1"},
        db=AsyncMock(),
        context_id=str(ctx),
        target="instructions",
        profile="write",
        tools=None,
        add_tools=None,
    )

    body = response.body.decode()
    assert body.startswith(WRITE_INSTRUCTIONS_HOWTO)
    if digest_enabled:
        assert "a rule" in body
    else:
        assert body == WRITE_INSTRUCTIONS_BASE


# ---------------------------------------------------------- both transports


@DRIVERS
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("query", "listed"),
    [
        (WRITE, list(WRITE_TOOLS)),
        (b"profile=write&add_tools=guide", [*WRITE_TOOLS, "guide"]),
    ],
)
async def test_both_transports_list_the_write_profile(drive, query, listed):
    send = await drive(query)
    assert send.status == 200
    assert _listed(send) == listed


@DRIVERS
@pytest.mark.asyncio
async def test_both_transports_serve_the_write_instructions(reads, drive):
    request = _legacy_request if drive is _legacy else _modern_request
    send = await drive(b"profile=write&guardrails=off", request("server/discover"))
    assert send.body["result"]["instructions"] == WRITE_INSTRUCTIONS_BASE
