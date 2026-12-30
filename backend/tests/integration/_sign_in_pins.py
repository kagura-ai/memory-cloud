"""Recording helpers for the pins of the sign-in routes on PostgreSQL (#3389).

A pin holds what one path does as literals: its answer, the sign-in records,
the commands of the session store's Redis client and the shapes of its SQL
statements. The helpers here only record and shorten; the literals are in the
tests.
"""

from __future__ import annotations

import re
import sys
from collections.abc import AsyncIterator, Iterable, Mapping
from typing import Any

import fakeredis.aioredis

import db.base
import db.redis
from auth.session import SessionManager
from tests.api._profile_requests import in_index_order
from tests.api.test_session_mfa_gate import RecordingRedis
from tests.auth._host_profiles import recording_store

_LOCKS = ("FOR NO KEY UPDATE", "FOR KEY SHARE", "FOR UPDATE", "FOR SHARE")
_CALL = re.compile(r"^SELECT (\w+)\(")
_DIGEST = re.compile(r"\b[0-9a-f]{64}\b")
_TABLE = {
    "SELECT": re.compile(r"\bFROM (\w+)"),
    "INSERT": re.compile(r"^INSERT INTO (\w+)"),
    "UPDATE": re.compile(r"^UPDATE (\w+)"),
    "DELETE": re.compile(r"^DELETE FROM (\w+)"),
}


def _rebind(monkeypatch, name: str, real: Any, replacement: Any) -> None:
    """Replace ``name`` in every imported module that holds ``real`` under it."""
    for module in list(sys.modules.values()):
        if getattr(module, "__dict__", {}).get(name) is real:
            monkeypatch.setattr(module, name, replacement)


def bind_get_db(monkeypatch, maker: Any) -> None:
    """Run every ``get_db`` session of the application on ``maker``'s engine.

    Replaces ``db.base.get_db`` and each name an already imported module holds
    for it, so the statement recorder of that engine sees every session of the
    path.
    """

    async def _get_db() -> AsyncIterator[Any]:
        async with maker() as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    _rebind(monkeypatch, "get_db", db.base.get_db, _get_db)


def bind_async_redis(monkeypatch) -> Any:
    """Give the application's asyncio Redis client a fake of its own; return it."""
    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _rebind(monkeypatch, "get_redis_client", db.redis.get_redis_client, lambda: fake)
    return fake


class RecordedPipeline:
    """A real pipeline of the fake (WATCH, MULTI, transactions) that records its commands."""

    def __init__(self, recording: RecordingRedis) -> None:
        self._recording = recording
        self._pipe = recording.fake.pipeline(transaction=True)

    def __enter__(self) -> RecordedPipeline:
        self._pipe.__enter__()
        return self

    def __exit__(self, *exc: Any) -> None:
        self._pipe.__exit__(*exc)

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._pipe, name)
        if not callable(real) or name in ("execute", "reset"):
            return real

        def _call(*args: Any, **kwargs: Any) -> Any:
            self._recording.commands.append((name, args[0] if args else ""))
            result = real(*args, **kwargs)
            return self if result is self._pipe else result

        return _call


def watching_store(monkeypatch, ttl: int) -> tuple[SessionManager, RecordingRedis]:
    """``recording_store`` whose pipelines support WATCH, as the sign-in sweep needs."""
    manager, recording = recording_store(monkeypatch, ttl)
    monkeypatch.setattr(
        recording, "pipeline", lambda transaction=True: RecordedPipeline(recording), raising=False
    )
    return manager, recording


def shape(statement: str) -> str:
    """Verb, main table and row lock of a recorded statement.

    ``SELECT users FOR UPDATE``, ``INSERT audit_logs``, ``SAVEPOINT``; a
    function called on its own keeps its name: ``SELECT pg_advisory_xact_lock``.
    """
    verb = statement.split(" ", 1)[0].upper()
    if verb not in _TABLE:
        return "RELEASE SAVEPOINT" if statement.startswith("RELEASE") else verb
    table = _TABLE[verb].search(statement)
    if table is None:
        call = _CALL.search(statement)
        return f"{verb} {call.group(1) if call else '-'}"
    name = table.group(1)
    lock = next((lock for lock in _LOCKS if lock in statement), None)
    return f"{verb} {name} {lock}" if lock else f"{verb} {name}"


def shapes(statements: Iterable[str]) -> list[str]:
    return [shape(statement) for statement in statements]


def commands(recording: Any, tokens: Mapping[str, str]) -> list[tuple[str, str]]:
    """The recorded Redis commands with the run's random parts named.

    ``tokens`` maps a random value to its name (``{"abc": "<state>"}``);
    longer values first, so one that contains another is replaced whole. What
    is left of a SHA-256 digest is ``<digest>``.
    """
    names = sorted(tokens.items(), key=lambda item: len(item[0]), reverse=True)
    named: list[tuple[str, str]] = []
    for command, key in recording.commands:
        for value, name in names:
            key = str(key).replace(value, name)
        named.append((command, _DIGEST.sub("<digest>", key)))
    return in_index_order(named)
