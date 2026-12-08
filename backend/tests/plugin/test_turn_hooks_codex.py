"""Stored conversation turns from the Codex hooks (#3124).

Codex has no transcript format a hook may rely on (its hooks reference: "the
transcript format isn't a stable interface"), so the turn comes from two
documented fields: ``UserPromptSubmit``'s ``prompt`` (kept on disk for the
turn only while the session sends turns) and ``Stop``'s
``last_assistant_message``, matched by ``turn_id``. The setting is read by a
``SessionStart`` handler of its own (``--turns``), so ``UserPromptSubmit``
stays local. All three run synchronously: Codex before 0.148.0 skips async
hooks. Every handler runs the real ``plugins/kagura-memory/hooks/hooks.json``
command under ``sh -c`` with the ``fixtures/codex/turns`` payloads.
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.plugin.conftest import (
    CANARY_KEY,
    CONTEXT_ID,
    HookResult,
    StubServer,
    free_closed_port,
)
from tests.plugin.test_guardrail_hooks_codex import (
    BEARER_VAR,
    CODEX_HOOKS_JSON,
    CODEX_PLUGIN_ROOT,
    CodexEnv,
    codex_command,
    toml_table,
)
from tests.plugin.test_turn_hooks_claude import BLOCK_ON, TurnServer

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX-only hook")

FIXTURES = Path(__file__).parent / "fixtures" / "codex" / "turns"
SESSION_ID = "019a2b3c-4d5e-7f80-9a1b-2c3d4e5f6071"
TURN_ID = "019a2b3c-4d5e-7f80-9a1b-2c3d4e5f6072"
PROMPT = "Add a test for the parser."
REPLY = "Added tests/test_parser.py with three cases."


def fixture(name: str, **extra: Any) -> dict[str, Any]:
    body = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    body.update(extra)
    return body


@pytest.fixture
def cenv(tmp_path: Path) -> CodexEnv:
    data_dir = tmp_path / "plugins-data" / "kagura-memory-kagura-memory-cloud"
    project_dir = tmp_path / "project"
    home = tmp_path / "home"
    codex_home = home / ".codex"
    for path in (data_dir, project_dir, home, codex_home):
        path.mkdir(mode=0o700, parents=True)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(home),
        "LANG": "C.UTF-8",
        "PLUGIN_ROOT": str(CODEX_PLUGIN_ROOT),
        "CLAUDE_PLUGIN_ROOT": str(CODEX_PLUGIN_ROOT),
        "PLUGIN_DATA": str(data_dir),
        "CLAUDE_PLUGIN_DATA": str(data_dir),
        "CODEX_HOME": str(codex_home),
        BEARER_VAR: CANARY_KEY,
    }
    out = CodexEnv(root=tmp_path, data_dir=data_dir, project_dir=project_dir, home=home, env=env)
    out.codex_home = codex_home
    out.write_config_json()
    out.write_config_toml(toml_table(f"http://127.0.0.1:{free_closed_port()}/mcp/w/x"))
    return out


@pytest.fixture
def run(cenv: CodexEnv) -> Callable[[dict[str, Any]], HookResult]:
    def _run(body: dict[str, Any]) -> HookResult:
        proc = subprocess.run(
            [
                "sh",
                "-c",
                codex_command(
                    body["hook_event_name"],
                    env=cenv.env,
                    turns=body["hook_event_name"] == "SessionStart",
                ),
            ],
            input=json.dumps(body).encode("utf-8"),
            capture_output=True,
            cwd=cenv.project_dir,
            env=cenv.env,
            check=False,
            timeout=30,
        )
        return HookResult(
            proc.returncode,
            proc.stdout.decode("utf-8", "replace"),
            proc.stderr.decode("utf-8", "replace"),
        )

    return _run


@pytest.fixture
def server(stub_server: StubServer, cenv: CodexEnv) -> Iterator[TurnServer]:
    cenv.write_config_toml(toml_table(stub_server.url))
    yield TurnServer(stub_server)


def assert_silent(result: HookResult) -> None:
    assert result.returncode == 0, result.stderr
    assert result.stdout == "", result.stdout
    for secret in (CANARY_KEY, "127.0.0.1", PROMPT, REPLY):
        assert secret not in result.stderr, secret


def prompt_files(cenv: CodexEnv) -> list[Path]:
    return sorted(cenv.data_dir.glob("guardrails/state/*/turns/turn-*"))


# ---------------------------------------------------------------------------


REQUIRED = {
    "session_start": {"source"},
    "user_prompt_submit": {"prompt", "turn_id"},
    "stop": {"stop_hook_active", "last_assistant_message", "turn_id"},
}


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_fixture_carries_the_documented_codex_fields(name: str) -> None:
    body = fixture(name)
    common = {"session_id", "transcript_path", "cwd", "model", "permission_mode"}
    assert common | REQUIRED[name] | {"hook_event_name"} <= set(body)
    assert "agent_id" not in body


def test_turn_handlers_are_synchronous_without_a_matcher() -> None:
    """Codex 0.145.0 to 0.147.x skip an async hook ("async hooks are not supported
    yet", ``hooks/src/engine/discovery.rs``); 0.148.0 runs them. The turn handlers are
    synchronous so they run on every Codex with plugin hooks."""
    data = json.loads(CODEX_HOOKS_JSON.read_text(encoding="utf-8"))
    for event in ("UserPromptSubmit", "Stop"):
        (group,) = data["hooks"][event]
        assert "matcher" not in group
        (handler,) = group["hooks"]
        assert "async" not in handler and handler["timeout"] == 5
        assert handler["commandWindows"] == "exit 0"
    turns = [
        h for h in data["hooks"]["SessionStart"][0]["hooks"] if h["command"].endswith(" --turns")
    ]
    assert len(turns) == 1 and "async" not in turns[0] and turns[0]["timeout"] == 5


def test_store_turns_on_sends_the_prompt_with_the_reply(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    assert_silent(run(fixture("session_start")))
    assert_silent(run(fixture("user_prompt_submit")))
    assert len(prompt_files(cenv)) == 1
    assert_silent(run(fixture("stop")))
    assert [c["name"] for c in server.calls()] == ["get_context_info", "update_memory"]
    (write,) = server.writes_made()
    assert write == {
        "context_id": CONTEXT_ID,
        "external_id": f"{SESSION_ID}:{TURN_ID}",
        "type": "conversation",
        "summary": f"Conversation turn: {PROMPT}",
        "content": f"User:\n{PROMPT}\n\nAssistant:\n{REPLY}",
    }
    assert server.stub.requests[1].headers["Authorization"] == "Bearer " + CANARY_KEY
    (kept,) = prompt_files(cenv)
    # Kept with its reply for a while (#3130: SENT_KEEP_S), so a continuation adds to it.
    data = json.loads(kept.read_text(encoding="utf-8"))
    assert data["status"] == "sent" and isinstance(data["sent_at"], float)
    run(fixture("user_prompt_submit", turn_id="turn-2", prompt="Next question."))
    assert len(prompt_files(cenv)) == 1, "the next prompt removes the sent turn"


def test_input_given_while_the_turn_runs_joins_the_turn(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("user_prompt_submit", prompt="Use pytest parametrize."))
    run(fixture("stop"))
    (write,) = server.writes_made()
    assert write["content"] == (
        f"User:\n{PROMPT}\n\nUse pytest parametrize.\n\nAssistant:\n{REPLY}"
    )


def test_user_prompt_submit_makes_no_request(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    """UserPromptSubmit runs before the prompt is sent: local work only."""
    assert_silent(run(fixture("user_prompt_submit")))
    assert server.calls() == [] and prompt_files(cenv) == []


def test_a_stop_refusal_ends_sending_and_keeps_no_prompt(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    off = {"status": "error", "error": "conflict", "reason": "store_turns_off", "message": "x"}
    server = TurnServer(stub_server, writes=[off])
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    run(fixture("user_prompt_submit", turn_id="turn-2", prompt="Next question."))
    run(fixture("stop", turn_id="turn-2", last_assistant_message="Answer two."))
    assert [c["name"] for c in server.calls()] == ["get_context_info", "update_memory"]
    assert prompt_files(cenv) == []


# ---------------------------------------------------------------------------
# Must not send (and must not keep the prompt)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "block",
    [None, {**BLOCK_ON, "send": False, "reason": "deployment"}],
    ids=["no-block", "paused"],
)
def test_no_block_keeps_no_prompt_and_sends_nothing(
    cenv: CodexEnv,
    run: Callable[..., HookResult],
    stub_server: StubServer,
    block: dict[str, Any] | None,
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server, block=block)
    assert_silent(run(fixture("session_start")))
    assert_silent(run(fixture("user_prompt_submit")))
    assert prompt_files(cenv) == [], "a prompt is never written for a context that did not opt in"
    assert_silent(run(fixture("stop")))
    assert_silent(run(fixture("user_prompt_submit", turn_id="turn-2")))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]


def test_an_unreachable_server_keeps_no_prompt(
    cenv: CodexEnv, run: Callable[..., HookResult]
) -> None:
    assert_silent(run(fixture("session_start")))
    assert_silent(run(fixture("user_prompt_submit")))
    assert prompt_files(cenv) == []
    assert_silent(run(fixture("stop")))


def test_a_stop_without_a_kept_prompt_writes_nothing(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    """No SessionStart read (it failed): Stop reads the setting for the next turns and
    writes nothing, since no prompt was kept for this one."""
    assert_silent(run(fixture("stop")))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]
    assert_silent(run(fixture("user_prompt_submit", turn_id="turn-2")))
    assert len(prompt_files(cenv)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"agent_id": "019a-agent", "agent_type": "explorer"},
        {"turn_id": "bad turn id"},
        {"session_id": "../x"},
        {"prompt": "   "},
    ],
    ids=["subagent", "bad-turn-id", "bad-session-id", "blank-prompt"],
)
def test_odd_prompt_events_make_no_request(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer, change: dict[str, Any]
) -> None:
    run(fixture("session_start"))
    assert_silent(run(fixture("user_prompt_submit", **change)))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]
    assert prompt_files(cenv) == []


def test_unconfigured_plugin_makes_no_request(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    (cenv.data_dir / "config.json").unlink()
    assert_silent(run(fixture("session_start")))
    assert_silent(run(fixture("user_prompt_submit")))
    assert_silent(run(fixture("stop")))
    assert server.calls() == []


def test_a_null_reply_sends_nothing(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    assert_silent(run(fixture("stop", last_assistant_message=None)))
    assert server.writes_made() == []


# ---------------------------------------------------------------------------
# Review edge cases: a kept turn survives the next prompt and a failed send
# ---------------------------------------------------------------------------


def test_codex_prompt_of_the_previous_turn_survives_the_next_prompt(
    cenv: CodexEnv,
    run: Callable[..., HookResult],
    stub_server: StubServer,
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server)
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("user_prompt_submit", turn_id="turn-2", prompt="Next question."))
    run(fixture("stop"))  # turn 1 stops after turn 2's prompt arrived
    run(fixture("stop", turn_id="turn-2", last_assistant_message="Answer two."))
    ids = [w["external_id"].split(":", 1)[1] for w in server.writes_made()]
    assert ids == [fixture("stop")["turn_id"], "turn-2"]


def test_codex_turn_survives_a_failed_send_and_is_replaced_by_a_continuation(
    cenv: CodexEnv,
    run: Callable[..., HookResult],
    stub_server: StubServer,
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server, writes=[502])
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))  # no answer
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Also added a fixture."))
    first, second = server.writes_made()
    assert first["external_id"] == second["external_id"]
    # Codex 0.145.0 core/src/session/turn.rs: a blocking Stop hook continues the same
    # turn loop (same turn_context.sub_id = turn_id, stop_hook_active = true), so the
    # turn holds both replies.
    assert second["content"].endswith(f"Assistant:\n{REPLY}\n\nAlso added a fixture.")


def test_a_continuation_after_a_sent_turn_keeps_the_first_reply(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Second reply."))
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Second reply."))
    first, second = server.writes_made()
    assert first["external_id"] == second["external_id"]
    assert second["content"] == f"User:\n{PROMPT}\n\nAssistant:\n{REPLY}\n\nSecond reply."


def test_a_resumed_session_reads_the_setting_again(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    """Turned on in the web UI between two runs of a session: the resume reads it."""
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server, block=None)
    run(fixture("session_start"))
    server.block = BLOCK_ON
    run(fixture("session_start", source="resume"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    assert [c["name"] for c in server.calls()] == [
        "get_context_info",
        "get_context_info",
        "update_memory",
    ]


def test_a_failed_read_at_resume_forgets_the_old_decision(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server)
    run(fixture("session_start"))
    server.info_status = 500
    run(fixture("session_start", source="resume"))
    run(fixture("user_prompt_submit"))
    assert prompt_files(cenv) == [], "no decision: nothing is kept"


def test_a_failed_read_is_not_repeated_at_every_stop(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    """The synchronous Stop reads the setting itself only when SessionStart could not,
    and not again within READ_RETRY_S of a failed read."""
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server, info_status=500)
    run(fixture("session_start"))
    run(fixture("stop"))
    run(fixture("stop", turn_id="turn-2"))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]
    server.info_status = 200
    run(fixture("session_start", source="resume"))  # a session start always reads
    assert len(server.calls()) == 2


# ---------------------------------------------------------------------------
# #3130: a sent turn's text stays SENT_KEEP_S (600 s), then only a stub
# ---------------------------------------------------------------------------


def _age_sent_turn(path: Path, seconds: float, *, legacy: bool = False) -> None:
    data = json.loads(path.read_text(encoding="utf-8"))
    if legacy:
        data.pop("sent_at", None)
    else:
        data["sent_at"] = data["sent_at"] - seconds
    path.write_text(json.dumps(data), encoding="utf-8")


def _is_stub(path: Path) -> bool:
    raw = path.read_text(encoding="utf-8")
    return json.loads(raw) == {"turn_id": TURN_ID, "status": "sent"} and PROMPT not in raw


def test_a_continuation_past_the_keep_window_is_not_sent_and_the_text_goes(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    (kept,) = prompt_files(cenv)
    _age_sent_turn(kept, 601)
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Late reply."))
    assert len(server.writes_made()) == 1
    assert _is_stub(kept)


def test_input_past_the_keep_window_does_not_join_the_sent_turn(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    (kept,) = prompt_files(cenv)
    _age_sent_turn(kept, 601)
    run(fixture("user_prompt_submit", prompt="Late input."))
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Second reply."))
    assert len(server.writes_made()) == 1
    assert _is_stub(kept)
    assert "Late input." not in kept.read_text(encoding="utf-8")


@pytest.mark.parametrize("legacy", [False, True])
def test_another_session_start_scrubs_an_ended_sessions_sent_text(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer, legacy: bool
) -> None:
    """The last turn of a session gets no next prompt; a later session start of any
    session rewrites it as a stub. A file an older plugin wrote has no sent_at."""
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    (kept,) = prompt_files(cenv)
    _age_sent_turn(kept, 601, legacy=legacy)
    run(fixture("session_start", session_id="019a2b3c-4d5e-7f80-9a1b-2c3d4e5f6099"))
    # Guard not vacuous: the scrub came from the other session's start.
    assert len(list(cenv.data_dir.glob("guardrails/state/*/turns"))) == 2
    assert _is_stub(kept)


def test_a_session_start_keeps_a_sent_turn_inside_the_keep_window(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    (kept,) = prompt_files(cenv)
    run(fixture("session_start", session_id="019a2b3c-4d5e-7f80-9a1b-2c3d4e5f6099"))
    assert PROMPT in kept.read_text(encoding="utf-8")


def test_each_send_restarts_the_keep_window(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    """A continuation sent at minute 9 keeps the turn's text 10 more minutes."""
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    (kept,) = prompt_files(cenv)
    _age_sent_turn(kept, 540)
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Second reply."))
    _age_sent_turn(kept, 540)
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Third reply."))
    writes = server.writes_made()
    assert len(writes) == 3
    assert writes[-1]["content"].endswith("Second reply.\n\nThird reply.")


def test_an_unanswered_continuation_keeps_the_window(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    """A continuation of a sent turn that gets no answer stays pending with the
    turn's sent_at, so the scrub still removes its text after the window."""
    cenv.write_config_toml(toml_table(stub_server.url))
    server = TurnServer(stub_server, writes=[None, 502])
    run(fixture("session_start"))
    run(fixture("user_prompt_submit"))
    run(fixture("stop"))
    run(fixture("stop", stop_hook_active=True, last_assistant_message="Second reply."))
    (kept,) = prompt_files(cenv)
    data = json.loads(kept.read_text(encoding="utf-8"))
    assert data["status"] == "pending" and isinstance(data["sent_at"], float)
    _age_sent_turn(kept, 601)
    run(fixture("session_start", session_id="019a2b3c-4d5e-7f80-9a1b-2c3d4e5f6099"))
    assert _is_stub(kept)
    assert len(server.writes_made()) == 2
