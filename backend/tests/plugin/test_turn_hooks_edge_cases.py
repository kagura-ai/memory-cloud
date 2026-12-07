"""Edge cases of the turn hooks found in review (#3124).

Each test names the failure it pins: a queued prompt taking the stopping turn's
reply, a write that failed on the server counted as answered, a lost turn
after a lock wait, a one-slot retry queue, a Codex prompt deleted before its
turn was sent, a transcript that changed format mid-session, shell-mode
output read as the user's words, a lone surrogate in the transcript.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from tests.plugin.conftest import PluginEnv, RunHook, StubServer
from tests.plugin.test_turn_hooks_claude import (
    SESSION_ID,
    TurnServer,
    append_lines,
    assert_silent,
    human,
    said,
    stop_body,
    transcript_copy,
    turns_dir,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX-only hook")

P3 = "7e3ad5bd-3333-4c3d-9e2f-000000000003"
P4 = "7e3ad5bd-7777-4c3d-9e2f-000000000007"
P5 = "7e3ad5bd-8888-4c3d-9e2f-000000000008"
UNKNOWN_WRITE = {
    "status": "error",
    "error": "internal_error",
    "message": "x",
    "cause": "internal_error",
    "retryable": False,
    "outcome": "unknown",
}


def _server(plugin_env: PluginEnv, stub: StubServer, **kw: Any) -> TurnServer:
    plugin_env.env["CLAUDE_PLUGIN_OPTION_SERVER_URL"] = stub.url
    return TurnServer(stub, **kw)


# 1. ------------------------------------------------------------------------


def test_a_queued_prompt_does_not_take_the_stopping_turns_reply(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Prompt 4 is already in the transcript when turn 3's Stop runs: turn 3 is sent
    with its own reply, keyed by its prompt id; prompt 4 is not sent with reply 3."""
    server = _server(plugin_env, stub_server)
    transcript = transcript_copy(plugin_env)
    append_lines(transcript, human("A queued question.", P4))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P3)))
    (write,) = server.writes_made()
    assert write["external_id"] == f"{SESSION_ID}:{P3}"
    assert write["content"].startswith("User:\nWhat does the new helper return?\n")
    assert "A queued question." not in write["content"]


# 3. ------------------------------------------------------------------------


def test_a_write_the_server_could_not_finish_is_retried(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """An isError reply with ``outcome: unknown`` is not an answer: the turn stays
    pending and is sent again at the next Stop."""
    server = _server(plugin_env, stub_server, writes=[UNKNOWN_WRITE])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    append_lines(transcript, human("Next?", P4), said("Done."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P4, last_assistant_message="Done.")))
    ids = [w["external_id"] for w in server.writes_made()]
    assert ids == [f"{SESSION_ID}:{P3}", f"{SESSION_ID}:{P3}", f"{SESSION_ID}:{P4}"]


# 5. ------------------------------------------------------------------------


def test_every_unanswered_turn_is_retried(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Turns 3 and 4 both get no answer; the third Stop sends both before turn 5."""
    server = _server(plugin_env, stub_server, writes=[502, 502, 502])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    append_lines(transcript, human("Four?", P4), said("Four."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P4, last_assistant_message="Four.")))
    append_lines(transcript, human("Five?", P5), said("Five."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P5, last_assistant_message="Five.")))
    sent = [w["external_id"].split(":", 1)[1] for w in server.writes_made()]
    assert sent[-3:] == [P3, P4, P5], sent
    assert not list(turns_dir(plugin_env).glob("pending-*"))


def test_a_failed_read_keeps_the_turn_for_the_next_stop(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server, info_status=500)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert server.writes_made() == []
    server.info_status = 200
    append_lines(transcript, human("Next?", P4), said("Done."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P4, last_assistant_message="Done.")))
    ids = [w["external_id"].split(":", 1)[1] for w in server.writes_made()]
    assert ids == [P3, P4]


# 4. ------------------------------------------------------------------------


def test_a_stop_that_cannot_get_the_lock_leaves_its_turn_pending(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, hook_module: Any
) -> None:
    import fcntl

    server = _server(plugin_env, stub_server)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))  # creates the state and the lock file
    lock = turns_dir(plugin_env) / "lock"
    append_lines(transcript, human("Next?", P4), said("Done."))
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        env = {**plugin_env.env}
        result = run_hook(
            stop_body(transcript, prompt_id=P4, last_assistant_message="Done."), env=env
        )
        assert_silent(result)
    finally:
        os.close(fd)
    assert [w["external_id"] for w in server.writes_made()] == [f"{SESSION_ID}:{P3}"]
    assert list(turns_dir(plugin_env).glob("pending-*")), "the turn waits for the next Stop"
    append_lines(transcript, human("Five?", P5), said("Five."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P5, last_assistant_message="Five.")))
    sent = [w["external_id"].split(":", 1)[1] for w in server.writes_made()]
    assert sent == [P3, P4, P5]


# 6. ------------------------------------------------------------------------


# 7. ------------------------------------------------------------------------


def test_a_transcript_upgraded_mid_session_keeps_its_turn_keys(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Lines from a Claude Code without ``origin`` / ``promptId``, then lines from one
    with them: the later turn is keyed by its own prompt id, never by a position that
    restarts and overwrites an earlier stored turn."""
    server = _server(plugin_env, stub_server)
    path = plugin_env.root / "projects" / f"{SESSION_ID}.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    old = [
        {
            "type": "user",
            "uuid": f"00000000-0000-4000-9000-00000000000{i}",
            "message": {"role": "user", "content": f"old question {i}"},
        }
        for i in (1, 2)
    ]
    append_lines(path, old[0], said("old answer 1"), old[1], said("old answer 2"))
    assert_silent(run_hook(stop_body(path, prompt_id=None, last_assistant_message="old answer 2")))
    append_lines(path, human("new question", P4), said("new answer"))
    assert_silent(run_hook(stop_body(path, prompt_id=P4, last_assistant_message="new answer")))
    first, second = server.writes_made()
    assert first["external_id"] == f"{SESSION_ID}:{old[1]['uuid']}"
    assert second["external_id"] == f"{SESSION_ID}:{P4}"
    assert second["content"] == "User:\nnew question\n\nAssistant:\nnew answer"


# 8. ------------------------------------------------------------------------


def test_shell_mode_lines_are_not_the_users_words(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server)
    path = plugin_env.root / "projects" / f"{SESSION_ID}.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    append_lines(
        path,
        {
            "type": "user",
            "uuid": "00000000-0000-4000-9000-000000000001",
            "message": {"role": "user", "content": "a question"},
        },
        said("an answer"),
        {
            "type": "user",
            "uuid": "00000000-0000-4000-9000-000000000002",
            "message": {"role": "user", "content": "<bash-input>cat secrets.env</bash-input>"},
        },
        {
            "type": "user",
            "uuid": "00000000-0000-4000-9000-000000000003",
            "message": {
                "role": "user",
                "content": "<bash-stdout>TOKEN=abc</bash-stdout><bash-stderr></bash-stderr>",
            },
        },
    )
    assert_silent(run_hook(stop_body(path, prompt_id=None, last_assistant_message="an answer")))
    (write,) = server.writes_made()
    assert write["content"] == "User:\na question\n\nAssistant:\nan answer"
    assert "TOKEN" not in json.dumps(server.writes_made())


# 10. -----------------------------------------------------------------------


def test_a_lone_surrogate_does_not_drop_the_turn(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server)
    transcript = transcript_copy(plugin_env)
    with transcript.open("a", encoding="utf-8") as fh:
        fh.write(
            '{"type":"user","origin":{"kind":"human"},"promptId":"' + P4 + '",'
            '"message":{"role":"user","content":"broken \\ud800 text"}}\n'
        )
        fh.write(
            '{"type":"assistant","message":{"content":[{"type":"text","text":"ok \\udfff"}]}}\n'
        )
    assert_silent(run_hook(stop_body(transcript, prompt_id=P4, last_assistant_message="ok")))
    (write,) = server.writes_made()
    assert write["external_id"] == f"{SESSION_ID}:{P4}"
    assert write["content"].startswith("User:\nbroken ")


def test_state_write_survives_a_lone_surrogate(tmp_path: Path, hook_module: Any) -> None:
    from tests.plugin.test_turn_hooks_claude import load_turns

    turns = load_turns()

    class _Config:
        context_id = "550e8400-e29b-41d4-a716-446655440000"
        guardrails_dir = str(tmp_path / "guardrails")

    state = turns.TurnState(hook_module, _Config(), SESSION_ID)
    assert state.ready()
    assert state.write("probe", {"text": "a\ud800b"})
