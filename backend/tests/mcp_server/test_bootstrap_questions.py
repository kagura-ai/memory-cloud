"""Sleep's questions in the ``bootstrap`` reply (#3245, job 2).

The handler runs with the database, the lanes and the services stubbed, as in
``test_bootstrap_notices`` (the read and the claim run on Postgres in
``tests/integration/test_3245_lane_questions_db.py``). Pinned here:

- the gate is a positive allow: the deployment switch, the person's own
  credential (the notices' per-request half, and not a delegated key), no
  google/microsoft view, no agent scope, no connector key, no ``operator:`` /
  ``public:`` principal, a URL that does not say ``?notices=off`` (the
  notices' opt-out for a connection nobody reads), a URL whose ``tools/list``
  names ``lane_questions`` (the tool that records the answer), and a private, trusted context the
  caller created (read from the loaded context row); when it is false no question query
  runs and the reply is byte-identical to the baseline;
- the shape ``questions: {provenance, items: [{memory_id, question, about,
  expires_at}]}`` right after ``notices`` (or ``status``), in both
  formats; absent when nothing was claimed, on a read or claim failure;
- items are whole within an eighth of ``max_chars`` and their room comes off
  the lane budget; only fitted ids are claimed and only claimed ids placed;
- the read gets the context the call opens; the claim opens its own session
  after the lanes, one after the notices' claim.
"""

from __future__ import annotations

import json
import uuid
from contextlib import ExitStack
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from auth.agent_scope import AgentScope, set_agent_scope
from auth.credential_delegation import set_credential_delegated
from config.settings import get_settings
from mcp_server.auth import set_mcp_connector_credential, set_mcp_notice_eligible
from mcp_server.tools import _questions as questions_mod
from mcp_server.tools._helpers import set_mcp_tool_view_query
from services.lane_questions import Question
from tests.mcp_server.test_bootstrap_notices import (
    CONTEXT_FIELDS,
    CTX_WS,
    USER,
    Notices,
    _baseline,
    _candidate,
    _envelope,
    _run,
)
from utils.response_budget import json_chars

CTX = uuid.UUID(CONTEXT_FIELDS["context_id"])
# As stored: ``utcnow()`` carries microseconds.
ASKED = datetime(2026, 12, 19, 3, 0, 0, 123456, tzinfo=UTC)
EXPIRES = datetime(2027, 1, 18, 3, 0, 0, 123456, tzinfo=UTC)


def _question(about: str = "The user may be vegetarian") -> Question:
    return Question(
        decision_id=uuid.uuid4(),
        memory_id=uuid.uuid4(),
        context_id=CTX,
        question="Is this a lasting fact about you that should always be kept in mind?",
        about=about,
        asked_at=ASKED,
        expires_at=EXPIRES,
    )


class Stubs:
    def __init__(self, found=(), claim=None) -> None:
        self.read = AsyncMock(return_value=list(found))
        if claim is None:

            async def _claim(session, *, user_id, decision_ids):
                return set(decision_ids)

            claim = AsyncMock(side_effect=_claim)
        self.claim = claim


@pytest.fixture(autouse=True)
def _clean_request_state():
    set_mcp_notice_eligible(False)
    set_agent_scope(None)
    set_mcp_connector_credential(False)
    set_credential_delegated(False)
    set_mcp_tool_view_query(None)
    yield
    set_mcp_notice_eligible(False)
    set_agent_scope(None)
    set_mcp_connector_credential(False)
    set_credential_delegated(False)
    set_mcp_tool_view_query(None)


@pytest.fixture
def jobs(monkeypatch):
    def _set(value: bool) -> None:
        monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", value)

    _set(True)
    return _set


@pytest.fixture
def notices_flag(monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", False)


def _context(**kw) -> SimpleNamespace:
    """The context row the call loads: by default a private, trusted context
    the caller created (the only kind the questions are asked in)."""
    values = {
        "id": CTX,
        "workspace_id": CTX_WS,
        "created_by": USER,
        "is_private": True,
        "is_public": False,
        "resource_id": None,
        "trust_tier": "trusted",
    }
    values.update(kw)
    return SimpleNamespace(**values)


async def _ask(stubs: Stubs, *, notices: Notices | None = None, **kw) -> tuple[str, Stubs]:
    kw.setdefault("context", _context())
    with ExitStack() as stack:
        stack.enter_context(patch("services.lane_questions.read_for_bootstrap", new=stubs.read))
        stack.enter_context(patch("services.lane_questions.claim_deliveries", new=stubs.claim))
        text, _build, _notices = await _run(notices=notices, **kw)
    return text, stubs


# --- the gate -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["handler", "dispatcher"])
async def test_the_deployment_switch_off_is_byte_identical_and_runs_no_query(
    jobs, notices_flag, via
):
    jobs(False)
    set_mcp_notice_eligible(True)
    text, stubs = await _ask(Stubs([_question()]), via=via)
    assert text == _baseline()
    stubs.read.assert_not_awaited()
    stubs.claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_nothing_to_ask_is_byte_identical(jobs, notices_flag):
    set_mcp_notice_eligible(True)
    text, stubs = await _ask(Stubs([]))
    assert text == _baseline()
    stubs.read.assert_awaited_once()
    stubs.claim.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "surface",
    [
        "not_eligible",
        "google_view",
        "microsoft_view",
        "agent_scope",
        "connector_key",
        "delegated_key",
        "operator_principal",
        "public_principal",
    ],
)
async def test_every_excluded_surface_runs_no_query(jobs, notices_flag, surface):
    set_mcp_notice_eligible(surface != "not_eligible")
    user_id = USER
    if surface == "google_view":
        set_mcp_tool_view_query("profile=google")
    elif surface == "microsoft_view":
        set_mcp_tool_view_query("profile=microsoft")
    elif surface == "agent_scope":
        set_agent_scope(
            AgentScope(agent_id=uuid.uuid4(), enforcement_mode="enforce", workspace_id=uuid.uuid4())
        )
    elif surface == "connector_key":
        set_mcp_connector_credential(True)
    elif surface == "delegated_key":
        set_credential_delegated(True)
    elif surface == "operator_principal":
        user_id = "operator:admin@example.com"
    elif surface == "public_principal":
        user_id = "public:anon"
    text, stubs = await _ask(Stubs([_question()]), user_id=user_id)
    assert "questions" not in json.loads(text)
    stubs.read.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scopes", "delivered"),
    [
        (None, True),
        (frozenset({"memory:read", "memory:write"}), True),
        (frozenset({"memory:read"}), False),
    ],
    ids=["not_oauth", "oauth_write", "oauth_read_only"],
)
async def test_an_oauth_token_without_the_answer_scope_runs_no_query(
    jobs, notices_flag, scopes, delivered
):
    """A ``memory:read`` token could not record an answer with
    ``lane_questions`` (``memory:write``): no question is delivered, so
    none spends a delivery."""
    set_mcp_notice_eligible(True)
    with patch("mcp_server.auth.get_mcp_oauth_scopes", return_value=scopes):
        text, stubs = await _ask(Stubs([_question()]))
    assert ("questions" in json.loads(text)) is delivered
    assert stubs.read.await_count == (1 if delivered else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["handler", "dispatcher"])
@pytest.mark.parametrize(
    ("view", "delivered"),
    [
        (None, True),
        (b"", False),
        (b"profile=write", False),
        (b"add_tools=explore", False),
        (b"tools=bootstrap,recall", False),
        (b"profile=nope", False),
        (b"add_tools=lane_questions", True),
        (b"profile=full", True),
        (b"tools=bootstrap,lane_questions", True),
    ],
    ids=[
        "direct_call",
        "default_core",
        "write_profile",
        "add_tools_other",
        "tools_without_it",
        "broken_selection",
        "add_tools_lane_questions",
        "full_profile",
        "tools_with_it",
    ],
)
async def test_a_connection_that_does_not_list_lane_questions_runs_no_query(
    jobs, notices_flag, view, delivered, via
):
    """The answer is recorded with ``lane_questions``: on a URL whose
    ``tools/list`` does not name it the client cannot call it, so no question
    is read or claimed (no delivery spent) and the reply is byte-identical.
    ``None`` is a direct handler call, with no URL to hold the tool against."""
    set_mcp_notice_eligible(True)
    set_mcp_tool_view_query(view)
    text, stubs = await _ask(Stubs([_question()]), via=via)
    reply = json.loads(text)
    assert ("questions" in reply) is delivered
    assert stubs.read.await_count == (1 if delivered else 0)
    assert stubs.claim.await_count == (1 if delivered else 0)
    if not delivered:
        assert text == _baseline()


@pytest.mark.asyncio
@pytest.mark.parametrize("via", ["handler", "dispatcher"])
@pytest.mark.parametrize(
    ("view", "delivered"),
    [
        (b"profile=full&notices=off", False),
        (b"notices=OFF&add_tools=lane_questions", False),
        (b"tools=bootstrap,lane_questions&notices=%20off%20", False),
        (b"profile=full&notices=on", True),
        (b"profile=full&notices=on&notices=off", True),
    ],
    ids=["full_off", "add_tools_off", "tools_off", "full_on", "first_value_wins"],
)
async def test_notices_off_on_the_url_silences_the_questions_too(
    jobs, notices_flag, view, delivered, via
):
    """``?notices=off`` marks a connection nobody reads (a scheduled agent on
    the person's own key): it would spend each question's deliveries and
    open the person's 12-hour window for nobody. The same flag, parsed by the
    same helper as the notices', turns the questions off: no read, no claim,
    the baseline reply."""
    set_mcp_notice_eligible(True)
    set_mcp_tool_view_query(view)
    text, stubs = await _ask(Stubs([_question()]), via=via)
    assert ("questions" in json.loads(text)) is delivered
    assert stubs.read.await_count == (1 if delivered else 0)
    assert stubs.claim.await_count == (1 if delivered else 0)
    if not delivered:
        assert text == _baseline()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "context",
    [
        {"created_by": "someone-else"},
        {"is_private": False},
        {"is_public": True},
        {"resource_id": "res-1"},
        {"trust_tier": "untrusted"},
    ],
    ids=["another_creator", "shared", "public", "resource", "untrusted"],
)
async def test_a_context_the_questions_are_never_asked_in_runs_no_query(
    jobs, notices_flag, context
):
    """The loaded context row alone rules out a context that is not the
    caller's private one: no statement there, whatever its switches."""
    set_mcp_notice_eligible(True)
    text, stubs = await _ask(Stubs([_question()]), context=_context(**context))
    assert text == _baseline()
    stubs.read.assert_not_awaited()
    stubs.claim.assert_not_awaited()


# --- the block ----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(("max_chars", "reply_format"), [(8_000, "index"), (20_000, "full")])
async def test_the_block_follows_status_in_both_formats(
    jobs, notices_flag, max_chars, reply_format
):
    set_mcp_notice_eligible(True)
    found = [_question("The user may be vegetarian")]
    text, stubs = await _ask(Stubs(found), args={"max_chars": max_chars})
    reply = json.loads(text)
    keys = list(reply)
    assert keys[:2] == ["status", "questions"]
    block = reply["questions"]
    assert block["provenance"] == questions_mod.QUESTIONS_PROVENANCE
    assert block["items"] == [found[0].item(with_asked_at=False)]
    assert set(block["items"][0]) == {"memory_id", "question", "about", "expires_at"}
    assert block["items"][0]["expires_at"] == "2027-01-18T03:00:00Z"
    assert reply["format"] == reply_format
    assert json_chars({"questions": block}) <= max_chars // 8
    # The read got the context the call opens; the claim the fitted ids.
    assert stubs.read.await_args.kwargs == {"user_id": USER, "context_id": CTX}
    assert stubs.claim.await_args.kwargs["decision_ids"] == [found[0].decision_id]


@pytest.mark.asyncio
async def test_the_block_comes_after_the_notices(jobs, monkeypatch):
    monkeypatch.setattr(get_settings(), "mcp_notices_enabled", True)
    set_mcp_notice_eligible(True)
    text, _ = await _ask(Stubs([_question()]), notices=Notices([_candidate()]))
    assert list(json.loads(text))[:3] == ["status", "notices", "questions"]


@pytest.mark.asyncio
async def test_only_what_fits_an_eighth_is_claimed_and_placed(jobs, notices_flag):
    """At 4,000 characters the eighth is 500: a question with a full 160-character
    head does not fit beside the provenance and is skipped, a shorter one after
    it is placed; the lanes keep the rest."""
    set_mcp_notice_eligible(True)
    long = _question("x" * 160)
    short = [_question(f"Likes {i}") for i in range(3)]
    found = [long, *short]
    text, stubs = await _ask(Stubs(found), args={"max_chars": 4_000})
    reply = json.loads(text)
    block = reply.get("questions")
    claimed = stubs.claim.await_args.kwargs["decision_ids"]
    assert block is not None and json_chars({"questions": block}) <= 4_000 // 8
    assert long.decision_id not in claimed and claimed[0] == short[0].decision_id
    assert [i["memory_id"] for i in block["items"]] == [
        str(q.memory_id) for q in found if q.decision_id in claimed
    ]
    assert reply["status"] == "success" and "components" in reply


@pytest.mark.asyncio
async def test_one_full_question_fits_the_session_start_budget(jobs, notices_flag):
    """The plugin's session start asks for 5,000 characters: one question with
    a full 160-character head fits its eighth (times as stored, with
    microseconds; some characters JSON escapes), and the lanes still
    answer."""
    set_mcp_notice_eligible(True)
    head = ('The user said "' + "x" * 60 + '"\n') * 2
    head = (head + "z" * 160)[:160]
    assert len(head) == 160
    found = [_question(head), _question("y" * 160)]
    text, stubs = await _ask(Stubs(found), args={"max_chars": 5_000})
    reply = json.loads(text)
    assert [i["memory_id"] for i in reply["questions"]["items"]] == [str(found[0].memory_id)]
    assert json_chars({"questions": reply["questions"]}) <= 5_000 // 8
    assert reply["status"] == "success" and "components" in reply


@pytest.mark.asyncio
async def test_at_2000_characters_nothing_fits_and_nothing_is_claimed(jobs, notices_flag):
    set_mcp_notice_eligible(True)
    text, stubs = await _ask(Stubs([_question("short")]), args={"max_chars": 2_000})
    assert text == _baseline("index")
    stubs.claim.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_blocks_room_comes_off_the_lane_budget(jobs, notices_flag):
    set_mcp_notice_eligible(True)
    seen: dict[str, int] = {}

    async def build(**kwargs):
        seen["max_chars"] = kwargs["max_chars"]
        return _envelope(kwargs["format"])

    found = [_question()]
    with ExitStack() as stack:
        stack.enter_context(
            patch("services.lane_questions.read_for_bootstrap", new=AsyncMock(return_value=found))
        )
        stack.enter_context(
            patch(
                "services.lane_questions.claim_deliveries",
                new=AsyncMock(return_value={found[0].decision_id}),
            )
        )
        await _run(args={"max_chars": 20_000}, build=build, context=_context())
    block, _ = questions_mod.fit_questions(
        [(found[0].decision_id, found[0].item(with_asked_at=False))], 20_000
    )
    assert seen["max_chars"] == 20_000 - json_chars(block)


@pytest.mark.asyncio
async def test_only_the_claimed_items_are_placed(jobs, notices_flag):
    set_mcp_notice_eligible(True)
    found = [_question("first"), _question("second")]
    stubs = Stubs(found, claim=AsyncMock(return_value={found[1].decision_id}))
    text, _ = await _ask(stubs)
    items = json.loads(text)["questions"]["items"]
    assert [i["memory_id"] for i in items] == [str(found[1].memory_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["read", "claim", "claim_none"])
async def test_a_failure_leaves_the_key_out(jobs, notices_flag, failure):
    set_mcp_notice_eligible(True)
    stubs = Stubs([_question()])
    if failure == "read":
        stubs.read.side_effect = RuntimeError("read failed")
    elif failure == "claim":
        stubs.claim = AsyncMock(side_effect=RuntimeError("claim failed"))
    else:
        stubs.claim = AsyncMock(return_value=set())
    text, _ = await _ask(stubs)
    reply = json.loads(text)
    assert "questions" not in reply and reply["status"] == "success"


def test_place_questions_keeps_the_rest_in_order() -> None:
    envelope = {"status": "success", "notices": {"items": []}, "format": "index"}
    block = {"questions": {"provenance": "p", "items": [{"memory_id": "m"}]}}
    assert list(questions_mod.place_questions(envelope, block)) == [
        "status",
        "notices",
        "questions",
        "format",
    ]
    assert questions_mod.place_questions(envelope, {}) is envelope
    assert list(questions_mod.place_questions({"format": "index"}, block)) == [
        "questions",
        "format",
    ]


@pytest.mark.asyncio
async def test_one_connection_at_a_time(jobs, notices_flag):
    """The handler's session ends its transaction before each session of its
    own opens: the side read (headroom, questions), then the claim."""
    import contextlib
    from unittest.mock import MagicMock

    from mcp_server.tools import bootstrap as module
    from tests.mcp_server.test_bootstrap_notices import WS, _stub_bootstrap

    set_mcp_notice_eligible(True)
    events: list[str] = []
    db = AsyncMock()
    db.commit = AsyncMock(side_effect=lambda: events.append("commit"))
    db.rollback = AsyncMock(side_effect=lambda: events.append("rollback"))

    async def gen():
        yield db

    found = [_question()]

    async def claim(session, *, user_id, decision_ids):
        events.append("claim")
        return set(decision_ids)

    @contextlib.asynccontextmanager
    async def isolated(_db):
        events.append("isolated")
        yield MagicMock()

    with ExitStack() as stack:
        _stub_bootstrap(stack, Notices(), context=_context())
        stack.enter_context(patch("db.base.get_db", new=gen))
        stack.enter_context(patch("db.base.isolated_session", new=isolated))
        stack.enter_context(
            patch("services.lane_questions.read_for_bootstrap", new=AsyncMock(return_value=found))
        )
        stack.enter_context(
            patch("services.lane_questions.claim_deliveries", new=AsyncMock(side_effect=claim))
        )
        (block,) = await module.handle_bootstrap(
            {"context_id": CONTEXT_FIELDS["context_id"]}, USER, WS
        )
    assert "questions" in json.loads(block.text)
    assert events == ["commit", "isolated", "rollback", "isolated", "claim"]
