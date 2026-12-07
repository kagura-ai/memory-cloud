"""Stored conversation turns from the Codex hooks (#3124).

Codex has no transcript format a hook may rely on (its hooks reference: "the
transcript format isn't a stable interface"), so the turn comes from two
documented fields: ``UserPromptSubmit``'s ``prompt`` (kept on disk for the
running turn only while the session sends turns) and ``Stop``'s
``last_assistant_message``, matched by ``turn_id``. Both handlers run the real
``plugins/kagura-memory/hooks/hooks.json`` command under ``sh -c`` with the
``fixtures/codex/turns`` payloads.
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
            ["sh", "-c", codex_command(body["hook_event_name"], env=cenv.env)],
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
    return sorted(cenv.data_dir.glob("guardrails/state/*/turns/prompt-*"))


# ---------------------------------------------------------------------------


REQUIRED = {
    "user_prompt_submit": {"prompt"},
    "stop": {"stop_hook_active", "last_assistant_message"},
}


@pytest.mark.parametrize("name", sorted(REQUIRED))
def test_fixture_carries_the_documented_codex_fields(name: str) -> None:
    body = fixture(name)
    common = {"session_id", "turn_id", "transcript_path", "cwd", "model", "permission_mode"}
    assert common | REQUIRED[name] | {"hook_event_name"} <= set(body)
    assert "agent_id" not in body


def test_turn_handlers_are_async_without_a_matcher() -> None:
    data = json.loads(CODEX_HOOKS_JSON.read_text(encoding="utf-8"))
    for event in ("UserPromptSubmit", "Stop"):
        (group,) = data["hooks"][event]
        assert "matcher" not in group
        (handler,) = group["hooks"]
        assert handler["async"] is True and handler["timeout"] == 10
        assert handler["commandWindows"] == "exit 0"


def test_store_turns_on_sends_the_prompt_with_the_reply(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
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
    assert prompt_files(cenv) == [], "the prompt is removed once its turn is sent"


def test_input_given_while_the_turn_runs_joins_the_turn(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("user_prompt_submit"))
    run(fixture("user_prompt_submit", prompt="Use pytest parametrize."))
    run(fixture("stop"))
    (write,) = server.writes_made()
    assert write["content"] == (
        f"User:\n{PROMPT}\n\nUse pytest parametrize.\n\nAssistant:\n{REPLY}"
    )


def test_a_new_turn_drops_the_previous_turns_prompt(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("user_prompt_submit"))
    run(fixture("user_prompt_submit", turn_id="turn-2", prompt="Next question."))
    assert len(prompt_files(cenv)) == 1
    run(fixture("stop"))  # turn 1's prompt is gone: nothing to send
    run(fixture("stop", turn_id="turn-2", last_assistant_message="Answer two."))
    assert [w["external_id"] for w in server.writes_made()] == [f"{SESSION_ID}:turn-2"]


def test_a_stop_refusal_ends_sending_and_keeps_no_prompt(
    cenv: CodexEnv, run: Callable[..., HookResult], stub_server: StubServer
) -> None:
    cenv.write_config_toml(toml_table(stub_server.url))
    off = {"status": "error", "error": "conflict", "reason": "store_turns_off", "message": "x"}
    server = TurnServer(stub_server, writes=[off])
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
    assert_silent(run(fixture("user_prompt_submit")))
    assert prompt_files(cenv) == [], "a prompt is never written for a context that did not opt in"
    assert_silent(run(fixture("stop")))
    assert_silent(run(fixture("user_prompt_submit", turn_id="turn-2")))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]


def test_an_unreachable_server_keeps_no_prompt(
    cenv: CodexEnv, run: Callable[..., HookResult]
) -> None:
    assert_silent(run(fixture("user_prompt_submit")))
    assert prompt_files(cenv) == []
    assert_silent(run(fixture("stop")))


def test_a_stop_without_a_kept_prompt_makes_no_request(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    assert_silent(run(fixture("stop")))
    assert server.calls() == []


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
    assert_silent(run(fixture("user_prompt_submit", **change)))
    assert server.calls() == [] and prompt_files(cenv) == []


def test_unconfigured_plugin_makes_no_request(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    (cenv.data_dir / "config.json").unlink()
    assert_silent(run(fixture("user_prompt_submit")))
    assert_silent(run(fixture("stop")))
    assert server.calls() == []


def test_a_null_reply_sends_nothing(
    cenv: CodexEnv, run: Callable[..., HookResult], server: TurnServer
) -> None:
    run(fixture("user_prompt_submit"))
    assert_silent(run(fixture("stop", last_assistant_message=None)))
    assert server.writes_made() == []
    assert prompt_files(cenv) == []
