"""Stored conversation turns - the kagura-memory plugin's turn hook (#3124).

Loaded by file path from ``kagura_guardrails.py`` for ``Stop`` and
``UserPromptSubmit`` events only (never imported by name: under
``python3 -I -S`` the script directory is not on ``sys.path``). The entry
script calls ``handle(core, adapter, event, env, started)``; the adapter's
``resolve(env).config`` supplies the endpoint, the credential, the context and
the data directory exactly as for the guardrails, and ``core.post_tools_call``
is the only network code.

Contract: ``docs/mcp-tools.md`` "Stored conversation turns", Hook contract.

* **Whether to send** (rule 1). ``context.store_turns`` from one
  ``get_context_info`` call per session, cached in
  ``<data>/guardrails/state/<sid16>/turns/decision`` (0600 in 0700
  directories). A turn is sent only while that block was present with
  ``send: true``; a missing block, a paused one or an error reply is cached as
  "do not send" for the session, and a failed fetch or a retryable server
  error sends nothing (it is not cached, so the next event asks again). No default context, no credential:
  nothing is read and nothing is sent.
* **What** (rule 2). The turn is what the user said and the assistant's text
  reply, unchanged: ``User:`` / ``Assistant:`` blocks, no tool calls, tool
  results, thinking, system reminders or hook-injected text. Claude Code: read
  from ``transcript_path`` at ``Stop`` (``read_claude_turns``), completed with
  ``last_assistant_message``. Codex: ``UserPromptSubmit``'s ``prompt``, kept for
  the running turn only while the session sends, plus ``Stop``'s
  ``last_assistant_message``.
* **How** (rule 3). Every send is ``update_memory(external_id=
  "<session id>:<turn>")``: the upsert creates the turn on the first call and
  replaces it on a later one, so a call whose answer was lost, or a turn that
  grew (a stop-hook continuation, a background task's report), never leaves
  a duplicate. ``remember`` takes no ``external_id``.
* **Stop rules** (rule 4). ``store_turns_off``, ``store_turns_paused`` or a
  ``turn_memories`` / ``turns_per_day`` quota error: the decision becomes "do
  not send" for the rest of the session. Any other refusal drops that turn.
* **Never changes the setting** (rule 5): the only tools called are
  ``get_context_info`` and ``update_memory``.

Nothing is printed on stdout; stderr gets at most one line naming a stage,
never turn text, a credential or a URL.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
from typing import Any

# One turn's content (user + assistant text). The server refuses a memory over
# 1,000,000 characters; a turn above this cap is not sent at all (it would not
# be the turn "unchanged" if it were cut).
TURN_CONTENT_CAP_CHARS = 200_000
# A transcript larger than this is not read (the turn is not sent).
TRANSCRIPT_CAP_BYTES = 256 * 1024 * 1024
STATE_FILE_CAP_BYTES = 4 * TURN_CONTENT_CAP_CHARS + 64 * 1024
SUMMARY_OPENING_CHARS = 120
SUMMARY_HEAD = "Conversation turn"

# Whole invocation, inside the 10 s timeout of the Codex handlers (Claude Code
# does not enforce a timeout on an async hook; the same bound applies).
TURN_BUDGET_S = 9.0
LOCK_WAIT_S = 2.0
LOCK_POLL_S = 0.05
INFO_DEADLINE_S = 4.0
WRITE_DEADLINE_S = 8.0
MIN_CALL_S = 0.5

# Session and turn ids reach a file name only hashed, and the server's
# external_id (at most 255 characters) as "<session>:<turn>".
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
TYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STOP_QUOTA_TYPES = ("turn_memories", "turns_per_day")

# Claude Code transcript lines that are not the conversation: sub-agent lines,
# injected skill bodies and reminders, compaction summaries (a copy of earlier
# turns), lines shown in the transcript view only.
SKIP_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")
_HARNESS_BLOCKS = re.compile(
    r"<(system-reminder|command-[a-z]+|local-command-[a-z]+|task-notification)>.*?</\1>", re.S
)
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]]*\]")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handle(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """One ``Stop`` / ``UserPromptSubmit`` event; never raises, never prints on stdout."""
    try:
        name = event.get("hook_event_name")
        client = getattr(adapter, "client", None)
        if client == "claude" and name == "Stop":
            _claude_stop(core, adapter, event, env, started)
        elif client == "codex" and name == "UserPromptSubmit":
            _codex_prompt(core, adapter, event, env, started)
        elif client == "codex" and name == "Stop":
            _codex_stop(core, adapter, event, env, started)
    except Exception as exc:  # noqa: BLE001 - fail open, name the stage only
        core._debug("turns unhandled " + type(exc).__name__)


def valid_id(value: Any) -> str | None:
    return value if isinstance(value, str) and ID_RE.match(value) else None


# ---------------------------------------------------------------------------
# Per-session state: state/<sid16>/turns/
# ---------------------------------------------------------------------------


class TurnState:
    """``decision``, ``last``, ``pending``, ``prompt-<turn16>`` and ``lock``, all 0600."""

    def __init__(self, core: Any, config: Any, session_id: str) -> None:
        self.core = core
        self.context_id = config.context_id
        self.state = core.State(config.guardrails_dir, session_id, None)
        self.dir = os.path.join(self.state.session_dir, "turns")

    def ready(self) -> bool:
        return bool(self.state.ensure_private(self.dir))

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def read(self, name: str) -> dict[str, Any] | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(self.path(name), flags)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > STATE_FILE_CAP_BYTES:
                return None
            if os.name == "posix" and (st.st_uid != os.getuid() or st.st_mode & 0o077):
                return None
            raw = os.read(fd, STATE_FILE_CAP_BYTES + 1)
        except OSError:
            return None
        finally:
            os.close(fd)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def write(self, name: str, data: dict[str, Any]) -> bool:
        payload = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
            "utf-8"
        )
        return bool(self.core.write_private_file(self.path(name), payload))

    def remove(self, name: str) -> None:
        try:
            os.unlink(self.path(name))
        except OSError:
            pass  # usually absent; nothing else depends on the removal

    def remove_prompts(self, keep: str | None = None) -> None:
        try:
            names = os.listdir(self.dir)
        except OSError:
            return
        for entry in names:
            if entry.startswith("prompt-") and entry != keep:
                self.remove(entry)

    def lock(self, deadline: float) -> int | None:
        """An exclusive ``flock`` on ``lock``, waited for until ``deadline``; ``None`` = none."""
        try:
            import fcntl  # noqa: F401 - availability probe; core._try_lock does the locking
        except ImportError:  # no flock (win32): no turn is sent
            return None
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path("lock"), flags, 0o600)
        except OSError:
            return None
        while True:
            if self.core._try_lock(fd):
                return fd
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(LOCK_POLL_S)


def _locked_state(core: Any, adapter: Any, env: Any, session_id: str, started: float) -> Any:
    """``(config, state, lock_fd, deadline)`` or ``None`` when the plugin is not configured."""
    config = adapter.resolve(env).config
    if config is None:
        return None
    state = TurnState(core, config, session_id)
    if not state.ready():
        core._debug("turns state dir")
        return None
    deadline = started + TURN_BUDGET_S
    fd = state.lock(min(deadline, time.monotonic() + LOCK_WAIT_S))
    if fd is None:
        core._debug("turns lock")
        return None
    return config, state, fd, deadline


# ---------------------------------------------------------------------------
# Rule 1: the session's decision
# ---------------------------------------------------------------------------


def decision_from_reply(payload: dict[str, Any], context_id: str) -> dict[str, Any]:
    """``{"context_id", "send", "type"}`` from a ``get_context_info`` reply.

    ``send`` is true only for a success reply about this context whose
    ``context.store_turns`` block is present with ``send: true`` and a usable
    ``type``; anything else - no block (the context does not store turns, an
    older server, the Google / Microsoft 365 view), a paused block, an error
    reply - is "do not send".
    """
    out: dict[str, Any] = {"context_id": context_id, "send": False, "type": None}
    if payload.get("status") != "success":
        return out
    context = payload.get("context")
    if not isinstance(context, dict) or context.get("id") != context_id:
        return out
    block = context.get("store_turns")
    if not isinstance(block, dict) or block.get("send") is not True:
        return out
    turn_type = block.get("type")
    if not isinstance(turn_type, str) or not TYPE_RE.match(turn_type):
        return out
    out["send"] = True
    out["type"] = turn_type
    return out


def session_decision(
    core: Any,
    adapter: Any,
    env: Any,
    config: Any,
    state: TurnState,
    deadline: float,
    may_fetch: bool,
) -> dict[str, Any] | None:
    """The cached decision, else (``may_fetch``) one ``get_context_info`` call; ``None`` = unknown."""
    cached = state.read("decision")
    if (
        cached is not None
        and cached.get("context_id") == config.context_id
        and isinstance(cached.get("send"), bool)
    ):
        return cached
    if not may_fetch:
        return None
    remaining = deadline - time.monotonic()
    if remaining < MIN_CALL_S:
        return None
    payload, stage = call_tool(
        core,
        adapter,
        env,
        config,
        "get_context_info",
        {"context_id": config.context_id, "include_details": False},
        min(INFO_DEADLINE_S, remaining),
    )
    if payload is None:
        core._debug("turns " + stage)
        return None
    decision = decision_from_reply(payload, config.context_id)
    if not transient_error(payload):
        state.write("decision", decision)
    return decision


def transient_error(payload: dict[str, Any]) -> bool:
    """A server failure the reply calls retryable: not cached, the next event asks again."""
    if payload.get("status") != "error":
        return False
    return payload.get("retryable") is True or payload.get("error") == "internal_error"


def sends(decision: dict[str, Any] | None) -> bool:
    return (
        decision is not None
        and decision.get("send") is True
        and isinstance(decision.get("type"), str)
        and bool(TYPE_RE.match(decision["type"]))
    )


def stop_sending(state: TurnState, reason: str) -> None:
    """Rule 4: nothing more this session (the decision file says so)."""
    state.write(
        "decision", {"context_id": state.context_id, "send": False, "type": None, "stopped": reason}
    )
    state.remove_prompts()
    state.remove("pending")


# ---------------------------------------------------------------------------
# The two calls
# ---------------------------------------------------------------------------


def call_tool(
    core: Any,
    adapter: Any,
    env: Any,
    config: Any,
    tool: str,
    arguments: dict[str, Any],
    deadline_s: float,
) -> tuple[dict[str, Any] | None, str]:
    """One ``tools/call``; ``(payload, "ok")`` - success or error payload - or ``(None, stage)``."""
    try:
        url = config.url
        authorization = config.authorization
    except Exception:  # noqa: BLE001 - e.g. unusable Codex credentials
        return None, "credentials"
    raw, stage = core.post_tools_call(
        url, authorization, tool, arguments, core.user_agent(adapter, env), deadline_s
    )
    if raw is None:
        return None, stage
    return parse_reply(raw)


def parse_reply(raw: bytes) -> tuple[dict[str, Any] | None, str]:
    """The tool's JSON payload (``content[0].text``), ``isError`` or not."""
    try:
        envelope = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None, "jsonrpc parse"
    if not isinstance(envelope, dict) or "error" in envelope:
        return None, "jsonrpc error"
    result = envelope.get("result")
    if not isinstance(result, dict):
        return None, "jsonrpc error"
    content = result.get("content")
    if not isinstance(content, list) or not content or not isinstance(content[0], dict):
        return None, "content"
    try:
        payload = json.loads(content[0].get("text", ""))
    except (TypeError, ValueError):
        return None, "content"
    if not isinstance(payload, dict):
        return None, "content"
    return payload, "ok"


def reply_outcome(payload: dict[str, Any]) -> str:
    """``sent``, ``stop`` (rule 4: the session stops sending) or ``drop`` (this turn only)."""
    if payload.get("status") == "success":
        return "sent"
    if payload.get("error") == "conflict" and payload.get("reason") == "store_turns_off":
        return "stop"
    if "store_turns_paused" in payload:
        return "stop"
    if payload.get("error") == "quota_exceeded" and payload.get("quota_type") in STOP_QUOTA_TYPES:
        return "stop"
    return "drop"


def turn_summary(core: Any, user_text: str, index: int | None) -> str:
    """A short handle: ``Conversation turn <n>: <opening of the user's message>``."""
    opening = core.flatten_summary(user_text)
    if len(opening) > SUMMARY_OPENING_CHARS:
        opening = opening[: SUMMARY_OPENING_CHARS - 1].rstrip() + "…"
    head = SUMMARY_HEAD if index is None else f"{SUMMARY_HEAD} {index}"
    return f"{head}: {opening}" if opening else head


def turn_content(user_text: str, assistant_text: str) -> str:
    return f"User:\n{user_text}\n\nAssistant:\n{assistant_text}"


def deliver(
    core: Any,
    adapter: Any,
    env: Any,
    config: Any,
    state: TurnState,
    decision: dict[str, Any],
    external_id: str,
    index: int | None,
    user_text: str,
    assistant_text: str,
    deadline: float,
    track_pending: bool,
) -> str:
    """Send one turn: ``sent`` / ``drop`` / ``stop`` / ``unknown`` (no answer) / ``skip``."""
    if not user_text.strip() or not assistant_text.strip():
        return "skip"
    content = turn_content(user_text, assistant_text)
    if len(content) > TURN_CONTENT_CAP_CHARS:
        core._debug("turns turn too large")
        if track_pending:
            state.remove("pending")
        return "drop"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    last = state.read("last")
    if last is not None and last.get("external_id") == external_id and last.get("sha256") == digest:
        return "sent"
    remaining = deadline - time.monotonic()
    if remaining < MIN_CALL_S:
        return "unknown"
    if track_pending:
        state.write("pending", {"external_id": external_id, "index": index})
    payload, stage = call_tool(
        core,
        adapter,
        env,
        config,
        "update_memory",
        {
            "context_id": config.context_id,
            "external_id": external_id,
            "type": decision["type"],
            "summary": turn_summary(core, user_text, index),
            "content": content,
        },
        min(WRITE_DEADLINE_S, remaining),
    )
    if payload is None:
        core._debug("turns " + stage)
        return "unknown"
    outcome = reply_outcome(payload)
    if outcome == "stop":
        core._debug("turns stopped for the session")
        stop_sending(state, str(payload.get("reason") or payload.get("error") or "refused"))
        return outcome
    if outcome == "drop":
        core._debug("turns refused")
    state.write("last", {"external_id": external_id, "sha256": digest})
    if track_pending:
        state.remove("pending")
    return outcome


# ---------------------------------------------------------------------------
# Claude Code: Stop reads the transcript
# ---------------------------------------------------------------------------


def _claude_stop(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    session_id = valid_id(event.get("session_id"))
    if session_id is None or event.get("agent_id"):
        return
    transcript = event.get("transcript_path")
    if (
        not isinstance(transcript, str)
        or not os.path.isabs(transcript)
        or not transcript.endswith(".jsonl")
    ):
        return
    locked = _locked_state(core, adapter, env, session_id, started)
    if locked is None:
        return
    config, state, fd, deadline = locked
    try:
        decision = session_decision(core, adapter, env, config, state, deadline, True)
        if not sends(decision):
            return
        turns = read_claude_turns(transcript)
        if not turns:
            return
        index = len(turns)
        pending = state.read("pending")
        earlier = pending.get("index") if pending is not None else None
        if (
            isinstance(earlier, int)
            and not isinstance(earlier, bool)
            and 1 <= earlier < index
            and pending.get("external_id") == f"{session_id}:{earlier}"
        ):
            # Rule 3: the send of an earlier turn got no answer - send it again;
            # the upsert replaces it if the first call was stored after all.
            user_text, parts = turns[earlier - 1]
            outcome = deliver(
                core,
                adapter,
                env,
                config,
                state,
                decision,  # type: ignore[arg-type]
                f"{session_id}:{earlier}",
                earlier,
                user_text,
                join_assistant(parts, None),
                deadline,
                True,
            )
            if outcome == "stop":
                return
        user_text, parts = turns[-1]
        deliver(
            core,
            adapter,
            env,
            config,
            state,
            decision,  # type: ignore[arg-type]
            f"{session_id}:{index}",
            index,
            user_text,
            join_assistant(parts, event.get("last_assistant_message")),
            deadline,
            True,
        )
    finally:
        os.close(fd)


def _normalized(text: str) -> str:
    return " ".join(text.split())


def join_assistant(parts: list[str], last_message: Any) -> str:
    """The assistant's text blocks of the turn, completed with ``last_assistant_message``.

    Claude Code's hooks reference: the transcript is not guaranteed to hold the
    final message at ``Stop`` on every version, so the field is appended when
    the transcript text does not already end with it.
    """
    text = "\n\n".join(p.strip() for p in parts if p.strip())
    if isinstance(last_message, str) and last_message.strip():
        if not _normalized(text).endswith(_normalized(last_message)):
            text = f"{text}\n\n{last_message.strip()}" if text else last_message.strip()
    return text


def clean_user_text(text: str) -> str:
    """The user's words: a slash command as ``/name args``, harness wrappers removed."""
    command = ""
    name = _COMMAND_NAME.search(text)
    if name is not None:
        args = _COMMAND_ARGS.search(text)
        command = (name.group(1).strip() + " " + (args.group(1).strip() if args else "")).strip()
    text = _INTERRUPTED.sub("", _HARNESS_BLOCKS.sub("", text)).strip()
    if command:
        return f"{command}\n\n{text}" if text else command
    return text


def _skipped(record: dict[str, Any]) -> bool:
    return any(record.get(flag) is True for flag in SKIP_FLAGS)


def _user_line(record: dict[str, Any]) -> str | None:
    """The text of a user line that may be a prompt, or ``None`` (tool result, wrapper only)."""
    message = record.get("message")
    if _skipped(record) or not isinstance(message, dict):
        return None
    content = message.get("content")
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_result":
                return None
            if block.get("type") == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
    else:
        return None
    text = clean_user_text("\n\n".join(texts))
    return text or None


def _assistant_line(record: dict[str, Any]) -> str | None:
    """The text blocks of an assistant line (no tool calls, no thinking), or ``None``."""
    message = record.get("message")
    if _skipped(record) or record.get("isApiErrorMessage") is True or not isinstance(message, dict):
        return None
    if message.get("model") == "<synthetic>":
        return None
    content = message.get("content")
    if isinstance(content, str):
        return content.strip() or None
    if not isinstance(content, list):
        return None
    texts = [
        b["text"].strip()
        for b in content
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str)
    ]
    text = "\n\n".join(t for t in texts if t)
    return text or None


def read_claude_turns(path: str) -> list[tuple[str, list[str]]] | None:
    """Every turn of a Claude Code transcript: ``[(user text, [assistant texts]), ...]``.

    A turn starts at a prompt the person typed and holds the assistant's text
    until the next one, so the turn index (its 1-based position) is stable for
    the life of the transcript; compaction appends a summary line and keeps the
    earlier lines. A transcript whose user lines carry ``origin`` takes only
    ``origin.kind == "human"`` as a prompt (a background task's notification or
    a peer agent's message is not the user, and the assistant's reply to it
    joins the running turn); an older transcript without ``origin`` takes every
    user line with text left after the harness wrappers are removed. Sub-agent
    (``isSidechain``) lines, injected (``isMeta``) lines and compaction
    summaries are never read. ``None`` when the file is not a regular file of
    this user or is larger than ``TRANSCRIPT_CAP_BYTES``.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > TRANSCRIPT_CAP_BYTES:
            os.close(fd)
            return None
        if os.name == "posix" and st.st_uid != os.getuid():
            os.close(fd)
            return None
        fh = os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None
    lines: list[tuple[str, str, Any]] = []
    origin_aware = False
    read = 0
    with fh:
        for raw in fh:
            read += len(raw)
            if read > TRANSCRIPT_CAP_BYTES:
                return None
            if b'"user"' not in raw and b'"assistant"' not in raw:
                continue
            try:
                record = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(record, dict):
                continue
            role = record.get("type")
            if role == "user":
                origin = record.get("origin")
                if "origin" in record:
                    origin_aware = True
                text = _user_line(record)
                if text is not None:
                    kind = origin.get("kind") if isinstance(origin, dict) else None
                    lines.append(("user", text, kind))
            elif role == "assistant":
                text = _assistant_line(record)
                if text is not None:
                    lines.append(("assistant", text, None))
    turns: list[tuple[str, list[str]]] = []
    for role, text, kind in lines:
        if role == "user":
            if origin_aware and kind != "human":
                continue
            turns.append((text, []))
        elif turns:
            turns[-1][1].append(text)
    return turns


# ---------------------------------------------------------------------------
# Codex: UserPromptSubmit keeps the prompt, Stop sends it with the reply
# ---------------------------------------------------------------------------


def prompt_file(turn_id: str) -> str:
    return "prompt-" + hashlib.sha256(turn_id.encode("utf-8")).hexdigest()[:16]


def _codex_ids(event: dict[str, Any]) -> tuple[str, str] | None:
    session_id = valid_id(event.get("session_id"))
    turn_id = valid_id(event.get("turn_id"))
    if session_id is None or turn_id is None or event.get("agent_id"):
        return None
    return session_id, turn_id


def _codex_prompt(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """Keep the prompt for the running turn - only while this session sends turns."""
    ids = _codex_ids(event)
    prompt = event.get("prompt")
    if ids is None or not isinstance(prompt, str) or not prompt.strip():
        return
    session_id, turn_id = ids
    locked = _locked_state(core, adapter, env, session_id, started)
    if locked is None:
        return
    config, state, fd, deadline = locked
    try:
        decision = session_decision(core, adapter, env, config, state, deadline, True)
        name = prompt_file(turn_id)
        if not sends(decision):
            state.remove_prompts()
            return
        # Input given while the turn runs arrives with the same turn_id.
        kept = state.read(name)
        prompts = (
            kept.get("prompts") if kept is not None and kept.get("turn_id") == turn_id else None
        )
        prompts = [p for p in prompts if isinstance(p, str)] if isinstance(prompts, list) else []
        prompts.append(prompt)
        state.remove_prompts(keep=name)
        if sum(len(p) for p in prompts) > TURN_CONTENT_CAP_CHARS:
            core._debug("turns turn too large")
            state.remove(name)
            return
        state.write(name, {"turn_id": turn_id, "prompts": prompts})
    finally:
        os.close(fd)


def _codex_stop(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """Send the kept prompt with ``last_assistant_message``; the prompt file is removed."""
    ids = _codex_ids(event)
    if ids is None:
        return
    session_id, turn_id = ids
    locked = _locked_state(core, adapter, env, session_id, started)
    if locked is None:
        return
    config, state, fd, deadline = locked
    try:
        name = prompt_file(turn_id)
        kept = state.read(name)
        state.remove(name)
        if kept is None or kept.get("turn_id") != turn_id:
            return
        prompts = kept.get("prompts")
        if not isinstance(prompts, list):
            return
        user_text = "\n\n".join(p.strip() for p in prompts if isinstance(p, str) and p.strip())
        reply = event.get("last_assistant_message")
        if not isinstance(reply, str):
            return
        decision = session_decision(core, adapter, env, config, state, deadline, False)
        if not sends(decision):
            return
        deliver(
            core,
            adapter,
            env,
            config,
            state,
            decision,  # type: ignore[arg-type]
            f"{session_id}:{turn_id}",
            None,
            user_text,
            reply.strip(),
            deadline,
            False,
        )
    finally:
        os.close(fd)
