"""Stored conversation turns from the Claude Code ``Stop`` hook (#3124).

The hook runs the real ``claude-hooks/hooks.json`` command under ``sh -c`` with
the ``fixtures/claude/turns/stop.json`` payload, its ``transcript_path``
pointing at a copy of ``fixtures/claude/turns/transcript.jsonl``. A loopback
stub answers ``get_context_info`` (the ``store_turns`` block) and
``update_memory``. Contract: ``docs/mcp-tools.md`` "Stored conversation
turns" -> Hook contract.

The "must not send" paths each assert that no ``update_memory`` call was made:
this hook sends conversation text off the machine, so a context that did not
opt in must never receive one.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
from collections.abc import Callable
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.plugin.conftest import (
    CANARY_KEY,
    CONTEXT_ID,
    OTHER_CONTEXT_ID,
    REPO_ROOT,
    HookResult,
    PluginEnv,
    RunHook,
    StubServer,
    free_closed_port,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX-only hook")

TURNS_MODULE = REPO_ROOT / "plugins" / "kagura-memory" / "hooks" / "_turns.py"
FIXTURES = Path(__file__).parent / "fixtures" / "claude" / "turns"
SESSION_ID = "5f0c2d1e-8a7b-4c3d-9e2f-1a0b9c8d7e6f"
BLOCK_ON = {"enabled": True, "send": True, "type": "conversation", "retention_days": 30}
TURN_3_USER = "What does the new helper return?"
TURN_3_ASSISTANT = "It returns the parsed value.\n\nThe background build finished."


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def load_turns() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_turns_under_test", TURNS_MODULE)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def turns() -> ModuleType:
    return load_turns()


def tool_envelope(payload: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": json.dumps(payload)}]}
    if payload.get("status") == "error":
        result["isError"] = True
    return {"jsonrpc": "2.0", "id": 1, "result": result}


class TurnServer:
    """Routes the stub's ``tools/call`` by tool name; records what it was asked."""

    def __init__(
        self,
        stub: StubServer,
        *,
        block: dict[str, Any] | None = BLOCK_ON,
        info: dict[str, Any] | None = None,
        info_status: int = 200,
        writes: list[Any] | None = None,
        context_id: str = CONTEXT_ID,
    ) -> None:
        self.stub = stub
        self.block = block
        self.info = info
        self.info_status = info_status
        self.writes = list(writes or [])
        self.context_id = context_id
        stub.responder = self.respond

    def respond(self, request: Any) -> tuple[int, Any]:
        name = request["params"]["name"]
        if name == "get_context_info":
            if self.info_status != 200:
                return self.info_status, {}
            if self.info is not None:
                return 200, tool_envelope(self.info)
            context: dict[str, Any] = {
                "id": self.context_id,
                "name": "personal",
                "is_private": True,
            }
            if self.block is not None:
                context["store_turns"] = self.block
            return 200, tool_envelope({"status": "success", "context": context, "stats": {}})
        if name == "update_memory":
            reply = self.writes.pop(0) if self.writes else None
            if isinstance(reply, int):
                return reply, {}
            if reply is None:
                reply = {
                    "status": "success",
                    "memory_id": "7d9e6f1a-2b3c-4d5e-8f90-a1b2c3d4e5f6",
                    "operation": "created",
                }
            return 200, tool_envelope(reply)
        return 200, tool_envelope({"status": "error", "error": "unknown_tool", "message": "x"})

    def calls(self, tool: str | None = None) -> list[dict[str, Any]]:
        out = []
        for recorded in self.stub.requests:
            params = recorded.json["params"]
            if tool is None or params["name"] == tool:
                out.append(params)
        return out

    def writes_made(self) -> list[dict[str, Any]]:
        return [c["arguments"] for c in self.calls("update_memory")]


def transcript_copy(plugin_env: PluginEnv, name: str = "transcript.jsonl") -> Path:
    target = plugin_env.root / "projects" / f"{SESSION_ID}.jsonl"
    target.parent.mkdir(mode=0o700, exist_ok=True)
    shutil.copy(FIXTURES / name, target)
    return target


def stop_body(transcript: Path, **extra: Any) -> dict[str, Any]:
    body = json.loads((FIXTURES / "stop.json").read_text(encoding="utf-8"))
    body["transcript_path"] = str(transcript)
    body.update(extra)
    return body


def append_lines(path: Path, *records: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for record in records:
            fh.write(json.dumps(record) + "\n")


def human(text: str) -> dict[str, Any]:
    return {
        "type": "user",
        "origin": {"kind": "human"},
        "message": {"role": "user", "content": text},
    }


def said(text: str) -> dict[str, Any]:
    return {
        "type": "assistant",
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


@pytest.fixture
def server(stub_server: StubServer, plugin_env: PluginEnv) -> TurnServer:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    return TurnServer(stub_server)


def assert_silent(result: HookResult) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", result.stdout
    for secret in (CANARY_KEY, "127.0.0.1", "helper", "parsed value"):
        assert secret not in result.stderr, (secret, result.stderr)


def turns_dir(plugin_env: PluginEnv) -> Path:
    dirs = list(plugin_env.state_dir.glob("*/turns"))
    assert len(dirs) == 1, dirs
    return dirs[0]


# ---------------------------------------------------------------------------
# Fixtures carry the documented fields
# ---------------------------------------------------------------------------


def test_stop_fixture_carries_the_documented_fields() -> None:
    body = json.loads((FIXTURES / "stop.json").read_text(encoding="utf-8"))
    assert {"session_id", "transcript_path", "cwd", "hook_event_name"} <= set(body)
    assert {"stop_hook_active", "last_assistant_message"} <= set(body)
    assert body["hook_event_name"] == "Stop"
    assert body["session_id"] == SESSION_ID


# ---------------------------------------------------------------------------
# The transcript reader
# ---------------------------------------------------------------------------


def test_transcript_turns_are_what_the_user_and_the_assistant_said(turns: ModuleType) -> None:
    read = turns.read_claude_turns(str(FIXTURES / "transcript.jsonl"))
    assert read == [
        (
            "Please rename the helper in utils.py.",
            ["I will rename it.", "Renamed `old_name` to `new_name`."],
        ),
        ("/review utils.py", ["The review found nothing."]),
        (TURN_3_USER, ["It returns the parsed value.", "The background build finished."]),
    ]
    flat = json.dumps(read)
    assert "CANARY" not in flat


def test_a_transcript_without_origin_takes_user_lines_with_text(
    turns: ModuleType, tmp_path: Path
) -> None:
    """An older Claude Code writes no ``origin``: every user line with words is a prompt."""
    path = tmp_path / "old.jsonl"
    append_lines(
        path,
        {"type": "user", "message": {"role": "user", "content": "first question"}},
        said("first answer"),
        {"type": "user", "message": {"role": "user", "content": "[Request interrupted by user]"}},
        {
            "type": "user",
            "message": {
                "role": "user",
                "content": "<local-command-stdout>x</local-command-stdout>",
            },
        },
        {
            "type": "user",
            "message": {"role": "user", "content": [{"type": "tool_result", "content": "r"}]},
        },
        {"type": "user", "isMeta": True, "message": {"role": "user", "content": "skill body"}},
        {"type": "user", "message": {"role": "user", "content": "second question"}},
        said("second answer"),
    )
    assert turns.read_claude_turns(str(path)) == [
        ("first question", ["first answer"]),
        ("second question", ["second answer"]),
    ]


def test_turn_index_is_stable_across_compaction(turns: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    append_lines(path, human("one"), said("a1"), human("two"), said("a2"))
    before = turns.read_claude_turns(str(path))
    append_lines(
        path,
        {"type": "system", "subtype": "compact_boundary"},
        {
            "type": "user",
            "isCompactSummary": True,
            "message": {"role": "user", "content": "one two"},
        },
        human("three"),
        said("a3"),
    )
    after = turns.read_claude_turns(str(path))
    assert after[: len(before)] == before and len(after) == 3


def test_transcript_that_is_not_a_regular_file_of_this_user_is_not_read(
    turns: ModuleType, tmp_path: Path
) -> None:
    real = tmp_path / "real.jsonl"
    append_lines(real, human("q"), said("a"))
    link = tmp_path / "link.jsonl"
    link.symlink_to(real)
    assert turns.read_claude_turns(str(link)) is None
    assert turns.read_claude_turns(str(tmp_path)) is None
    assert turns.read_claude_turns(str(tmp_path / "missing.jsonl")) is None


def test_transcript_over_the_cap_is_not_read(
    turns: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "t.jsonl"
    append_lines(path, human("q"), said("a"))
    monkeypatch.setattr(turns, "TRANSCRIPT_CAP_BYTES", 10)
    assert turns.read_claude_turns(str(path)) is None


@pytest.mark.parametrize(
    ("parts", "last", "expected"),
    [
        (["a", "b"], "b", "a\n\nb"),
        (["a", "b"], None, "a\n\nb"),
        (["a"], "b", "a\n\nb"),  # the transcript lacks the final message
        ([], "b", "b"),
        (["a", "first\nsecond"], "first second", "a\n\nfirst\nsecond"),  # whitespace differs
    ],
)
def test_join_assistant_appends_the_final_message_only_when_missing(
    turns: ModuleType, parts: list[str], last: str | None, expected: str
) -> None:
    assert turns.join_assistant(parts, last) == expected


# ---------------------------------------------------------------------------
# Decision and reply classification
# ---------------------------------------------------------------------------


def _info(block: Any, *, context_id: str = CONTEXT_ID, status: str = "success") -> dict[str, Any]:
    context: dict[str, Any] = {"id": context_id}
    if block is not None:
        context["store_turns"] = block
    return {"status": status, "context": context}


@pytest.mark.parametrize(
    ("payload", "send"),
    [
        (_info(BLOCK_ON), True),
        (_info(None), False),  # the context does not store turns: a missing key
        (_info({**BLOCK_ON, "send": False, "reason": "plan"}), False),  # paused
        (_info({**BLOCK_ON, "send": "true"}), False),  # not the boolean
        (_info({**BLOCK_ON, "type": ""}), False),
        (_info({**BLOCK_ON, "type": 3}), False),
        (_info(BLOCK_ON, context_id=OTHER_CONTEXT_ID), False),
        (_info(BLOCK_ON, status="error"), False),
        ({"status": "error", "error": "context_not_found", "message": "x"}, False),
        ({"status": "success", "context": None}, False),
    ],
)
def test_decision_sends_only_for_a_present_block_with_send_true(
    turns: ModuleType, payload: dict[str, Any], send: bool
) -> None:
    decision = turns.decision_from_reply(payload, CONTEXT_ID)
    assert decision["send"] is send
    assert decision["context_id"] == CONTEXT_ID


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        ({"status": "success", "memory_id": "x"}, "sent"),
        ({"status": "error", "error": "conflict", "reason": "store_turns_off"}, "stop"),
        (
            {"status": "error", "error": "feature_not_available", "store_turns_paused": "plan"},
            "stop",
        ),
        ({"status": "error", "error": "quota_exceeded", "quota_type": "turn_memories"}, "stop"),
        ({"status": "error", "error": "quota_exceeded", "quota_type": "turns_per_day"}, "stop"),
        ({"status": "error", "error": "conflict", "reason": "store_turns_changed"}, "drop"),
        ({"status": "error", "error": "quota_exceeded", "quota_type": "memories"}, "drop"),
        ({"status": "error", "error": "workspace_locked", "message": "x"}, "drop"),
        ({"status": "error", "error": "validation_error", "message": "x"}, "drop"),
    ],
)
def test_reply_outcome_follows_rule_4(
    turns: ModuleType, payload: dict[str, Any], outcome: str
) -> None:
    assert turns.reply_outcome(payload) == outcome


def test_summary_is_a_short_handle_within_the_limits(
    turns: ModuleType, hook_module: ModuleType
) -> None:
    assert turns.turn_summary(hook_module, "ok", 4) == "Conversation turn 4: ok"
    long = turns.turn_summary(hook_module, "word " * 400, 12)
    assert 10 <= len(long) <= 500 and long.endswith("…")
    assert turns.turn_summary(hook_module, "", None) == "Conversation turn"
    assert "\n" not in turns.turn_summary(hook_module, "a\nb\x00c", 1)


# ---------------------------------------------------------------------------
# End to end over the real hooks.json command
# ---------------------------------------------------------------------------


def test_stop_handler_is_async_and_runs_the_guarded_script() -> None:
    data = json.loads((REPO_ROOT / "claude-hooks" / "hooks.json").read_text(encoding="utf-8"))
    groups = data["hooks"]["Stop"]
    assert len(groups) == 1 and "matcher" not in groups[0]
    (handler,) = groups[0]["hooks"]
    assert handler["async"] is True and "timeout" not in handler
    assert handler["command"].endswith('kagura_guardrails.py" --client claude')


def test_store_turns_on_sends_one_turn(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    transcript = transcript_copy(plugin_env)
    result = run_hook(stop_body(transcript))
    assert_silent(result)
    assert [c["name"] for c in server.calls()] == ["get_context_info", "update_memory"]
    assert server.calls("get_context_info")[0]["arguments"] == {
        "context_id": CONTEXT_ID,
        "include_details": False,
    }
    (write,) = server.writes_made()
    assert write == {
        "context_id": CONTEXT_ID,
        "external_id": f"{SESSION_ID}:3",
        "type": "conversation",
        "summary": f"Conversation turn 3: {TURN_3_USER}",
        "content": f"User:\n{TURN_3_USER}\n\nAssistant:\n{TURN_3_ASSISTANT}",
    }
    assert server.stub.requests[1].headers["Authorization"] == "Bearer " + CANARY_KEY
    assert server.stub.requests[1].headers["Mcp-Name"] == "update_memory"


def test_state_files_are_private(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    run_hook(stop_body(transcript_copy(plugin_env)))
    directory = turns_dir(plugin_env)
    for path in [directory, *directory.parents][:4]:
        if path == plugin_env.data_dir:
            break
        assert stat.S_IMODE(path.stat().st_mode) == 0o700, path
    names = sorted(p.name for p in directory.iterdir())
    assert names == ["decision", "last", "lock"]
    for path in directory.iterdir():
        assert stat.S_IMODE(path.stat().st_mode) == 0o600, path
    stored = json.dumps([p.read_text(encoding="utf-8") for p in directory.iterdir()])
    assert "helper" not in stored and "parsed value" not in stored


def test_the_decision_is_read_once_per_session(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    transcript = transcript_copy(plugin_env)
    run_hook(stop_body(transcript))
    append_lines(transcript, human("And the old one?"), said("It returned None."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="It returned None.")))
    assert [c["name"] for c in server.calls()] == [
        "get_context_info",
        "update_memory",
        "update_memory",
    ]
    second = server.writes_made()[1]
    assert second["external_id"] == f"{SESSION_ID}:4"
    assert second["content"] == "User:\nAnd the old one?\n\nAssistant:\nIt returned None."


def test_an_unchanged_turn_is_not_sent_twice(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    transcript = transcript_copy(plugin_env)
    run_hook(stop_body(transcript))
    assert_silent(run_hook(stop_body(transcript)))
    assert len(server.writes_made()) == 1


def test_a_turn_that_grew_replaces_the_same_external_id(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    """A stop-hook continuation or a background task's report adds to the running turn:
    it is sent again under the same external_id, which the upsert replaces."""
    transcript = transcript_copy(plugin_env)
    run_hook(stop_body(transcript))
    append_lines(transcript, said("One more thing: the tests pass."))
    run_hook(stop_body(transcript, last_assistant_message="One more thing: the tests pass."))
    first, second = server.writes_made()
    assert first["external_id"] == second["external_id"] == f"{SESSION_ID}:3"
    assert second["content"].endswith(
        "The background build finished.\n\nOne more thing: the tests pass."
    )


def test_a_write_without_an_answer_is_retried_under_the_same_external_id(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Rule 3: the send of turn 3 got no answer (HTTP 502); the next Stop sends turn 3
    again with the same external_id before turn 4."""
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, writes=[502])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert (turns_dir(plugin_env) / "pending").exists()
    append_lines(transcript, human("Next?"), said("Done."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="Done.")))
    ids = [w["external_id"] for w in server.writes_made()]
    assert ids == [f"{SESSION_ID}:3", f"{SESSION_ID}:3", f"{SESSION_ID}:4"]
    assert not (turns_dir(plugin_env) / "pending").exists()


@pytest.mark.parametrize(
    "reply",
    [
        {"status": "error", "error": "conflict", "reason": "store_turns_off", "message": "x"},
        {
            "status": "error",
            "error": "feature_not_available",
            "gate": "plan",
            "store_turns_paused": "plan",
            "message": "x",
        },
        {
            "status": "error",
            "error": "quota_exceeded",
            "quota_type": "turn_memories",
            "message": "x",
        },
        {
            "status": "error",
            "error": "quota_exceeded",
            "quota_type": "turns_per_day",
            "message": "x",
        },
    ],
    ids=["store_turns_off", "store_turns_paused", "turn_memories", "turns_per_day"],
)
def test_a_stop_refusal_ends_sending_for_the_session(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, reply: dict[str, Any]
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, writes=[reply])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    append_lines(transcript, human("Next?"), said("Done."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="Done.")))
    assert len(server.calls()) == 2, [c["name"] for c in server.calls()]
    decision = json.loads((turns_dir(plugin_env) / "decision").read_text(encoding="utf-8"))
    assert decision["send"] is False


def test_another_refusal_drops_only_that_turn(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    changed = {
        "status": "error",
        "error": "conflict",
        "reason": "store_turns_changed",
        "message": "x",
    }
    server = TurnServer(stub_server, writes=[changed])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert_silent(run_hook(stop_body(transcript)))  # the dropped turn is not retried
    append_lines(transcript, human("Next?"), said("Done."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="Done.")))
    ids = [w["external_id"] for w in server.writes_made()]
    assert ids == [f"{SESSION_ID}:3", f"{SESSION_ID}:4"]


# ---------------------------------------------------------------------------
# Must not send
# ---------------------------------------------------------------------------


def test_no_block_means_no_write_and_no_second_read(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, block=None)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert_silent(run_hook(stop_body(transcript)))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]


@pytest.mark.parametrize(
    "info",
    [
        {
            "status": "success",
            "context": {
                "id": CONTEXT_ID,
                "store_turns": {**BLOCK_ON, "send": False, "reason": "deployment"},
            },
        },
        {"status": "success", "context": {"id": OTHER_CONTEXT_ID, "store_turns": BLOCK_ON}},
        {"status": "error", "error": "context_not_found", "message": "Context not found"},
        {
            "status": "success",
            "context": {"id": CONTEXT_ID, "store_turns": {**BLOCK_ON, "send": 1}},
        },
    ],
    ids=["paused", "other-context", "error-reply", "send-not-boolean"],
)
def test_no_write_unless_the_block_says_send(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, info: dict[str, Any]
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, info=info)
    assert_silent(run_hook(stop_body(transcript_copy(plugin_env))))
    assert server.writes_made() == []


@pytest.mark.parametrize("status", [500, 401, 404])
def test_a_failed_read_sends_nothing_and_is_not_cached(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, status: int
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, info_status=status)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert server.writes_made() == []
    assert not (turns_dir(plugin_env) / "decision").exists()


@pytest.mark.parametrize(
    "info",
    [
        {"status": "error", "error": "internal_error", "message": "x", "retryable": True},
        {"status": "error", "error": "timeout", "message": "x", "retryable": True},
    ],
    ids=["internal_error", "retryable"],
)
def test_a_retryable_error_sends_nothing_and_is_asked_again(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, info: dict[str, Any]
) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub_server.url
    server = TurnServer(stub_server, info=info)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert_silent(run_hook(stop_body(transcript)))
    assert [c["name"] for c in server.calls()] == ["get_context_info", "get_context_info"]


def test_an_unreachable_server_sends_nothing(plugin_env: PluginEnv, run_hook: RunHook) -> None:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = (
        f"http://127.0.0.1:{free_closed_port()}/mcp/w/00000000-0000-0000-0000-000000000000"
    )
    assert_silent(run_hook(stop_body(transcript_copy(plugin_env))))


def test_an_unconfigured_plugin_makes_no_request(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    env = plugin_env.without_options()
    assert_silent(run_hook(stop_body(transcript_copy(plugin_env)), env=env))
    env = {**plugin_env.env, "CLAUDE_PLUGIN_OPTION_CONTEXT_ID": "not-a-uuid"}
    assert_silent(run_hook(stop_body(transcript_copy(plugin_env)), env=env))
    assert server.calls() == []


@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "agent-1", "agent_type": "Explore"},
        {"session_id": "../escape"},
        {"session_id": None},
        {"transcript_path": "relative/path.jsonl"},
        {"transcript_path": "/etc/hostname"},
    ],
    ids=["subagent", "bad-session-id", "no-session-id", "relative-transcript", "not-jsonl"],
)
def test_odd_events_make_no_request(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer, change: dict[str, Any]
) -> None:
    body = stop_body(transcript_copy(plugin_env))
    body.update(change)
    if body["session_id"] is None:
        del body["session_id"]
    assert_silent(run_hook(body))
    assert server.calls() == []


def test_a_symlinked_transcript_is_not_sent(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    real = transcript_copy(plugin_env)
    link = real.with_name("link.jsonl")
    link.symlink_to(real)
    assert_silent(run_hook(stop_body(link)))
    assert server.writes_made() == []


def test_a_turn_over_the_cap_is_not_sent(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    transcript = transcript_copy(plugin_env)
    huge = "x" * 200_001
    append_lines(transcript, human("Paste:\n" + huge), said("Too long."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="Too long.")))
    assert server.writes_made() == []


def test_a_turn_without_assistant_text_is_not_sent(
    plugin_env: PluginEnv, run_hook: RunHook, server: TurnServer
) -> None:
    transcript = transcript_copy(plugin_env)
    append_lines(transcript, human("Run the build."))
    assert_silent(run_hook(stop_body(transcript, last_assistant_message="")))
    assert server.writes_made() == []


def test_the_hook_never_changes_the_setting(turns: ModuleType) -> None:
    """Rule 5: the only tools the module names are the read and the upsert."""
    source = TURNS_MODULE.read_text(encoding="utf-8")
    called = set(
        __import__("re").findall(
            r'"(get_context_info|update_memory|[a-z_]+_context|remember[a-z_]*)"', source
        )
    )
    assert called == {"get_context_info", "update_memory"}, called
    assert "store_turns=" not in source


# ---------------------------------------------------------------------------
# Static shape of the module
# ---------------------------------------------------------------------------


def test_turns_module_is_loaded_by_path_and_reads_no_environment() -> None:
    import ast

    source = TURNS_MODULE.read_text(encoding="utf-8")
    ast.parse(source, feature_version=(3, 8))
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module]
            for name in names:
                top = (name or "").split(".")[0]
                assert top not in ("http", "socket", "ssl", "urllib", "subprocess", "tomllib"), name
        if isinstance(node, ast.Attribute) and node.attr in ("environ", "getenv"):
            raise AssertionError(f"environment read at line {node.lineno}")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            assert node.func.id != "print", node.lineno
    hook_source = (
        REPO_ROOT / "plugins" / "kagura-memory" / "hooks" / "kagura_guardrails.py"
    ).read_text(encoding="utf-8")
    assert "import _turns" not in hook_source and "from _turns" not in hook_source
    assert '_load_sibling("_turns.py"' in hook_source


def test_tool_events_never_load_the_turns_module(
    hook_module: ModuleType, call_main: Callable[..., HookResult], monkeypatch: pytest.MonkeyPatch
) -> None:
    loaded: list[str] = []
    original = hook_module._load_sibling

    def spy(filename: str, module_name: str) -> Any:
        loaded.append(filename)
        return original(filename, module_name)

    monkeypatch.setattr(hook_module, "_load_sibling", spy)
    call_main(
        {
            "hook_event_name": "PreToolUse",
            "session_id": "s",
            "tool_name": "Bash",
            "tool_input": {"command": "ls"},
        }
    )
    assert loaded == []
