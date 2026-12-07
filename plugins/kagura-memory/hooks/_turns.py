"""Stored conversation turns - the kagura-memory plugin's turn hook (#3124).

Loaded by file path from ``kagura_guardrails.py`` (never imported by name: under
``python3 -I -S`` the script directory is not on ``sys.path``) for ``Stop`` and
``UserPromptSubmit`` events and for a ``SessionStart`` handler that passes
``--turns``. The entry script calls ``handle(core, adapter, event, env,
started)``; the adapter's ``resolve(env).config`` supplies the endpoint, the
credential, the context and the data directory exactly as for the guardrails,
and ``core.post_tools_call`` is the only network code.

Contract: ``docs/mcp-tools.md`` "Stored conversation turns", Hook contract.

* **Whether to send** (rule 1). ``context.store_turns`` from one
  ``get_context_info`` call per session, cached in
  ``<data>/guardrails/state/<sid16>/turns/decision`` (0600 in 0700
  directories). A turn is sent only while that block was present with
  ``send: true``; a missing block, a paused one or a refusal is cached as "do
  not send" for the session. A failed read or a server failure sends nothing
  and is not cached: the next event asks again, and a Claude Code turn waits
  for it.
* **What** (rule 2). The turn is what the user said and the assistant's text
  reply: ``User:`` / ``Assistant:`` blocks, no tool calls, tool results,
  thinking, system reminders, shell-mode lines or hook-injected text. Claude
  Code: read from ``transcript_path`` at ``Stop`` (``find_turn``), the turn of
  the event's ``prompt_id``, completed with ``last_assistant_message``. Codex:
  ``UserPromptSubmit``'s ``prompt``, kept for the turn only while the session
  sends, plus ``Stop``'s ``last_assistant_message``.
* **How** (rule 3). Every send is ``update_memory(external_id=
  "<session id>:<turn key>")``: the upsert creates the turn on the first call
  and replaces it on a later one, so a call whose answer was lost, or a turn
  that grew (a stop-hook continuation, a background task's report), never
  leaves a duplicate. A send without an answer stays pending (at most
  ``MAX_PENDING`` turns, for ``STALE_S``) and is sent again at the next Stop.
* **Stop rules** (rule 4). ``store_turns_off``, ``store_turns_paused`` or a
  ``turn_memories`` / ``turns_per_day`` quota error: the decision becomes "do
  not send" for the rest of the session and every kept turn is removed. Any
  other refusal drops that turn.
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

try:
    import fcntl
except ImportError:  # win32: no flock, so no turn is ever sent
    fcntl = None  # type: ignore[assignment]

# One turn's content (user + assistant text). The server refuses a memory over
# 1,000,000 characters; a turn above this cap is not sent at all (it would not
# be the turn as said if it were cut).
TURN_CONTENT_CAP_CHARS = 200_000
STATE_FILE_CAP_BYTES = 8 * TURN_CONTENT_CAP_CHARS + 64 * 1024
SUMMARY_OPENING_CHARS = 120
SUMMARY_HEAD = "Conversation turn"

# Claude Code runs the Stop handler in the background (no enforced timeout);
# the Codex handlers are synchronous (Codex before 0.148.0 skips async hooks),
# under a 5 s timeout, so their budgets are tight: UserPromptSubmit does local
# work only, Stop one write, SessionStart (--turns) the one read.
CLAUDE_BUDGET_S = 9.0
CODEX_STOP_BUDGET_S = 4.0
CODEX_PROMPT_BUDGET_S = 1.0
CODEX_START_BUDGET_S = 4.0
LOCK_RESERVE_S = 1.0
LOCK_POLL_S = 0.05
INFO_DEADLINE_S = 4.0
WRITE_DEADLINE_S = 8.0
MIN_CALL_S = 0.5
CHUNK_BYTES = 1 << 20
MAX_PENDING = 8
STALE_S = 24 * 3600.0

# Session ids, prompt ids, line uuids and turn ids reach a file name only
# hashed, and the server's external_id (at most 255 characters) as
# "<session>:<turn key>".
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
TYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STOP_QUOTA_TYPES = ("turn_memories", "turns_per_day")
# A server failure: the outcome of a write is unknown, a read may be repeated.
FAILURE_CAUSES = ("timeout", "service_unavailable", "internal_error")

# Claude Code transcript lines that are not the conversation: sub-agent lines,
# injected skill bodies and reminders, compaction summaries (a copy of earlier
# turns), lines shown in the transcript view only.
SKIP_FLAGS = ("isSidechain", "isMeta", "isCompactSummary", "isVisibleInTranscriptOnly")
# A user line without ``origin`` (a headless ``claude -p`` prompt, an older
# Claude Code) is a prompt when its ``turnOrigin``, if any, is one of these.
PROMPT_TURN_ORIGINS = ("human", "sdk")
_HARNESS_BLOCKS = re.compile(
    r"<(system-reminder|command-[a-z]+|local-command-[a-z]+|task-notification|bash-[a-z]+)>"
    r".*?</\1>",
    re.S,
)
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_INTERRUPTED = re.compile(r"\[Request interrupted by user[^\]]*\]")


class OutOfTime(Exception):
    """The budget ran out while reading the transcript."""


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def handle(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """One turn-hook event; never raises, never prints on stdout."""
    try:
        name = event.get("hook_event_name")
        client = getattr(adapter, "client", None)
        if client == "claude" and name == "Stop":
            _claude_stop(core, adapter, event, env, started)
        elif client == "codex" and name == "SessionStart":
            _codex_session_start(core, adapter, event, env, started)
        elif client == "codex" and name == "UserPromptSubmit":
            _codex_prompt(core, adapter, event, env, started)
        elif client == "codex" and name == "Stop":
            _codex_stop(core, adapter, event, env, started)
    except Exception as exc:  # noqa: BLE001 - fail open, name the stage only
        core._debug("turns unhandled " + type(exc).__name__)


def valid_id(value: Any) -> str | None:
    return value if isinstance(value, str) and ID_RE.match(value) else None


def _hash16(value: str) -> str:
    return hashlib.sha256(utf8(value)).hexdigest()[:16]


def utf8(text: str) -> bytes:
    """UTF-8 bytes; a lone surrogate (valid in a JSON string) becomes ``?``, never an error."""
    return text.encode("utf-8", "replace")


def clean_text(text: str) -> str:
    """The text with lone surrogates replaced (U+FFFD), so it can be stored and sent."""
    return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# Per-session state: state/<sid16>/turns/
# ---------------------------------------------------------------------------


class TurnState:
    """``decision``, ``last``, ``lock``, ``pending-<key16>`` (Claude) and
    ``turn-<turn16>`` (Codex), all 0600 in 0700 directories."""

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
        text = json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n"
        return bool(self.core.write_private_file(self.path(name), utf8(text)))

    def remove(self, name: str) -> None:
        try:
            os.unlink(self.path(name))
        except OSError:
            pass  # usually absent; nothing else depends on the removal

    def names(self, prefix: str) -> list[str]:
        """Entries starting with ``prefix``, oldest first (by mtime)."""
        try:
            found = [n for n in os.listdir(self.dir) if n.startswith(prefix)]
        except OSError:
            return []
        aged = []
        for entry in found:
            try:
                aged.append((os.stat(self.path(entry)).st_mtime, entry))
            except OSError:
                continue
        return [entry for _mtime, entry in sorted(aged)]

    def age(self, name: str) -> float:
        try:
            return time.time() - os.stat(self.path(name)).st_mtime
        except OSError:
            return 0.0

    def clear_kept(self) -> None:
        """Every kept turn and pending send: the session does not send (any more)."""
        for entry in self.names("pending-") + self.names("turn-"):
            self.remove(entry)

    # Claude Code: one file per turn whose send got no answer. Written without
    # the lock too (a Stop that could not get it): each file is replaced
    # atomically and named by its key, so concurrent writers never clash.
    def add_pending(self, key: str) -> None:
        self.write("pending-" + _hash16(key), {"key": key})
        for entry in self.names("pending-")[:-MAX_PENDING]:
            self.remove(entry)

    def remove_pending(self, key: str) -> None:
        self.remove("pending-" + _hash16(key))

    def pending_keys(self) -> list[str]:
        keys = []
        for entry in self.names("pending-"):
            data = self.read(entry)
            key = valid_id(data.get("key")) if data is not None else None
            if key is None or self.age(entry) > STALE_S:
                self.remove(entry)
            else:
                keys.append(key)
        return keys

    def lock(self, deadline: float) -> int | None:
        """An exclusive ``flock`` on ``lock``, waited for until ``deadline``; ``None`` = none."""
        if fcntl is None:
            return None
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path("lock"), flags, 0o600)
        except OSError:
            return None
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd
            except OSError:
                pass  # held by another hook of this session; wait for it
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(LOCK_POLL_S)


def _open_state(core: Any, adapter: Any, env: Any, session_id: str) -> tuple[Any, TurnState] | None:
    config = adapter.resolve(env).config
    if config is None:
        return None
    state = TurnState(core, config, session_id)
    if not state.ready():
        core._debug("turns state dir")
        return None
    return config, state


# ---------------------------------------------------------------------------
# Rule 1: the session's decision
# ---------------------------------------------------------------------------


def decision_from_reply(payload: dict[str, Any], context_id: str) -> dict[str, Any]:
    """``{"context_id", "send", "type"}`` from a ``get_context_info`` reply.

    ``send`` is true only for a success reply about this context whose
    ``context.store_turns`` block is present with ``send: true`` and a usable
    ``type``; anything else - no block (the context does not store turns, an
    older server, the Google / Microsoft 365 view), a paused block, a refusal -
    is "do not send".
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


def server_failure(payload: dict[str, Any]) -> bool:
    """An error reply that is a server failure, not a refusal: the call may be repeated."""
    if payload.get("status") != "error":
        return False
    return (
        payload.get("retryable") is True
        or payload.get("outcome") == "unknown"
        or payload.get("cause") in FAILURE_CAUSES
        or payload.get("error") in FAILURE_CAUSES
    )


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
    if server_failure(payload):
        core._debug("turns server failure")
        return None
    decision = decision_from_reply(payload, config.context_id)
    state.write("decision", decision)
    if not decision["send"]:
        state.clear_kept()
    return decision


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
    state.clear_kept()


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
    """``sent``, ``unknown`` (send again), ``stop`` (rule 4) or ``drop`` (this turn only)."""
    if payload.get("status") == "success":
        return "sent"
    if server_failure(payload):
        return "unknown"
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
) -> str:
    """Send one turn: ``sent`` / ``drop`` / ``stop`` / ``unknown`` (no answer) / ``skip``."""
    user_text = clean_text(user_text)
    assistant_text = clean_text(assistant_text)
    if not user_text.strip() or not assistant_text.strip():
        return "skip"
    content = turn_content(user_text, assistant_text)
    if len(content) > TURN_CONTENT_CAP_CHARS:
        core._debug("turns turn too large")
        return "drop"
    digest = hashlib.sha256(utf8(content)).hexdigest()
    last = state.read("last")
    if last is not None and last.get("external_id") == external_id and last.get("sha256") == digest:
        return "sent"
    remaining = deadline - time.monotonic()
    if remaining < MIN_CALL_S:
        return "unknown"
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
    if outcome == "unknown":
        core._debug("turns server failure")
        return outcome
    if outcome == "stop":
        core._debug("turns stopped for the session")
        stop_sending(state, str(payload.get("reason") or payload.get("error") or "refused"))
        return outcome
    if outcome == "drop":
        core._debug("turns refused")
    state.write("last", {"external_id": external_id, "sha256": digest})
    return outcome


# ---------------------------------------------------------------------------
# Claude Code: Stop reads its turn from the transcript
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
    prompt_id = valid_id(event.get("prompt_id"))
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return
    config, state = opened
    deadline = started + CLAUDE_BUDGET_S
    fd = state.lock(deadline - LOCK_RESERVE_S)
    if fd is None:
        core._debug("turns lock")
        if prompt_id is not None and _may_keep(state):
            state.add_pending(prompt_id)
        return
    try:
        decision = session_decision(core, adapter, env, config, state, deadline, True)
        if decision is None:
            if prompt_id is not None:
                state.add_pending(prompt_id)
            return
        if not sends(decision):
            return
        # Rule 3: earlier turns whose send got no answer go first.
        for key in state.pending_keys():
            if key == prompt_id:
                continue
            outcome = _claude_send(
                core,
                adapter,
                env,
                config,
                state,
                decision,
                session_id,
                transcript,
                key,
                None,
                deadline,
            )
            if outcome == "stop":
                return
        _claude_send(
            core,
            adapter,
            env,
            config,
            state,
            decision,
            session_id,
            transcript,
            prompt_id,
            event.get("last_assistant_message"),
            deadline,
        )
    finally:
        os.close(fd)


def _may_keep(state: TurnState) -> bool:
    """A pending entry without the lock only where the session is not known to refuse."""
    cached = state.read("decision")
    return cached is None or cached.get("send") is True


def _claude_send(
    core: Any,
    adapter: Any,
    env: Any,
    config: Any,
    state: TurnState,
    decision: dict[str, Any],
    session_id: str,
    transcript: str,
    wanted: str | None,
    last_message: Any,
    deadline: float,
) -> str:
    """Find and send the turn of ``wanted`` (a prompt id or line uuid; ``None`` = the last)."""
    try:
        turn = find_turn(transcript, wanted, deadline)
    except OutOfTime:
        core._debug("turns transcript read out of time")
        if wanted is not None:
            state.add_pending(wanted)
        return "unknown"
    if turn is None:
        if wanted is not None:
            state.add_pending(wanted)  # not in the transcript yet: the next Stop looks again
        return "skip"
    assistant = join_assistant(turn.parts, last_message if turn.is_last else None)
    outcome = deliver(
        core,
        adapter,
        env,
        config,
        state,
        decision,
        f"{session_id}:{turn.key}",
        turn.index,
        turn.user_text,
        assistant,
        deadline,
    )
    if outcome == "unknown":
        state.add_pending(turn.key)
    elif outcome != "stop":
        state.remove_pending(turn.key)
    if wanted is not None and wanted != turn.key and outcome != "stop":
        state.remove_pending(wanted)
    return outcome


def _normalized(text: str) -> str:
    return " ".join(text.split())


def join_assistant(parts: list[str], last_message: Any) -> str:
    """The assistant's text blocks of the turn, completed with ``last_assistant_message``.

    Claude Code's hooks reference: the transcript is not guaranteed to hold the
    final message at ``Stop`` on every version, so the field is appended when
    the transcript text does not already end with it (only for the last turn
    of the transcript; an earlier turn's text is all there).
    """
    text = "\n\n".join(p.strip() for p in parts if p.strip())
    if isinstance(last_message, str) and last_message.strip():
        if not _normalized(text).endswith(_normalized(last_message)):
            text = f"{text}\n\n{last_message.strip()}" if text else last_message.strip()
    return text


def clean_user_text(text: str, commands: bool) -> str:
    """The user's words, harness wrappers removed; ``commands``: a slash command as ``/name args``."""
    command = ""
    if commands:
        name = _COMMAND_NAME.search(text)
        if name is not None:
            args = _COMMAND_ARGS.search(text)
            command = (
                name.group(1).strip() + " " + (args.group(1).strip() if args else "")
            ).strip()
    text = _INTERRUPTED.sub("", _HARNESS_BLOCKS.sub("", text)).strip()
    if command:
        return f"{command}\n\n{text}" if text else command
    return text


def _skipped(record: dict[str, Any]) -> bool:
    return any(record.get(flag) is True for flag in SKIP_FLAGS)


def prompt_text(record: dict[str, Any]) -> str | None:
    """The user's words when this transcript line starts a turn, else ``None``.

    Decided per line, so a transcript written partly by an older Claude Code
    reads the same way before and after an upgrade. A line with ``origin`` is a
    prompt when the person typed it (``origin.kind == "human"``; a background
    task's notification or a peer agent's message is not the user). A line
    without it (a headless ``claude -p`` prompt, an older version) is a prompt
    when its ``turnOrigin``, if any, is ``human`` or ``sdk`` and words are left
    after the harness wrappers are removed; a slash command there is a local
    command's echo, not the user's words. Tool results, injected lines,
    sub-agent lines and compaction summaries never are.
    """
    if record.get("type") != "user" or _skipped(record):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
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
    joined = "\n\n".join(texts)
    if "origin" in record:
        origin = record.get("origin")
        if not isinstance(origin, dict) or origin.get("kind") != "human":
            return None
        text = clean_user_text(joined, True)
    else:
        turn_origin = record.get("turnOrigin")
        if turn_origin is not None and turn_origin not in PROMPT_TURN_ORIGINS:
            return None
        text = clean_user_text(joined, False)
    return text or None


def assistant_text(record: dict[str, Any]) -> str | None:
    """The text blocks of an assistant line (no tool calls, no thinking), or ``None``."""
    if record.get("type") != "assistant":
        return None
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


def turn_key(record: dict[str, Any]) -> str | None:
    """A prompt line's stable key: its ``promptId``, else its ``uuid`` (an older version)."""
    for name in ("promptId", "uuid"):
        value = valid_id(record.get(name))
        if value is not None:
            return value
    return None


class Turn:
    __slots__ = ("key", "index", "user_text", "parts", "is_last")

    def __init__(
        self, key: str, index: int | None, user_text: str, parts: list[str], is_last: bool
    ) -> None:
        self.key = key
        self.index = index
        self.user_text = user_text
        self.parts = parts
        self.is_last = is_last


def _record(raw: bytes) -> dict[str, Any] | None:
    try:
        record = json.loads(raw)
    except ValueError:
        return None
    return record if isinstance(record, dict) else None


def _lines_backward(fh: Any, size: int, deadline: float) -> Any:
    """``(offset, line)`` from the end of the file to its start, ``CHUNK_BYTES`` at a time."""
    pos = size
    head = b""
    while pos > 0:
        if time.monotonic() > deadline:
            raise OutOfTime()
        start = max(0, pos - CHUNK_BYTES)
        fh.seek(start)
        data = fh.read(pos - start) + head
        pos = start
        parts = data.split(b"\n")
        head = parts[0]
        offset = start + len(head) + 1
        offsets = []
        for part in parts[1:]:
            offsets.append(offset)
            offset += len(part) + 1
        for part, part_offset in zip(reversed(parts[1:]), reversed(offsets)):
            yield part_offset, part
    yield 0, head


def _open_transcript(path: str) -> Any:
    """A binary file object for a regular file of this user, or ``None``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or (os.name == "posix" and st.st_uid != os.getuid()):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None


def find_turn(path: str, wanted: str | None, deadline: float) -> Turn | None:
    """The turn of ``wanted`` in a Claude Code transcript, read from its end.

    ``wanted`` is the ``prompt_id`` of a Stop event (or a pending key): the
    last line carrying it as ``promptId`` (or ``uuid``) is found, then the
    prompt line at or before it - the person's prompt, or for a background
    task's notification the prompt whose turn it joins. ``None`` takes the
    last prompt of the transcript. The turn is that prompt and the
    assistant's text up to the next prompt; a prompt queued after it is not
    part of it. Only the tail that holds the turn is read; ``OutOfTime`` when
    the deadline passes first. ``None`` when the transcript is not a regular
    file of this user or holds no such turn.
    """
    fh = _open_transcript(path)
    if fh is None:
        return None
    with fh:
        size = os.fstat(fh.fileno()).st_size
        needle = wanted.encode("ascii") if wanted is not None else None
        found = wanted is None
        start: int | None = None
        prompt: dict[str, Any] | None = None
        user_text = ""
        for offset, raw in _lines_backward(fh, size, deadline):
            if not found:
                if needle is None or needle not in raw:
                    continue
                record = _record(raw)
                if record is None or record.get("type") != "user":
                    continue
                if wanted not in (record.get("promptId"), record.get("uuid")):
                    continue
                found = True
            elif b'"user"' not in raw:
                continue
            else:
                record = _record(raw)
                if record is None:
                    continue
            text = prompt_text(record)
            if text is None:
                continue
            start, prompt, user_text = offset, record, text
            break
        if start is None or prompt is None:
            return None
        key = turn_key(prompt)
        if key is None:
            return None
        fh.seek(start)
        fh.readline()  # the prompt line itself
        parts: list[str] = []
        is_last = True
        for raw in fh:
            if time.monotonic() > deadline:
                raise OutOfTime()
            if b'"user"' in raw:
                record = _record(raw)
                if record is not None and prompt_text(record) is not None:
                    is_last = False
                    break
            if b'"assistant"' in raw:
                record = _record(raw)
                text = assistant_text(record) if record is not None else None
                if text is not None:
                    parts.append(text)
    position = prompt.get("turnPosition")
    index = position.get("promptIndex") if isinstance(position, dict) else None
    if not isinstance(index, int) or isinstance(index, bool) or index < 1:
        index = None
    return Turn(key, index, user_text, parts, is_last)


# ---------------------------------------------------------------------------
# Codex: SessionStart reads the decision, UserPromptSubmit keeps the prompt,
# Stop sends it with the reply
# ---------------------------------------------------------------------------


def turn_file(turn_id: str) -> str:
    return "turn-" + _hash16(turn_id)


def _codex_ids(event: dict[str, Any]) -> tuple[str, str] | None:
    session_id = valid_id(event.get("session_id"))
    turn_id = valid_id(event.get("turn_id"))
    if session_id is None or turn_id is None or event.get("agent_id"):
        return None
    return session_id, turn_id


def _codex_session_start(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float
) -> None:
    """The session's one ``get_context_info`` read, so UserPromptSubmit stays local."""
    session_id = valid_id(event.get("session_id"))
    if session_id is None:
        return
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return
    config, state = opened
    deadline = started + CODEX_START_BUDGET_S
    fd = state.lock(deadline - LOCK_RESERVE_S)
    if fd is None:
        return
    try:
        session_decision(core, adapter, env, config, state, deadline, True)
    finally:
        os.close(fd)


def _codex_prompt(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """Keep the prompt for its turn - local work only, and only while this session sends."""
    ids = _codex_ids(event)
    prompt = event.get("prompt")
    if ids is None or not isinstance(prompt, str) or not prompt.strip():
        return
    session_id, turn_id = ids
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return
    config, state = opened
    fd = state.lock(started + CODEX_PROMPT_BUDGET_S)
    if fd is None:
        core._debug("turns lock")
        return
    try:
        decision = session_decision(core, adapter, env, config, state, 0.0, False)
        if not sends(decision):
            return
        name = turn_file(turn_id)
        kept = state.read(name)
        if kept is not None and kept.get("turn_id") == turn_id:
            prompts = kept.get("prompts")
            prompts = (
                [p for p in prompts if isinstance(p, str)] if isinstance(prompts, list) else []
            )
        else:
            prompts = []
        # Input given while the turn runs arrives with the same turn_id.
        prompts.append(clean_text(prompt))
        if sum(len(p) for p in prompts) > TURN_CONTENT_CAP_CHARS:
            core._debug("turns turn too large")
            state.remove(name)
            return
        state.write(name, {"turn_id": turn_id, "prompts": prompts, "status": "open"})
        _prune_codex_turns(state, keep=name)
    finally:
        os.close(fd)


def _prune_codex_turns(state: TurnState, keep: str) -> None:
    """Drop other turns that are sent, stale, or beyond the bound; never one still to send."""
    others = [n for n in state.names("turn-") if n != keep]
    alive = []
    for entry in others:
        data = state.read(entry)
        if data is None or data.get("status") == "sent" or state.age(entry) > STALE_S:
            state.remove(entry)
        else:
            alive.append(entry)
    for entry in alive[:-MAX_PENDING]:
        state.remove(entry)


def _codex_stop(core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float) -> None:
    """Send the kept prompt with ``last_assistant_message``; earlier unanswered turns first."""
    ids = _codex_ids(event)
    if ids is None:
        return
    session_id, turn_id = ids
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return
    config, state = opened
    deadline = started + CODEX_STOP_BUDGET_S
    fd = state.lock(deadline - LOCK_RESERVE_S)
    if fd is None:
        core._debug("turns lock")
        return
    try:
        # Normally read at SessionStart; asked here only when that read failed.
        decision = session_decision(core, adapter, env, config, state, deadline, True)
        if not sends(decision):
            return
        name = turn_file(turn_id)
        for entry in state.names("turn-"):
            if entry == name:
                continue
            kept = state.read(entry)
            if kept is not None and kept.get("status") == "pending":
                outcome = _codex_send(
                    core,
                    adapter,
                    env,
                    config,
                    state,
                    decision,
                    session_id,
                    entry,
                    kept,
                    None,
                    deadline,
                )
                if outcome == "stop":
                    return
        kept = state.read(name)
        if kept is None or kept.get("turn_id") != turn_id:
            return
        reply = event.get("last_assistant_message")
        if not isinstance(reply, str) or not reply.strip():
            return
        _codex_send(
            core, adapter, env, config, state, decision, session_id, name, kept, reply, deadline
        )
    finally:
        os.close(fd)


def _codex_send(
    core: Any,
    adapter: Any,
    env: Any,
    config: Any,
    state: TurnState,
    decision: dict[str, Any],
    session_id: str,
    name: str,
    kept: dict[str, Any],
    reply: str | None,
    deadline: float,
) -> str:
    """Send one kept turn; its file stays until the send is answered (sent / dropped)."""
    turn_id = valid_id(kept.get("turn_id"))
    prompts = kept.get("prompts")
    if reply is None:
        reply = kept.get("reply") if isinstance(kept.get("reply"), str) else None
    if turn_id is None or not isinstance(prompts, list) or reply is None:
        state.remove(name)
        return "skip"
    user_text = "\n\n".join(p.strip() for p in prompts if isinstance(p, str) and p.strip())
    outcome = deliver(
        core,
        adapter,
        env,
        config,
        state,
        decision,
        f"{session_id}:{turn_id}",
        None,
        user_text,
        reply.strip(),
        deadline,
    )
    if outcome == "stop":
        return outcome
    if outcome == "unknown":
        state.write(
            name, {"turn_id": turn_id, "prompts": prompts, "reply": reply, "status": "pending"}
        )
    elif outcome in ("sent", "drop"):
        # Kept (without the reply) so a stop-hook continuation can replace it;
        # the next turn's prompt removes it.
        state.write(name, {"turn_id": turn_id, "prompts": prompts, "status": "sent"})
    return outcome
