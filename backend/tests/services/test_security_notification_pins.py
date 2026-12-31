"""The notice of an authorized app on the default host profile, recorded (#3412).

The Redis commands and key names of each step, the log lines, what the e-mail service
and the notice task are handed, and the digest of the rendered text. Recorded with no
``HOST_PROFILES`` entry and with a listed one. The literals are never edited to follow
a change.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from services import security_notification_service as sns
from services.security_notification_service import SecurityEvent, SecurityOccurrence
from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration._oauth_profile_pins import AsyncRedisRecorder

pytestmark = pytest.mark.asyncio

EVENT = SecurityEvent.OAUTH_CLIENT_AUTHORIZED
STATES: dict[str, tuple[Any, ...]] = {"empty": (), "listed": (LISTED,)}
_WINDOW_ID = re.compile(r"[0-9a-f]{32}")

#: The Redis commands and the log lines of one step.
Step = tuple[list[str], list[tuple[str, Any]]]


class _Recorder(AsyncRedisRecorder):
    """Also records every key of one ``delete`` and the pattern of the scan."""

    def delete(self, *keys: str) -> Any:
        self.commands.append(("delete", " ".join(sorted(keys))))
        return self.fake.delete(*keys)

    def scan_iter(self, *, match: str, count: int) -> Any:
        self.commands.append(("scan_iter", match))
        return self.fake.scan_iter(match=match, count=count)


class Flow:
    """The notice task and the flush job over a recorded Redis client.

    ``notice`` is how the keys name the account and the event; ``given`` goes to the
    notice task beside what the pins hand it.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        notice: str = "owner:oauth_client_authorized",
        **given: Any,
    ) -> None:
        self.notice = notice
        self.given = given
        self.redis = _Recorder()
        self.email = MagicMock()
        self.email.send_security_notification = AsyncMock(return_value=True)
        self._windows: dict[str, str] = {}
        monkeypatch.setattr(sns, "get_redis_client", lambda: self.redis)
        monkeypatch.setattr(
            sns, "resolve_deliverable_address", AsyncMock(return_value="owner@example.test")
        )

    @staticmethod
    @asynccontextmanager
    async def _session() -> AsyncIterator[MagicMock]:
        yield MagicMock()

    def _named(self, key: str) -> str:
        key = key.replace("security_notify:", "").replace(self.notice, "<notice>")
        return _WINDOW_ID.sub(
            lambda found: self._windows.setdefault(found[0], f"<window-{len(self._windows) + 1}>"),
            key,
        )

    async def _record(self, step: Any) -> Step:
        self.redis.commands.clear()
        with capture_logs() as logs:
            await step
        commands = [f"{name} {self._named(key)}".strip() for name, key in self.redis.commands]
        return commands, [(entry["event"], entry.get("security_event")) for entry in logs]

    async def notify(self) -> Step:
        return await self._record(
            sns.notify_security_event(
                "owner",
                EVENT,
                ip="192.0.2.10",
                user_agent="agent/1.0",
                client_name="Some App",
                session_factory=self._session,
                email_service=self.email,
                **self.given,
            )
        )

    async def flush(self) -> Step:
        window = sns.get_settings().security_notification_window_seconds
        return await self._record(
            sns.flush_due_security_notifications(
                now_score=sns._now_score() + window + 1,
                session_factory=self._session,
                email_service=self.email,
            )
        )

    async def purge(self) -> Step:
        return await self._record(sns.purge_user_notification_state("owner"))


#: Step of a window -> its Redis commands and its log lines.
WINDOW: dict[str, Step] = {
    "first": (
        ["watch open:<notice>", "get open:<notice>", "multi", "set open:<notice>"],
        [("security_notification_sent", "oauth_client_authorized")],
    ),
    "second": (
        ["watch open:<notice>", "get open:<notice>", "multi", "set open:<notice>"],
        [("security_notification_sent", "oauth_client_authorized")],
    ),
    "fourth": (
        [
            "watch open:<notice>",
            "get open:<notice>",
            "multi",
            "rpush buffer:<notice>:<window-1>",
            "ltrim buffer:<notice>:<window-1>",
            "incr count:<notice>:<window-1>",
            "expire buffer:<notice>:<window-1>",
            "expire count:<notice>:<window-1>",
            "zadd due",
        ],
        [("security_notification_buffered", "oauth_client_authorized")],
    ),
    "flush": (
        [
            "zrangebyscore due",
            "zrangebyscore due",
            "set lock:<notice>:<window-1>",
            "watch open:<notice>",
            "zscore due",
            "get open:<notice>",
            "lrange buffer:<notice>:<window-1>",
            "get count:<notice>:<window-1>",
            "multi",
            "zrem due",
            "delete open:<notice>",
            "rpush claim:buffer:<notice>:<window-1>",
            "ltrim claim:buffer:<notice>:<window-1>",
            "expire claim:buffer:<notice>:<window-1>",
            "incrby claim:count:<notice>:<window-1>",
            "expire claim:count:<notice>:<window-1>",
            "delete buffer:<notice>:<window-1>",
            "watch lock:<notice>:<window-1>",
            "get lock:<notice>:<window-1>",
            "multi",
            "delete lock:<notice>:<window-1>",
            "lrange claim:buffer:<notice>:<window-1>",
            "get claim:count:<notice>:<window-1>",
            "get meta:<notice>:<window-1>",
            "delete attempts:<notice>:<window-1> claim:buffer:<notice>:<window-1> "
            "claim:count:<notice>:<window-1> meta:<notice>:<window-1>",
        ],
        [("security_notification_sent", "oauth_client_authorized")],
    ),
}
#: The same of a first notice whose send fails.
FAILED: Step = (
    [
        "watch open:<notice>",
        "get open:<notice>",
        "multi",
        "set open:<notice>",
        "watch open:<notice>",
        "get open:<notice>",
        "lrange buffer:<notice>:<window-1>",
        "get count:<notice>:<window-1>",
        "multi",
        "zrem due",
        "delete open:<notice>",
        "delete buffer:<notice>:<window-1>",
        "rpush claim:buffer:<notice>:<window-2>",
        "expire claim:buffer:<notice>:<window-2>",
        "set claim:count:<notice>:<window-2>",
        "set attempts:<notice>:<window-2>",
        "set meta:<notice>:<window-2>",
        "zadd due",
    ],
    [
        ("security_notification_send_failed", "oauth_client_authorized"),
        ("security_notification_window_closed", "oauth_client_authorized"),
        ("security_notification_retry_scheduled", "oauth_client_authorized"),
    ],
)
#: The erasure of the account after it, up to the one ``delete``.
PURGE: list[str] = ["zscan_iter due", "zrem due", "scan_iter *:owner:*"]
#: The keys of the notice that waits for its retry.
PARKED: list[str] = [
    "attempts:<notice>:<window-2>",
    "claim:buffer:<notice>:<window-2>",
    "claim:count:<notice>:<window-2>",
    "meta:<notice>:<window-2>",
]


@pytest.fixture(params=STATES)
def flow(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Flow:
    use_profiles(monkeypatch, *STATES[request.param])
    return Flow(monkeypatch)


async def test_the_steps_of_a_window(flow: Flow) -> None:
    first = await flow.notify()
    second = await flow.notify()
    await flow.notify()
    fourth = await flow.notify()
    flushed = await flow.flush()
    assert {"first": first, "second": second, "fourth": fourth, "flush": flushed} == WINDOW


async def test_a_failed_first_send_and_the_purge(flow: Flow) -> None:
    flow.email.send_security_notification.return_value = False
    failed = await flow.notify()
    purged = await flow.purge()
    assert failed == FAILED
    commands, logs = purged
    assert (commands[:-1], logs) == (PURGE, [])
    pointers = [f"open:owner:{event.value}" for event in SecurityEvent if event != EVENT]
    name, *keys = commands[-1].split()
    assert name == "delete"
    assert sorted(keys) == sorted([*PARKED, "open:<notice>", *pointers])


async def test_what_the_email_service_is_handed(flow: Flow) -> None:
    for _ in range(4):
        await flow.notify()
    await flow.flush()
    sent = [call.kwargs for call in flow.email.send_security_notification.await_args_list]
    assert [call.args for call in flow.email.send_security_notification.await_args_list] == [()] * 4
    for kwargs in sent:
        assert set(kwargs) == {
            "to_email",
            "event",
            "occurrences",
            "digest",
            "window_minutes",
            "profile_page_url",
            "total",
        }
        assert kwargs["event"] == "oauth_client_authorized"
        assert type(kwargs["event"]) is str
        assert kwargs["profile_page_url"].endswith("/profile")
    assert [kwargs["digest"] for kwargs in sent] == [False, False, False, True]


async def test_what_the_notice_task_is_handed() -> None:
    tasks = MagicMock()
    sns.schedule_security_notification(tasks, user_id="owner", event=EVENT, client_id="client")
    ((task, user_id, event), kwargs) = tasks.add_task.call_args
    assert (task, user_id, event) == (sns.notify_security_event, "owner", EVENT)
    assert set(kwargs) == {
        "ip",
        "user_agent",
        "occurred_at",
        "key_name",
        "client_id",
        "client_name",
        "sign_in_method",
        "actor_user_id",
    }
    assert isinstance(kwargs.pop("occurred_at"), datetime)
    assert {name: value for name, value in kwargs.items() if value is not None} == {
        "client_id": "client"
    }


#: (digest, password sign-in) -> the SHA-256 of the subject and the body.
RENDERED: dict[tuple[bool, bool], str] = {
    (False, True): "07292a1350eeb1628c65b82636a32cae2e43ac1be1b9089115a72f3847c92c62",
    (False, False): "0e7beba6aac56060e3fac5a1bfe68a753fbadf1bf9fca9a2145fd34bfea0e258",
    (True, True): "a725038acc1520e1f936fcdd775c3b19bbd6292e0ef6237eb11cde0a6a8e958e",
    (True, False): "75bc0457b8eed97ddf52e0f980c3eb05c197369f009a051fccc95f644ab03473",
}


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("password_login", [True, False])
@pytest.mark.parametrize("digest", [False, True])
async def test_the_text(monkeypatch, digest: bool, password_login: bool, state: str) -> None:
    use_profiles(monkeypatch, *STATES[state])
    monkeypatch.setattr(sns.get_settings(), "password_login_enabled", password_login)
    occurrence = SecurityOccurrence(
        occurred_at="2026-01-02T03:04:05 UTC",
        ip="192.0.2.10",
        user_agent="agent/1.0",
        client_name="Some App",
    )
    rendered = sns.render_security_notification(
        EVENT,
        [occurrence] * (2 if digest else 1),
        digest=digest,
        window_minutes=10,
        profile_page_url="https://memory.example.test/profile",
        total=5 if digest else None,
    )
    found = hashlib.sha256(json.dumps(rendered).encode()).hexdigest()
    assert found == RENDERED[digest, password_login]
