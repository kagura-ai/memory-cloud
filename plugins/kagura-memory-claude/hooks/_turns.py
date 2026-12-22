"""Stored conversation turns - the kagura-memory plugin's turn hook (#3124).

Loaded by file path from ``kagura_guardrails.py`` (never imported by name: under
``python3 -I -S`` the script directory is not on ``sys.path``) for ``Stop`` and
``UserPromptSubmit`` events and for a ``SessionStart`` handler that passes
``--turns``. The entry script calls ``handle(core, adapter, event, env,
started)``; the adapter's ``resolve(env).config`` supplies the endpoint, the
credential, the context and the data directory exactly as for the guardrails,
and ``core.post_tools_call`` is the only network code.

Contract: ``docs/mcp-tools.md`` "Stored conversation turns", Hook contract.

* **Whether to send** (rule 1). ``context.store_turns`` from ``get_context_info``,
  read again at every session start (a ``SessionStart`` handler of its own,
  so a resumed session sees a setting changed since) and cached for the
  session in ``<data>/guardrails/state/<sid16>/turns/decision`` (0600 in
  0700 directories). A turn is sent only while that block was present with
  ``send: true``; a missing block, a paused one or a refusal is cached as "do
  not send". A failed read or a server failure sends nothing and leaves no
  decision: the next event asks again, and a Claude Code turn waits for it.
* **What** (rule 2). The turn is what the user said and the assistant's text
  reply: ``User:`` / ``Assistant:`` blocks, no tool calls, tool results,
  thinking, system reminders, shell-mode lines or hook-injected text. Claude
  Code: read from ``transcript_path`` at ``Stop`` (``find_turn``), the turn of
  the event's ``prompt_id``, completed with ``last_assistant_message``. Codex:
  ``UserPromptSubmit``'s ``prompt``, kept for the turn only while the session
  sends, plus every ``Stop``'s ``last_assistant_message`` of the turn.
* **How** (rule 3). Every send is ``update_memory(external_id=
  "<session id>:<turn key>")``: the upsert creates the turn on the first call
  and replaces it on a later one, so a call whose answer was lost, or a turn
  that grew (a stop-hook continuation, a background task's report), never
  leaves a duplicate. A send without an answer is kept and sent again at the
  next Stop: at most ``MAX_ATTEMPTS`` times and for ``STALE_S`` from the first
  failure, ``MAX_PENDING`` turns at a time; then it is given up.
* **Stop rules** (rule 4). ``store_turns_off``, ``store_turns_paused``, a
  ``turn_memories`` / ``turns_per_day`` quota error, or the credential refused
  (HTTP 401 / 403, which does not heal within a session): the decision becomes
  "do not send" for the rest of the session and every kept turn is removed.
  Any other refusal drops that turn.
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

# Claude Code runs its handlers in the background (no enforced timeout); the
# Codex handlers are synchronous (Codex before 0.148.0 skips async hooks),
# under a 5 s timeout, so their budgets are tight: UserPromptSubmit does local
# work only, Stop one write, SessionStart (--turns) the one read.
CLAUDE_BUDGET_S = 9.0
CLAUDE_START_BUDGET_S = 6.0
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
MAX_ATTEMPTS = 5
STALE_S = 24 * 3600.0
# Codex (#3130): a sent turn keeps its text this long, so a stop-hook
# continuation or input given while the turn runs can still be added and the
# turn sent again; after that only a stub (turn id, status) stays on disk.
SENT_KEEP_S = 600.0
# A backstop on the session directories one session start scrubs (#3130); the
# time budget normally ends the walk first. core.prune_state removes a session
# directory 7 days after its last event.
SCRUB_MAX_SESSIONS = 1024
# A clock set back by more than this makes a sent_at in the future count as
# expired (the text would otherwise stay until the clock catches up).
CLOCK_SKEW_S = 60.0
# After a failed read of the setting, events other than a session start wait
# this long before reading again (a synchronous Codex Stop must not pay a
# connect timeout at every turn while the server is down).
READ_RETRY_S = 60.0

# Session ids, prompt ids, line uuids and turn ids reach a file name only
# hashed, and the server's external_id (at most 255 characters) as
# "<session>:<turn key>".
ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")
TYPE_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
STOP_QUOTA_TYPES = ("turn_memories", "turns_per_day")
# A server failure: the outcome of a write is unknown, a read may be repeated.
FAILURE_CAUSES = ("timeout", "service_unavailable", "internal_error")
# HTTP answers of ``post_tools_call`` that settle a send: the credential is
# refused (the session stops sending), or the body is too large (the turn is
# dropped).
AUTH_STAGES = ("http 401", "http 403")
TOO_LARGE_STAGES = ("http 413",)
# ``core.write_private_file`` writes ``<name>.tmp-<pid>`` and renames it.
TEMP_MARK = ".tmp-"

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


def handle(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float
) -> None:
    """One turn-hook event; never raises, never prints on stdout."""
    try:
        name = event.get("hook_event_name")
        client = getattr(adapter, "client", None)
        if name == "SessionStart" and client in ("claude", "codex"):
            budget = (
                CLAUDE_START_BUDGET_S if client == "claude" else CODEX_START_BUDGET_S
            )
            _session_start(core, adapter, event, env, started + budget)
        elif client == "claude" and name == "Stop":
            _claude_stop(core, adapter, event, env, started)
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


def _normalized(text: str) -> str:
    return " ".join(text.split())


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


# ---------------------------------------------------------------------------
# Per-session state: state/<sid16>/turns/
# ---------------------------------------------------------------------------


class TurnState:
    """``decision``, ``last``, ``lock``, ``pending-<key16>`` / ``gaveup-<key16>``
    (Claude) and ``turn-<turn16>`` (Codex), all 0600 in 0700 directories."""

    def __init__(self, core: Any, config: Any, session_id: str) -> None:
        self.core = core
        self.context_id = config.context_id
        self.state = core.State(config.guardrails_dir, session_id, None)
        self.dir = os.path.join(self.state.session_dir, "turns")

    def ready(self) -> bool:
        """The private directory chain exists; the session directory's mtime is
        refreshed, since ``core.prune_state`` judges a session by it and writes
        inside ``turns/`` do not change it."""
        if not self.state.ensure_private(self.dir):
            return False
        try:
            os.utime(self.state.session_dir, None)
        except OSError:
            pass  # pruning a live session only drops its cache and retries; not fatal
        return True

    def path(self, name: str) -> str:
        return os.path.join(self.dir, name)

    def read(self, name: str) -> dict[str, Any] | None:
        flags = (
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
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
        """Entries starting with ``prefix``, oldest first (by mtime); never a temp file
        another hook is writing (``<name>.tmp-<pid>``)."""
        try:
            found = [
                n
                for n in os.listdir(self.dir)
                if n.startswith(prefix) and TEMP_MARK not in n
            ]
        except OSError:
            return []
        aged = []
        for entry in found:
            try:
                aged.append((os.stat(self.path(entry)).st_mtime, entry))
            except OSError:
                continue
        aged.sort()
        return [entry for _, entry in aged]

    def age(self, name: str) -> float:
        """Seconds since ``name`` was last written (0 when it is gone)."""
        try:
            return time.time() - os.stat(self.path(name)).st_mtime
        except OSError:
            return 0.0

    @classmethod
    def at(cls, core: Any, directory: str) -> TurnState:
        """The turn state of another session's ``turns`` directory (scrubbing only)."""
        state = cls.__new__(cls)
        state.core = core
        state.dir = directory
        return state

    def scrub_sent(self, now: float) -> None:
        """Rewrite every Codex turn sent more than ``SENT_KEEP_S`` ago as a stub (#3130)."""
        for entry in self.names("turn-"):
            data = self.read(entry)
            if data is not None and sent_text_expired(data, now):
                self.write(entry, sent_stub(data))

    def clear_kept(self) -> None:
        """Every kept turn and pending send: the session does not send (any more)."""
        for prefix in ("pending-", "gaveup-", "turn-"):
            for entry in self.names(prefix):
                self.remove(entry)

    # Claude Code: one file per turn whose send got no answer, holding the
    # first failure's time and the number of attempts. Written without the lock
    # too (a Stop that could not get it): each file is replaced atomically and
    # named by its key, so concurrent writers never clash.
    def add_pending(self, key: str, attempt: bool = True) -> None:
        """Keep ``key`` for the next Stop. ``attempt``: a send (or a lookup) was tried
        and counts against ``MAX_ATTEMPTS``; waiting for the setting, the lock or the
        time to read the transcript does not, and is bounded by ``STALE_S``."""
        name = "pending-" + _hash16(key)
        kept = self.read(name)
        first = _number(kept.get("first")) if kept is not None else None
        attempts = _number(kept.get("attempts")) if kept is not None else None
        self.write(
            name,
            {
                "key": key,
                "first": first if first is not None else time.time(),
                "attempts": int(attempts or 0) + (1 if attempt else 0),
            },
        )
        for entry in self.names("pending-")[:-MAX_PENDING]:
            self.remove(entry)

    def remove_pending(self, key: str) -> None:
        self.remove("pending-" + _hash16(key))

    def given_up(self, key: str) -> bool:
        """``True`` when ``key`` was given up, or is now: ``MAX_ATTEMPTS`` sends, or
        ``STALE_S`` since its first failure. A given-up turn is not sent again."""
        if self.read("gaveup-" + _hash16(key)) is not None:
            return True
        kept = self.read("pending-" + _hash16(key))
        if kept is None:
            return False
        first = _number(kept.get("first"))
        attempts = _number(kept.get("attempts"))
        if (
            first is not None
            and time.time() - first <= STALE_S
            and (attempts is None or attempts < MAX_ATTEMPTS)
        ):
            return False
        self.remove_pending(key)
        self.write("gaveup-" + _hash16(key), {"key": key})
        for entry in self.names("gaveup-")[:-MAX_PENDING]:
            self.remove(entry)
        self.core._debug("turns gave up a turn")
        return True

    def pending_keys(self) -> list[str]:
        keys = []
        for entry in self.names("pending-"):
            data = self.read(entry)
            key = valid_id(data.get("key")) if data is not None else None
            if key is None:
                self.remove(entry)
            elif not self.given_up(key):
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


def sent_text_expired(data: dict[str, Any], now: float) -> bool:
    """A Codex turn that holds text past ``SENT_KEEP_S`` after its last send (#3130).

    ``sent``: the turn was sent; a file an older plugin wrote has no ``sent_at``
    and counts as expired. ``pending`` with ``sent_at``: a continuation of a sent
    turn got no answer; it gets the same window. A ``pending`` turn never sent
    keeps its text for the retries (``MAX_ATTEMPTS``, ``STALE_S``).
    """
    if not ("prompts" in data or "replies" in data):
        return False
    status = data.get("status")
    sent_at = _number(data.get("sent_at"))
    if status == "sent" and sent_at is None:
        return True
    if status not in ("sent", "pending") or sent_at is None:
        return False
    return now - sent_at > SENT_KEEP_S or sent_at - now > CLOCK_SKEW_S


def sent_stub(data: dict[str, Any]) -> dict[str, Any]:
    return {"turn_id": data.get("turn_id"), "status": "sent"}


def scrub_other_sessions(core: Any, state: TurnState, deadline: float) -> None:
    """Scrub the sent Codex turns of other sessions (#3130): a session that ended
    gets no later event of its own. Best effort within ``deadline``; a session
    whose lock is held right now is skipped (one of its hooks is running, and
    its own next event scrubs it)."""
    state_dir = os.path.dirname(state.state.session_dir)
    own = os.path.basename(state.state.session_dir)
    try:
        names = os.listdir(state_dir)[:SCRUB_MAX_SESSIONS]
    except OSError:
        return
    now = time.time()
    for name in names:
        if time.monotonic() > deadline:
            break
        if name == own:
            continue
        session_dir = os.path.join(state_dir, name)
        directory = os.path.join(session_dir, "turns")
        if os.path.islink(session_dir) or os.path.islink(directory):
            continue
        if not os.path.isdir(directory):
            continue
        other = TurnState.at(core, directory)
        if not other.names("turn-"):
            continue
        fd = other.lock(time.monotonic())
        if fd is None:
            continue
        try:
            other.scrub_sent(now)
        finally:
            os.close(fd)


def _open_state(
    core: Any, adapter: Any, env: Any, session_id: str
) -> tuple[Any, TurnState] | None:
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
    fresh: bool = False,
    back_off: bool = False,
) -> dict[str, Any] | None:
    """The session's decision; ``None`` = unknown (do not send).

    The cached one unless ``fresh`` (session start); else, when ``may_fetch``,
    one ``get_context_info`` call. A failed fresh read removes the cached
    decision: a fetch failure means do not send.
    """
    if not fresh:
        cached = state.read("decision")
        if (
            cached is not None
            and cached.get("context_id") == config.context_id
            and isinstance(cached.get("send"), bool)
        ):
            return cached
    if not may_fetch:
        return None
    if fresh:
        state.remove("decision")
    elif (
        back_off
        and os.path.exists(state.path("read-failed"))
        and state.age("read-failed") < READ_RETRY_S
    ):
        return None  # a read failed moments ago: do not hold up this event with another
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
        if stage in AUTH_STAGES:
            stop_sending(state, "credential refused")
            return state.read("decision")
        state.write("read-failed", {})
        return None
    if server_failure(payload):
        core._debug("turns server failure")
        state.write("read-failed", {})
        return None
    state.remove("read-failed")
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
        "decision",
        {
            "context_id": state.context_id,
            "send": False,
            "type": None,
            "stopped": reason,
        },
    )
    state.clear_kept()


def _session_start(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, deadline: float
) -> None:
    """Read the setting anew at every session start (startup, resume, clear, compact)."""
    session_id = valid_id(event.get("session_id"))
    if session_id is None:
        return
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return
    config, state = opened
    fd = state.lock(deadline - LOCK_RESERVE_S)
    if fd is None:
        # Deliberate: the holder is a Stop of this session; the decision stays as
        # it is and is read again at the next session start.
        core._debug("turns lock")
        return
    try:
        session_decision(core, adapter, env, config, state, deadline, True, fresh=True)
        state.scrub_sent(time.time())
        scrub_other_sessions(core, state, deadline - LOCK_RESERVE_S)
    finally:
        os.close(fd)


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
    if (
        payload.get("error") == "conflict"
        and payload.get("reason") == "store_turns_off"
    ):
        return "stop"
    if "store_turns_paused" in payload:
        return "stop"
    if (
        payload.get("error") == "quota_exceeded"
        and payload.get("quota_type") in STOP_QUOTA_TYPES
    ):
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
    """Send one turn: ``sent`` / ``drop`` / ``stop`` / ``unknown`` (no answer) / ``skip``.

    ``skip``: no user words (an image-only prompt) or no reply text - nothing to
    store as the turn was said, so nothing is sent and nothing is kept.
    """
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
    if (
        last is not None
        and last.get("external_id") == external_id
        and last.get("sha256") == digest
    ):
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
        if stage in AUTH_STAGES:
            stop_sending(state, "credential refused")
            return "stop"
        if stage not in TOO_LARGE_STAGES:
            return "unknown"
        outcome = "drop"
    else:
        outcome = reply_outcome(payload)
    if outcome == "unknown":
        core._debug("turns server failure")
        return outcome
    if outcome == "stop":
        core._debug("turns stopped for the session")
        stop_sending(
            state, str(payload.get("reason") or payload.get("error") or "refused")
        )
        return outcome
    if outcome == "drop":
        core._debug("turns refused")
    state.write("last", {"external_id": external_id, "sha256": digest})
    return outcome


# ---------------------------------------------------------------------------
# Claude Code: Stop reads its turn from the transcript
# ---------------------------------------------------------------------------


def _claude_stop(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float
) -> None:
    session_id = valid_id(event.get("session_id"))
    transcript = event.get("transcript_path")
    if (
        session_id is None
        or event.get("agent_id")
        or not isinstance(transcript, str)
        or not os.path.isabs(transcript)
        or not transcript.endswith(".jsonl")
    ):
        return  # deliberate: not a main-session Stop this hook can read
    prompt_id = valid_id(event.get("prompt_id"))
    opened = _open_state(core, adapter, env, session_id)
    if opened is None:
        return  # deliberate: no configuration, no private state - nothing may be sent
    config, state = opened
    deadline = started + CLAUDE_BUDGET_S
    fd = state.lock(deadline - LOCK_RESERVE_S)
    if fd is None:
        core._debug("turns lock")
        if prompt_id is not None and _may_keep(state):
            state.add_pending(prompt_id, attempt=False)  # the next Stop sends it
        return
    try:
        decision = session_decision(core, adapter, env, config, state, deadline, True)
        if decision is None:
            if prompt_id is not None:
                # Unknown: sent once the setting is read.
                state.add_pending(prompt_id, attempt=False)
            return
        if not sends(decision):
            return  # deliberate: this context does not store turns (rule 1)
        try:
            current = find_turn(transcript, prompt_id, deadline)
        except OutOfTime:
            core._debug("turns transcript read out of time")
            if prompt_id is not None:
                state.add_pending(prompt_id, attempt=False)
            return
        if current is None:
            if prompt_id is not None:
                state.add_pending(
                    prompt_id
                )  # not in the transcript yet; bounded retries
            return  # without a prompt id: no turn with a reply to pair (old Claude Code)
        # Without a prompt id (Claude Code before it had one) the final message
        # can only be paired with the last prompt when that prompt already has a
        # reply in the transcript: a prompt queued behind it never takes it.
        pair = current.is_last and (prompt_id is not None or bool(current.parts))
        _claude_send(
            core,
            adapter,
            env,
            config,
            state,
            decision,
            session_id,
            current,
            event.get("last_assistant_message") if pair else None,
            deadline,
            prompt_id,
        )
        # Rule 3: earlier turns whose send got no answer, after the current one
        # (it has the budget first); never the current turn a second time.
        for key in state.pending_keys():
            if key in (current.key, prompt_id):
                continue
            if time.monotonic() > deadline - MIN_CALL_S:
                break  # they stay pending for the next Stop
            try:
                turn = find_turn(transcript, key, deadline)
            except OutOfTime:
                break
            if turn is None or turn.key == current.key:
                state.add_pending(key)  # counted: a key that never resolves is given up
                continue
            outcome = _claude_send(
                core,
                adapter,
                env,
                config,
                state,
                decision,
                session_id,
                turn,
                None,
                deadline,
                key,
            )
            if outcome == "stop":
                return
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
    turn: Turn,
    last_message: Any,
    deadline: float,
    wanted: str | None,
) -> str:
    """Send ``turn`` and settle its pending entry (and that of ``wanted``, the id it was asked by)."""
    if state.given_up(turn.key):
        if wanted is not None and wanted != turn.key:
            state.remove_pending(wanted)
        return "skip"  # deliberate: MAX_ATTEMPTS sends or STALE_S without an answer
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
        join_assistant(turn.parts, last_message),
        deadline,
    )
    if outcome == "unknown":
        state.add_pending(turn.key)
    elif outcome != "stop":
        state.remove_pending(turn.key)
    if wanted is not None and wanted != turn.key and outcome != "stop":
        state.remove_pending(wanted)
    return outcome


def join_assistant(parts: list[str], last_message: Any) -> str:
    """The assistant's text blocks of the turn, completed with ``last_assistant_message``.

    Claude Code's hooks reference: the transcript is not guaranteed to hold the
    final message at ``Stop`` on every version, so the field is appended when
    the transcript text does not already end with it. The caller passes it only
    for the turn it belongs to.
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

    ``""`` is a turn boundary without words: a prompt made of an image or a
    file only. Its turn is never stored (nothing the user said to store), and
    its reply never joins the turn before it.

    Decided per line, so a transcript written partly by an older Claude Code
    reads the same way before and after an upgrade. A line with ``origin``
    starts a turn when the person typed it (``origin.kind == "human"``; a
    background task's notification or a peer agent's message is not the user),
    and ``!`` shell input alone does not (no model turn follows it). A line
    without ``origin`` starts one when its ``turnOrigin``, if any, is ``human``
    or ``sdk`` (a headless ``claude -p`` prompt) and it holds words or an image
    after the harness wrappers are removed; with a ``turnOrigin`` a slash
    command is a local command's echo, without one (an older version) it is
    the user's ``/name args``. Tool results, injected lines, sub-agent lines
    and compaction summaries never start a turn.
    """
    if record.get("type") != "user" or _skipped(record):
        return None
    message = record.get("message")
    if not isinstance(message, dict):
        return None
    content = message.get("content")
    other = False
    if isinstance(content, str):
        texts = [content]
    elif isinstance(content, list):
        texts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_result":
                return None
            if kind == "text" and isinstance(block.get("text"), str):
                texts.append(block["text"])
            elif kind in ("image", "document"):
                other = True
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
        text = clean_user_text(joined, turn_origin is None)
    if text:
        return text
    return "" if other else None


def assistant_text(record: dict[str, Any]) -> str | None:
    """The text blocks of an assistant line (no tool calls, no thinking), or ``None``."""
    if record.get("type") != "assistant":
        return None
    message = record.get("message")
    if (
        _skipped(record)
        or record.get("isApiErrorMessage") is True
        or not isinstance(message, dict)
    ):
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
        if isinstance(b, dict)
        and b.get("type") == "text"
        and isinstance(b.get("text"), str)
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
        self,
        key: str,
        index: int | None,
        user_text: str,
        parts: list[str],
        is_last: bool,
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
        if not stat.S_ISREG(st.st_mode) or (
            os.name == "posix" and st.st_uid != os.getuid()
        ):
            os.close(fd)
            return None
        return os.fdopen(fd, "rb")
    except OSError:
        os.close(fd)
        return None


def _replies_after(fh: Any, offset: int, deadline: float) -> tuple[list[str], bool]:
    """The assistant text after the prompt line at ``offset``, up to the next turn boundary;
    ``True`` when no boundary follows (the turn is the transcript's last)."""
    fh.seek(offset)
    fh.readline()  # the prompt line itself
    parts: list[str] = []
    for raw in fh:
        if time.monotonic() > deadline:
            raise OutOfTime()
        if b'"user"' in raw:
            record = _record(raw)
            if record is not None and prompt_text(record) is not None:
                return parts, False
        if b'"assistant"' in raw:
            record = _record(raw)
            text = assistant_text(record) if record is not None else None
            if text is not None:
                parts.append(text)
    return parts, True


def find_turn(path: str, wanted: str | None, deadline: float) -> Turn | None:
    """The turn of ``wanted`` in a Claude Code transcript, read from its end.

    ``wanted`` is the ``prompt_id`` of a Stop event (or a pending key): the
    last line carrying it as ``promptId`` (or ``uuid``) is found, then the turn
    boundary at or before it - the person's prompt, or for a background task's
    notification the prompt whose turn it joins. ``None`` (no prompt id) takes
    the last prompt that already has a reply after it, so a prompt queued
    behind the turn that stopped is passed over. The turn is that prompt and
    the assistant's text up to the next boundary. Only the tail that holds the
    turn is read; ``OutOfTime`` when the deadline passes first. ``None`` when
    the transcript is not a regular file of this user or holds no such turn.
    """
    fh = _open_transcript(path)
    if fh is None:
        return None
    with fh:
        size = os.fstat(fh.fileno()).st_size
        needle = wanted.encode("ascii") if wanted is not None else None
        found = wanted is None
        first_boundary = True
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
            user_text = prompt_text(record)
            if user_text is None:
                continue
            key = turn_key(record)
            if key is None:
                return None
            resume_at = fh.tell()
            parts, is_last = _replies_after(fh, offset, deadline)
            fh.seek(resume_at)
            if wanted is None and not parts:
                first_boundary = False
                continue  # a prompt with no reply yet: look at the one before it
            position = record.get("turnPosition")
            index = position.get("promptIndex") if isinstance(position, dict) else None
            if not isinstance(index, int) or isinstance(index, bool) or index < 1:
                index = None
            return Turn(key, index, user_text, parts, is_last and first_boundary)
    return None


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


def _codex_prompt(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float
) -> None:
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
        return  # deliberate: the prompt is not kept, so this turn is not stored
    try:
        decision = session_decision(core, adapter, env, config, state, 0.0, False)
        if not sends(decision):
            return
        name = turn_file(turn_id)
        kept = state.read(name)
        if (
            kept is not None
            and kept.get("turn_id") == turn_id
            and (
                sent_text_expired(kept, time.time())
                or (kept.get("status") == "sent" and "prompts" not in kept)
            )
        ):
            # Deliberate (#3130): past SENT_KEEP_S the turn keeps no text, and a
            # send of the new input alone would replace the stored turn with less.
            core._debug("turns input after a sent turn")
            state.write(name, sent_stub(kept))
            return
        if kept is not None and kept.get("turn_id") == turn_id:
            prompts = kept.get("prompts")
            prompts = (
                [p for p in prompts if isinstance(p, str)]
                if isinstance(prompts, list)
                else []
            )
        else:
            kept, prompts = None, []
        # Input given while the turn runs arrives with the same turn_id.
        prompts.append(clean_text(prompt))
        if sum(len(p) for p in prompts) > TURN_CONTENT_CAP_CHARS:
            core._debug("turns turn too large")
            state.remove(name)
            return
        record = dict(kept or {}, turn_id=turn_id, prompts=prompts)
        record.setdefault("status", "open")
        state.write(name, record)
        _prune_codex_turns(state, keep=name)
    finally:
        os.close(fd)


def _prune_codex_turns(state: TurnState, keep: str) -> None:
    """Drop other turns that are sent, stale, or beyond the bound; never one still to send."""
    others = [n for n in state.names("turn-") if n != keep]
    alive = []
    for entry in others:
        data = state.read(entry)
        first = _number(data.get("first")) if data is not None else None
        # A pending turn ages from its first failure, an open one from its prompt.
        age = time.time() - first if first is not None else state.age(entry)
        if data is None or data.get("status") == "sent" or age > STALE_S:
            state.remove(entry)
        else:
            alive.append(entry)
    for entry in alive[:-MAX_PENDING]:
        state.remove(entry)


def _codex_stop(
    core: Any, adapter: Any, event: dict[str, Any], env: Any, started: float
) -> None:
    """Send the kept prompt with the turn's replies; earlier unanswered turns after it."""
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
        # Deliberate: Codex runs a session's hooks one at a time, so the lock is
        # only held by a hook of another process stuck past its own timeout.
        core._debug("turns lock")
        return
    try:
        state.scrub_sent(time.time())
        # Normally read at SessionStart; asked here only when that read failed, and
        # not again within READ_RETRY_S of a failed read (this hook is synchronous).
        decision = session_decision(
            core, adapter, env, config, state, deadline, True, back_off=True
        )
        if decision is None or not sends(decision):
            return  # no prompt was kept for this turn either (UserPromptSubmit needs "send")
        name = turn_file(turn_id)
        kept = state.read(name)
        reply = event.get("last_assistant_message")
        # Deliberate when nothing was kept: UserPromptSubmit keeps a prompt only
        # while the session sends (no decision then, no prompt now), and a turn
        # given up or pruned is not sent again. A null reply sends nothing yet.
        if (
            kept is not None
            and kept.get("turn_id") == turn_id
            and isinstance(reply, str)
        ):
            if (
                _codex_send(
                    core,
                    adapter,
                    env,
                    config,
                    state,
                    decision,
                    session_id,
                    name,
                    kept,
                    reply,
                    deadline,
                )
                == "stop"
            ):
                return
        for entry in state.names("turn-"):
            if entry == name or time.monotonic() > deadline - MIN_CALL_S:
                continue
            other = state.read(entry)
            if other is not None and other.get("status") == "pending":
                outcome = _codex_send(
                    core,
                    adapter,
                    env,
                    config,
                    state,
                    decision,
                    session_id,
                    entry,
                    other,
                    None,
                    deadline,
                )
                if outcome == "stop":
                    return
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
    """Send one kept turn with all its replies.

    A blocking Stop hook continues the same Codex turn (``core/src/session/turn.rs``
    at 0.145.0: same ``turn_context.sub_id``, ``stop_hook_active`` true), so a
    second Stop of a turn adds its message to the replies instead of replacing
    the first one. A sent turn keeps its text for ``SENT_KEEP_S`` (#3130); a
    continuation after that is not sent, since a send without the earlier text
    would replace the stored turn with less.
    """
    if sent_text_expired(kept, time.time()) or (
        kept.get("status") == "sent" and "prompts" not in kept
    ):
        core._debug("turns continuation after a sent turn")
        state.write(name, sent_stub(kept))
        return "skip"
    turn_id = valid_id(kept.get("turn_id"))
    prompts = kept.get("prompts")
    stored = kept.get("replies")
    replies = (
        [r for r in stored if isinstance(r, str)] if isinstance(stored, list) else []
    )
    if isinstance(reply, str) and reply.strip():
        reply = clean_text(reply).strip()
        if not replies or _normalized(replies[-1]) != _normalized(reply):
            replies.append(reply)
    if turn_id is None or not isinstance(prompts, list) or not replies:
        if turn_id is None or not isinstance(prompts, list):
            state.remove(name)
        return "skip"  # deliberate: nothing the assistant said yet (a null reply)
    first = _number(kept.get("first"))
    attempts = _number(kept.get("attempts")) or 0
    if kept.get("status") == "pending" and (
        attempts >= MAX_ATTEMPTS
        or (first is not None and time.time() - first > STALE_S)
    ):
        state.remove(name)
        core._debug("turns gave up a turn")
        return "skip"  # deliberate: MAX_ATTEMPTS sends or STALE_S without an answer
    user_text = "\n\n".join(
        p.strip() for p in prompts if isinstance(p, str) and p.strip()
    )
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
        "\n\n".join(replies),
        deadline,
    )
    if outcome == "stop":
        return outcome
    record = {"turn_id": turn_id, "prompts": prompts, "replies": replies}
    sent_at = _number(kept.get("sent_at"))
    if sent_at is not None:
        record["sent_at"] = sent_at  # a continuation of a sent turn keeps its window
    if outcome == "unknown":
        record.update(
            status="pending",
            first=first if first is not None else time.time(),
            attempts=int(attempts) + 1,
        )
        state.write(name, record)
    elif outcome in ("sent", "drop"):
        # Kept with its text for SENT_KEEP_S from this send, so a continuation
        # adds to it; then a stub (#3130). The next turn's prompt removes it.
        record.update(status="sent", sent_at=time.time())
        state.write(name, record)
    return outcome
