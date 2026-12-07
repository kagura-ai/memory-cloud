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
    BLOCK_ON,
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
    # The current turn has the budget first; the unanswered one follows.
    assert ids == [f"{SESSION_ID}:{P3}", f"{SESSION_ID}:{P4}", f"{SESSION_ID}:{P3}"]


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
    assert sent[-3:] == [P5, P4, P3], sent  # the current turn first, then oldest failure first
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
    assert ids == [P4, P3]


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
    assert sent == [P3, P5, P4]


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


# Round 2 ------------------------------------------------------------------

P1 = "7e3ad5bd-1111-4c3d-9e2f-000000000001"
PT = "7e3ad5bd-9999-4c3d-9e2f-000000000009"


def _fresh(plugin_env: PluginEnv, *lines: dict[str, Any]) -> Path:
    path = plugin_env.root / "projects" / f"{SESSION_ID}.jsonl"
    path.parent.mkdir(mode=0o700, exist_ok=True)
    path.write_text("", encoding="utf-8")
    append_lines(path, *lines)
    return path


def _image_prompt(prompt_id: str) -> dict[str, Any]:
    return {
        "type": "user",
        "origin": {"kind": "human"},
        "promptId": prompt_id,
        "message": {
            "role": "user",
            "content": [{"type": "image", "source": {"type": "base64", "data": "AAAA"}}],
        },
    }


def test_an_image_only_prompt_is_a_boundary_and_is_not_sent(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Its reply never joins the turn before it; the image turn itself has no user
    words to store and is skipped (not kept pending)."""
    server = _server(plugin_env, stub_server)
    path = _fresh(plugin_env, human("q1", P1), said("a1"))
    assert_silent(run_hook(stop_body(path, prompt_id=P1, last_assistant_message="a1")))
    append_lines(path, _image_prompt(P4), said("I see a cat."))
    assert_silent(run_hook(stop_body(path, prompt_id=P4, last_assistant_message="I see a cat.")))
    assert [w["content"] for w in server.writes_made()] == ["User:\nq1\n\nAssistant:\na1"]
    assert not list(turns_dir(plugin_env).glob("pending-*"))


def test_an_image_only_first_prompt_is_not_kept_pending(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server)
    path = _fresh(plugin_env, _image_prompt(P1), said("A cat."))
    assert_silent(run_hook(stop_body(path, prompt_id=P1, last_assistant_message="A cat.")))
    assert server.writes_made() == []
    assert not list(turns_dir(plugin_env).glob("pending-*"))


def test_an_old_format_slash_command_is_a_boundary(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server)
    u1, u2 = "00000000-0000-4000-9000-000000000001", "00000000-0000-4000-9000-000000000002"
    path = _fresh(
        plugin_env,
        {"type": "user", "uuid": u1, "message": {"role": "user", "content": "q1"}},
        said("a1"),
        {
            "type": "user",
            "uuid": u2,
            "message": {"role": "user", "content": "<command-name>/review</command-name>"},
        },
        said("reviewed"),
    )
    assert_silent(run_hook(stop_body(path, prompt_id=None, last_assistant_message="reviewed")))
    (write,) = server.writes_made()
    assert write["external_id"] == f"{SESSION_ID}:{u2}"
    assert write["content"] == "User:\n/review\n\nAssistant:\nreviewed"


def test_without_a_prompt_id_a_queued_prompt_does_not_take_the_reply(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server)
    path = _fresh(plugin_env, human("q1", P1), said("a1"), human("queued", P4))
    assert_silent(run_hook(stop_body(path, prompt_id=None, last_assistant_message="a1")))
    (write,) = server.writes_made()
    assert write["external_id"] == f"{SESSION_ID}:{P1}"
    assert write["content"] == "User:\nq1\n\nAssistant:\na1"


def test_an_auth_failure_on_the_read_ends_sending_for_the_session(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    server = _server(plugin_env, stub_server, info_status=401)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert_silent(run_hook(stop_body(transcript)))
    assert [c["name"] for c in server.calls()] == ["get_context_info"]
    decision = json.loads((turns_dir(plugin_env) / "decision").read_text(encoding="utf-8"))
    assert decision["send"] is False
    assert not list(turns_dir(plugin_env).glob("pending-*"))


@pytest.mark.parametrize("status", [401, 403])
def test_an_auth_failure_ends_sending_for_the_session(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, status: int
) -> None:
    server = _server(plugin_env, stub_server, writes=[status])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    append_lines(transcript, human("Next?", P4), said("Done."))
    assert_silent(run_hook(stop_body(transcript, prompt_id=P4, last_assistant_message="Done.")))
    assert len(server.calls("update_memory")) == 1
    assert not list(turns_dir(plugin_env).glob("pending-*"))


def test_a_send_that_always_fails_is_given_up(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """At most MAX_ATTEMPTS sends of one turn, then it is dropped."""
    from tests.plugin.test_turn_hooks_claude import load_turns

    attempts = load_turns().MAX_ATTEMPTS
    server = _server(plugin_env, stub_server, writes=[502] * 50)
    transcript = transcript_copy(plugin_env)
    for _ in range(attempts + 2):
        assert_silent(run_hook(stop_body(transcript, prompt_id=P3)))
    p3 = [w for w in server.writes_made() if w["external_id"].endswith(P3)]
    assert len(p3) == attempts
    assert not list(turns_dir(plugin_env).glob("pending-*"))


def test_pending_age_counts_from_the_first_failure(tmp_path: Path, hook_module: Any) -> None:
    from tests.plugin.test_turn_hooks_claude import load_turns

    turns = load_turns()

    class _Config:
        context_id = "550e8400-e29b-41d4-a716-446655440000"
        guardrails_dir = str(tmp_path / "guardrails")

    state = turns.TurnState(hook_module, _Config(), SESSION_ID)
    assert state.ready()
    state.add_pending(P3)
    data = state.read(state.names("pending-")[0])
    data["first"] -= turns.STALE_S + 60
    state.write(state.names("pending-")[0], data)
    state.add_pending(P3)  # a later failure keeps the first time
    assert state.pending_keys() == []


def test_temp_files_are_not_pending_entries(tmp_path: Path, hook_module: Any) -> None:
    from tests.plugin.test_turn_hooks_claude import load_turns

    turns = load_turns()

    class _Config:
        context_id = "550e8400-e29b-41d4-a716-446655440000"
        guardrails_dir = str(tmp_path / "guardrails")

    state = turns.TurnState(hook_module, _Config(), SESSION_ID)
    assert state.ready()
    tmp = Path(state.path("pending-0123456789abcdef.tmp-4242"))
    tmp.write_text('{"key": "half', encoding="utf-8")
    os.chmod(tmp, 0o600)
    assert state.names("pending-") == []
    assert state.pending_keys() == []
    assert tmp.exists(), "another process's half-written entry is left alone"


def test_a_notification_stop_sends_its_turn_once(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """Turn 3 is pending; a background task's notification (prompt id PT) joins it:
    one write of turn 3, with the final message - not a pending resend first."""
    server = _server(plugin_env, stub_server, writes=[502])
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript, prompt_id=P3)))
    append_lines(
        transcript,
        {
            "type": "user",
            "origin": {"kind": "task-notification"},
            "promptId": PT,
            "message": {"role": "user", "content": "<task-notification>t</task-notification>"},
        },
    )
    assert_silent(
        run_hook(stop_body(transcript, prompt_id=PT, last_assistant_message="All green."))
    )
    writes = server.writes_made()
    assert len(writes) == 2, [w["content"][-40:] for w in writes]
    assert writes[1]["content"].endswith("All green.")


def test_a_turn_event_keeps_the_session_state_from_being_pruned(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, hook_module: Any
) -> None:
    import time as _time

    _server(plugin_env, stub_server)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    session_dir = turns_dir(plugin_env).parent
    old = _time.time() - 8 * 86400
    os.utime(session_dir, (old, old))
    assert_silent(run_hook(stop_body(transcript)))
    hook_module.prune_state(str(plugin_env.guardrails_dir), _time.time())
    assert (session_dir / "turns" / "decision").exists()


def test_claude_session_start_reads_the_setting_again(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """A resumed session (SessionStart, source resume) reads the setting anew: turned on
    in the web UI since, its turns are sent."""
    server = _server(plugin_env, stub_server, block=None)
    transcript = transcript_copy(plugin_env)
    assert_silent(run_hook(stop_body(transcript)))
    assert server.writes_made() == []
    server.block = BLOCK_ON
    start = {"hook_event_name": "SessionStart", "session_id": SESSION_ID, "source": "resume"}
    assert_silent(run_hook(start, turns=True))
    assert_silent(run_hook(stop_body(transcript)))
    assert len(server.writes_made()) == 1


def test_waiting_for_the_setting_is_not_counted_as_an_attempt(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """An outage of the read longer than MAX_ATTEMPTS Stops does not give the turn up:
    no send was tried. It is bounded by STALE_S instead."""
    from tests.plugin.test_turn_hooks_claude import load_turns

    attempts = load_turns().MAX_ATTEMPTS
    server = _server(plugin_env, stub_server, info_status=500)
    transcript = transcript_copy(plugin_env)
    for _ in range(attempts + 1):
        assert_silent(run_hook(stop_body(transcript, prompt_id=P3)))
    (entry,) = turns_dir(plugin_env).glob("pending-*")
    assert json.loads(entry.read_text(encoding="utf-8"))["attempts"] == 0
    server.info_status = 200
    assert_silent(run_hook(stop_body(transcript, prompt_id=P3)))
    assert [w["external_id"] for w in server.writes_made()] == [f"{SESSION_ID}:{P3}"]
