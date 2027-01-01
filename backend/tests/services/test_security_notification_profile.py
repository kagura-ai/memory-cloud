"""The notice of an app authorized on an additional host profile (#3412).

It has a window, a link and a text of its own. The keys are those of the default
notice with the profile after the event, so the steps of a window are the recorded
ones of ``test_security_notification_pins.py``.
"""

from __future__ import annotations

import inspect
import json
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from structlog.testing import capture_logs

from config.host_profiles import HostProfile
from services import security_notification_service as sns
from services.email_providers.resend import ResendEmailService
from services.email_service import EmailService, LoggingEmailService
from services.security_notification_service import SecurityEvent, SecurityOccurrence
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.services.test_security_notification_pins import EVENT, FAILED, WINDOW, Flow

pytestmark = pytest.mark.asyncio

NAMED = replace(SECOND, display_name="Second Notes")
KEY = "oauth_client_authorized@second"
WINDOW_ID = "0123456789abcdef0123456789abcdef"
OCCURRENCE = SecurityOccurrence(
    occurred_at="2026-01-02T03:04:05 UTC",
    ip="192.0.2.10",
    user_agent="agent/1.0",
    client_name="Some App",
)


@pytest.fixture(autouse=True)
def _profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, NAMED, THIRD)


@pytest.fixture
def flow(monkeypatch: pytest.MonkeyPatch) -> Flow:
    return Flow(monkeypatch, f"owner:{KEY}", host_profile="second")


def _sent(flow: Flow) -> list[dict[str, Any]]:
    return [call.kwargs for call in flow.email.send_security_notification.await_args_list]


# --- the identity of a notice ---------------------------------------------------------------


async def test_the_event_key_names_an_additional_profile_only() -> None:
    assert sns._event_key(EVENT, "default") == "oauth_client_authorized"
    assert sns._event_key(EVENT, "second") == KEY
    for host_profile in ("default", "second", "a.b_c-9"):
        assert sns._split_event_key(sns._event_key(EVENT, host_profile)) == (EVENT, host_profile)
    assert "@" not in "".join(SecurityEvent)


@pytest.mark.parametrize("event_key", ["no_such_event", "no_such_event@second", "@second", ""])
async def test_an_unknown_event_is_refused(event_key: str) -> None:
    with pytest.raises(ValueError):
        sns._split_event_key(event_key)


async def test_what_the_notice_task_is_handed() -> None:
    def handed(**kwargs: Any) -> dict[str, Any]:
        tasks = MagicMock()
        sns.schedule_security_notification(tasks, user_id="owner", event=EVENT, **kwargs)
        return tasks.add_task.call_args.kwargs

    assert set(handed(host_profile="second")) - set(handed()) == {"host_profile"}
    assert handed(host_profile="second")["host_profile"] == "second"
    assert set(handed(host_profile="default")) == set(handed())


# --- the window ------------------------------------------------------------------------------


async def test_the_steps_are_those_of_the_default_notice(flow: Flow) -> None:
    steps = {"first": await flow.notify(), "second": await flow.notify()}
    await flow.notify()
    steps |= {"fourth": await flow.notify(), "flush": await flow.flush()}
    assert {name: step[0] for name, step in steps.items()} == {
        name: step[0] for name, step in WINDOW.items()
    }
    assert {name: step[1] for name, step in steps.items()} == {
        "first": [("security_notification_sent", KEY)],
        "second": [("security_notification_sent", KEY)],
        "fourth": [("security_notification_buffered", "oauth_client_authorized")],
        "flush": [("security_notification_sent", KEY)],
    }


async def test_the_due_entry_names_the_profile(flow: Flow) -> None:
    for _ in range(4):
        await flow.notify()
    (member,) = await flow.redis.fake.zrange(sns._DUE_KEY, 0, -1)
    assert member.startswith(f"owner|{KEY}|")


async def test_two_profiles_never_share_a_window(monkeypatch) -> None:
    default = Flow(monkeypatch)
    for index in range(5):
        for host_profile in ("default", "second"):
            await sns.notify_security_event(
                "owner",
                EVENT,
                ip=None,
                user_agent=None,
                client_name=f"{host_profile} {index}",
                session_factory=default._session,
                email_service=default.email,
                host_profile=host_profile,
            )
    await default.flush()

    listed: dict[tuple[str | None, bool], list[str | None]] = {}
    for kwargs in _sent(default):
        names = [occurrence.client_name for occurrence in kwargs["occurrences"]]
        listed.setdefault((kwargs.get("service_name"), kwargs["digest"]), []).extend(names)
    assert listed == {
        (None, False): [f"default {index}" for index in range(3)],
        (None, True): ["default 3", "default 4"],
        ("Second Notes", False): [f"second {index}" for index in range(3)],
        ("Second Notes", True): ["second 3", "second 4"],
    }
    digests = [kwargs["total"] for kwargs in _sent(default) if kwargs["digest"]]
    assert digests == [2, 2]


# --- what is sent -----------------------------------------------------------------------------


async def test_the_link_and_the_name_go_with_every_mail(flow: Flow) -> None:
    for _ in range(4):
        await flow.notify()
    await flow.flush()
    sent = _sent(flow)
    assert [kwargs["digest"] for kwargs in sent] == [False, False, False, True]
    for kwargs in sent:
        assert kwargs["event"] == "oauth_client_authorized"
        assert kwargs["profile_page_url"] == "https://second.example.org"
        assert kwargs["service_name"] == "Second Notes"


async def test_a_failed_first_send_is_tried_again_for_the_profile(flow: Flow) -> None:
    flow.email.send_security_notification.return_value = False
    commands, logs = await flow.notify()
    assert commands == FAILED[0]
    assert logs == [(event, KEY) for event, _ in FAILED[1]]

    await flow.flush()  # fails again and is queued again
    flow.email.send_security_notification.return_value = True
    await flow.flush()
    await sns.flush_due_security_notifications(
        now_score=sns._now_score() + 86400, session_factory=flow._session, email_service=flow.email
    )
    sent = _sent(flow)
    assert len(sent) == 3
    assert {(k["service_name"], k["profile_page_url"], k["digest"]) for k in sent} == {
        ("Second Notes", "https://second.example.org", False)
    }
    assert await flow.redis.fake.zcard(sns._DUE_KEY) == 0


async def test_a_digest_is_sent_when_the_entry_is_gone(flow: Flow, monkeypatch) -> None:
    for _ in range(4):
        await flow.notify()
    flow.email.send_security_notification.reset_mock()
    use_profiles(monkeypatch)
    await flow.flush()
    await flow.flush()
    (sent,) = _sent(flow)
    assert "service_name" not in sent
    assert (sent["event"], sent["digest"]) == ("oauth_client_authorized", True)
    assert sent["profile_page_url"] == sns.profile_url()


async def test_a_changed_address_pins_the_window_of_a_profile(flow: Flow) -> None:
    for _ in range(4):
        await flow.notify()
    await sns.notify_email_changed(
        "owner", "before@example.test", ip=None, user_agent=None, email_service=flow.email
    )
    flow.email.send_security_notification.reset_mock()
    await flow.flush()
    (sent,) = _sent(flow)
    assert (sent["to_email"], sent["service_name"]) == ("before@example.test", "Second Notes")


# --- the erasure ------------------------------------------------------------------------------


def _keys(user_id: str, event_key: str) -> list[str]:
    return [
        sns._open_key(user_id, event_key),
        *(
            sns._key(template, user_id, event_key, WINDOW_ID)
            for template in (*sns._WINDOW_KEY_TEMPLATES, sns._LOCK_KEY)
        ),
    ]


@pytest.mark.parametrize("profiles", [(NAMED,), ()], ids=["configured", "entry-gone"])
@pytest.mark.parametrize("erased", ["u-1", "u", "u:x", "u|x"])
async def test_the_erasure_takes_the_keys_of_every_profile(
    monkeypatch, erased: str, profiles: tuple[HostProfile, ...]
) -> None:
    use_profiles(monkeypatch, *profiles)
    flow = Flow(monkeypatch)
    redis = flow.redis.fake
    users = ["u-1", "u", "u:x", "u|x"]
    events = ["oauth_client_authorized", KEY, "api_key_created@a.b_c-9"]
    for user_id in users:
        for event_key in events:
            for key in _keys(user_id, event_key):
                await redis.set(key, "x")
            await redis.zadd(sns._DUE_KEY, {sns._member(user_id, event_key, WINDOW_ID): 1.0})

    await sns.purge_user_notification_state(erased)

    left = {str(key) for key in await redis.keys("security_notify:*")} - {sns._DUE_KEY}
    others = [user_id for user_id in users if user_id != erased]
    assert left == {key for user in others for event in events for key in _keys(user, event)}
    assert set(await redis.zrange(sns._DUE_KEY, 0, -1)) == {
        sns._member(user, event, WINDOW_ID) for user in others for event in events
    }


@pytest.mark.parametrize(
    "key",
    [
        "security_notify:open:u:no_such_event@second",
        "security_notify:open:u:oauth_client_authorized@Second",
        "security_notify:open:u:oauth_client_authorized@",
        f"security_notify:open:u:{KEY}:{WINDOW_ID}",
        f"security_notify:buffer:u:{KEY}",
        f"security_notify:buffer:u:{KEY}:not-a-window",
        f"security_notify:other:u:{KEY}:{WINDOW_ID}",
    ],
)
async def test_the_erasure_leaves_a_key_of_another_form(monkeypatch, key: str) -> None:
    flow = Flow(monkeypatch)
    await flow.redis.fake.set(key, "x")
    await sns.purge_user_notification_state("u")
    assert await flow.redis.fake.exists(key) == 1


# --- the text ---------------------------------------------------------------------------------

FIRST = """\
An app was authorized to access your Second Notes account.

  - An app was authorized to access your account.
    When:        2026-01-02T03:04:05 UTC
    IP address:  192.0.2.10
    Device:      agent/1.0
    App:         "Some App"
                 (the name the app registered itself with)

Wasn't you?
Reset your password with "Forgot password?" on the sign-in page: a reset signs every
browser out and ends the connection of every app.

  https://second.example.org

Type the address yourself or use a bookmark if you prefer. We never ask for your password by email.
You receive this notice for every app you connect; it cannot be turned off.
"""
_ADVICE = """\
Reset your password with "Forgot password?" on the sign-in page: a reset signs every
browser out and ends the connection of every app.
"""


def _text(occurrences: list[SecurityOccurrence], **kwargs: Any) -> tuple[str, str]:
    return sns.render_security_notification(
        EVENT,
        occurrences,
        **{
            "digest": False,
            "window_minutes": 10,
            "profile_page_url": "https://second.example.org",
            "service_name": "Second Notes",
            **kwargs,
        },
    )


@pytest.mark.parametrize("password_login", [True, False])
async def test_the_text_of_a_notice(monkeypatch, password_login: bool) -> None:
    monkeypatch.setattr(sns.get_settings(), "password_login_enabled", password_login)
    subject, body = _text([OCCURRENCE])
    assert subject == "An app was connected to your Second Notes account"
    if password_login:
        assert body == FIRST
    else:
        assert body == FIRST.replace(_ADVICE, "Ask the administrator of this service.\n")


async def test_the_text_of_a_digest() -> None:
    subject, body = _text([OCCURRENCE] * 25, digest=True, total=30)
    assert subject == "An app was connected to your Second Notes account (30 more times)"
    assert body.startswith(
        "An app was authorized to access your Second Notes account.\n"
        "This is a follow-up to the security notices we sent you a few minutes ago.\n"
        "Since then the same authorization happened 30 more times, within 10 minutes of the first:\n"
    )
    assert body.count("  - An app was authorized to access your account.") == 20
    assert "  ... and 10 more.\n" in body
    assert "kagura" not in (subject + body).lower()

    subject, body = _text([], digest=True, total=1)
    assert subject.endswith("(1 more time)")
    assert (
        "  1 occurrence of this authorization could not be listed: their details\n"
        "  expired before this email was sent.\n"
    ) in body


async def test_a_name_is_shown_as_it_is() -> None:
    subject, body = _text([OCCURRENCE], service_name="second.example.org {x}")
    assert subject == "An app was connected to your second.example.org {x} account"
    assert "your second.example.org {x} account." in body


async def test_only_this_event_has_a_text_of_a_profile() -> None:
    given = {"digest": False, "window_minutes": 10, "profile_page_url": "https://x.example"}
    event = SecurityEvent.API_KEY_CREATED
    assert sns.render_security_notification(
        event, [OCCURRENCE], service_name="Second Notes", **given
    ) == sns.render_security_notification(event, [OCCURRENCE], **given)


# --- the e-mail services ------------------------------------------------------------------------


async def test_every_email_service_takes_the_name() -> None:
    for service in (EmailService, LoggingEmailService, ResendEmailService):
        name = inspect.signature(service.send_security_notification).parameters["service_name"]
        assert name.default is None, service


async def test_the_name_reaches_the_text_and_no_log_line(monkeypatch) -> None:
    given: dict[str, Any] = {
        "to_email": "owner@example.test",
        "event": "oauth_client_authorized",
        "occurrences": [OCCURRENCE],
        "digest": False,
        "window_minutes": 10,
        "profile_page_url": "https://second.example.org",
        "service_name": "Second Notes",
    }
    with capture_logs() as logs:
        assert await LoggingEmailService().send_security_notification(**given)
    assert logs and "Second Notes" not in json.dumps(logs, default=str)

    send = AsyncMock(return_value=True)
    await ResendEmailService.send_security_notification(SimpleNamespace(_send=send), **given)  # type: ignore[arg-type]
    kwargs = send.await_args.kwargs
    assert kwargs["subject"] == "An app was connected to your Second Notes account"
    assert any(
        link == "https://second.example.org"
        for link in re.findall(r"https://[^\s<>\"]+", kwargs["text"])
    )
    assert "Second Notes" not in json.dumps(kwargs["log_context"])
