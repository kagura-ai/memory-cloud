"""The Turnstile verifier (#3243).

A token is accepted only when siteverify answers 2xx with a JSON object whose
``success`` is true, whose ``action`` is the expected one and whose
``hostname`` is listed. Everything else is refused, an unreachable siteverify
included (fail closed). A missing, non-string, over-long or unencodable
token is refused without a call. Calls are capped per process and bounded by
one total timeout, and nothing is counted per client address. With the
settings unset nothing is called and everything passes. Neither the token nor the secret is logged.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

import httpx
import pytest

from auth import turnstile
from tests.auth._turnstile import (
    SECRET_KEY,
    SITE_KEY,
    TOKEN,
    Siteverify,
    passing,
    turn_off,
    turn_on,
)
from utils.exceptions import TurnstileVerificationError

IP = "192.0.2.10"


@pytest.fixture
def siteverify(monkeypatch) -> Siteverify:
    turn_on(monkeypatch)
    return Siteverify().install(monkeypatch)


@pytest.fixture
def log(monkeypatch) -> MagicMock:
    logger = MagicMock()
    monkeypatch.setattr(turnstile, "logger", logger)
    return logger


class TestAccepted:
    async def test_a_passing_answer_for_the_action_and_hostname(self, siteverify) -> None:
        siteverify.answers(passing("login"))

        assert await turnstile.verify(TOKEN, "login", IP) is True

        assert siteverify.urls == ["https://challenges.cloudflare.com/turnstile/v0/siteverify"]
        assert siteverify.forms == [{"secret": SECRET_KEY, "response": TOKEN, "remoteip": IP}]
        assert siteverify.timeouts == [10.0]

    async def test_any_listed_hostname_passes_whatever_its_case(
        self, siteverify, monkeypatch
    ) -> None:
        turn_on(monkeypatch, hostnames="app.example.test,other.example.test")
        siteverify.answers(passing("email_signup", hostname="Other.Example.TEST"))

        assert await turnstile.verify(TOKEN, "email_signup", IP) is True

    @pytest.mark.parametrize("client_ip", [None, "", "unknown", "testclient"])
    async def test_remoteip_is_left_out_when_the_address_is_not_one(
        self, siteverify, client_ip
    ) -> None:
        siteverify.answers(passing("login"))

        assert await turnstile.verify(TOKEN, "login", client_ip) is True

        assert siteverify.forms == [{"secret": SECRET_KEY, "response": TOKEN}]

    async def test_a_token_of_the_longest_documented_length_is_sent(self, siteverify) -> None:
        siteverify.answers(passing("login"))
        token = "t" * turnstile.MAX_TOKEN_LENGTH

        assert await turnstile.verify(token, "login", IP) is True
        assert siteverify.forms[0]["response"] == token


class TestRefused:
    async def test_another_action(self, siteverify) -> None:
        siteverify.answers(passing("password_reset"))
        assert await turnstile.verify(TOKEN, "login", IP) is False

    async def test_no_action_in_the_answer(self, siteverify) -> None:
        body = passing("login")
        del body["action"]
        siteverify.answers(body)
        assert await turnstile.verify(TOKEN, "login", IP) is False

    @pytest.mark.parametrize("hostname", ["evil.example.test", "example.test", "", None, 7])
    async def test_a_hostname_that_is_not_listed(self, siteverify, hostname) -> None:
        siteverify.answers(passing("login", hostname=hostname))
        assert await turnstile.verify(TOKEN, "login", IP) is False

    @pytest.mark.parametrize("success", [False, None, "true", 1])
    async def test_success_that_is_not_true(self, siteverify, success) -> None:
        siteverify.answers({**passing("login"), "success": success})
        assert await turnstile.verify(TOKEN, "login", IP) is False

    async def test_a_used_or_expired_token(self, siteverify, log) -> None:
        siteverify.answers({"success": False, "error-codes": ["timeout-or-duplicate"]})

        assert await turnstile.verify(TOKEN, "login", IP) is False

        log.info.assert_called_once_with(
            "turnstile_refused",
            reason="not_successful",
            action="login",
            error_codes=["timeout-or-duplicate"],
        )
        log.error.assert_not_called()

    async def test_a_rejected_secret_is_logged_as_an_error(self, siteverify, log) -> None:
        siteverify.answers({"success": False, "error-codes": ["invalid-input-secret"]})

        assert await turnstile.verify(TOKEN, "login", IP) is False

        log.error.assert_called_once_with(
            "turnstile_secret_rejected", action="login", error_codes=["invalid-input-secret"]
        )

    @pytest.mark.parametrize(
        "error",
        [
            lambda request: httpx.ReadTimeout("timed out", request=request),
            lambda request: httpx.ConnectTimeout("timed out", request=request),
            lambda request: httpx.ConnectError("refused", request=request),
        ],
    )
    async def test_a_timeout_or_network_error_fails_closed(self, siteverify, log, error) -> None:
        siteverify.raises(error)

        assert await turnstile.verify(TOKEN, "login", IP) is False

        assert log.warning.call_args.args == ("turnstile_siteverify_unreachable",)

    @pytest.mark.parametrize("status_code", [301, 400, 403, 429, 500, 503])
    async def test_a_non_2xx_answer_fails_closed_whatever_its_body(
        self, siteverify, status_code
    ) -> None:
        siteverify.answers(passing("login"), status_code=status_code)
        assert await turnstile.verify(TOKEN, "login", IP) is False

    async def test_a_body_that_is_not_json_fails_closed(self, siteverify) -> None:
        siteverify.answer = lambda _r: httpx.Response(200, text="<html>ok</html>")
        assert await turnstile.verify(TOKEN, "login", IP) is False

    @pytest.mark.parametrize("body", [[passing("login")], "ok", None, True])
    async def test_json_that_is_not_an_object_fails_closed(self, siteverify, body) -> None:
        siteverify.answers(body)
        assert await turnstile.verify(TOKEN, "login", IP) is False

    @pytest.mark.parametrize("token", [None, "", 7, ["t"], {"t": 1}, b"token"])
    async def test_a_missing_or_non_string_token_makes_no_call(self, siteverify, token) -> None:
        siteverify.answers(passing("login"))

        assert await turnstile.verify(token, "login", IP) is False

        assert siteverify.forms == []

    async def test_an_over_long_token_makes_no_call(self, siteverify) -> None:
        siteverify.answers(passing("login"))

        assert await turnstile.verify("t" * (turnstile.MAX_TOKEN_LENGTH + 1), "login", IP) is False

        assert siteverify.forms == []

    @pytest.mark.parametrize("token", ["\ud800", "ok\udfffok", "\ud83d\ude00"])
    async def test_a_token_with_a_surrogate_makes_no_call(self, siteverify, log, token) -> None:
        # "\ud800" is a legal JSON escape; form-encoding it would raise.
        siteverify.answers(passing("login"))

        assert await turnstile.verify(token, "login", IP) is False

        assert siteverify.forms == []
        log.info.assert_called_once_with(
            "turnstile_refused", reason="malformed_token", action="login"
        )


def _slow_siteverify(monkeypatch, seconds: float) -> list[int]:
    """A siteverify that answers a pass after ``seconds``; counts its calls."""
    calls: list[int] = []

    async def _handle(_request: httpx.Request) -> httpx.Response:
        calls.append(1)
        await asyncio.sleep(seconds)
        return httpx.Response(200, json=passing("login"))

    real = httpx.AsyncClient
    monkeypatch.setattr(
        turnstile.httpx,
        "AsyncClient",
        lambda **kwargs: real(transport=httpx.MockTransport(_handle), **kwargs),
    )
    return calls


class TestBounded:
    async def test_the_timeout_bounds_the_whole_call(self, monkeypatch, log) -> None:
        turn_on(monkeypatch)
        monkeypatch.setattr(turnstile, "_TIMEOUT_SECONDS", 0.05)
        _slow_siteverify(monkeypatch, 5)

        assert await asyncio.wait_for(turnstile.verify(TOKEN, "login", IP), 2) is False

        log.warning.assert_called_once_with(
            "turnstile_siteverify_unreachable", action="login", error_type="TimeoutError"
        )

    async def test_calls_over_the_cap_wait_and_fail_closed(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        monkeypatch.setattr(turnstile, "_TIMEOUT_SECONDS", 0.2)
        places = asyncio.Semaphore(2)
        monkeypatch.setitem(turnstile._call_slots, "login", places)
        calls = _slow_siteverify(monkeypatch, 0)
        # Both places are held for the whole test, so the outcome does not
        # depend on which waiter's timeout fires first.
        await places.acquire()
        await places.acquire()

        results = await asyncio.gather(*(turnstile.verify(TOKEN, "login", IP) for _ in range(5)))

        # No place freed up: every call was refused and none left the process.
        assert results == [False] * 5
        assert calls == []

        places.release()
        assert await turnstile.verify(TOKEN, "login", IP) is True
        assert len(calls) == 1

    async def test_a_freed_place_is_used_by_the_next_call(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        monkeypatch.setitem(turnstile._call_slots, "login", asyncio.Semaphore(1))
        calls = _slow_siteverify(monkeypatch, 0.01)

        results = await asyncio.gather(*(turnstile.verify(TOKEN, "login", IP) for _ in range(4)))

        assert results == [True] * 4
        assert len(calls) == 4

    def test_the_cap_is_the_documented_one(self) -> None:
        assert turnstile.MAX_CONCURRENT_CALLS == 16
        assert set(turnstile._call_slots) == {"login", "password_reset", "email_signup"}
        assert all(slots._value == 16 for slots in turnstile._call_slots.values())

    async def test_a_flood_of_one_action_leaves_the_others_their_places(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        monkeypatch.setattr(turnstile, "_TIMEOUT_SECONDS", 0.3)
        login_places = asyncio.Semaphore(1)
        monkeypatch.setitem(turnstile._call_slots, "login", login_places)
        # The one sign-in place is held for the whole test (as by a call in
        # flight), so no waiter can take it when another one times out.
        await login_places.acquire()
        seen: list[str] = []

        class _Client:
            def __init__(self, **_: object) -> None:
                pass

            async def __aenter__(self) -> _Client:
                return self

            async def __aexit__(self, *_: object) -> None:
                return None

            async def post(self, url: str, data: dict[str, str]) -> httpx.Response:
                seen.append(data["response"])
                return httpx.Response(200, json=passing("password_reset"))

        monkeypatch.setattr(turnstile.httpx, "AsyncClient", _Client)

        flood = [
            asyncio.create_task(turnstile.verify("login-token", "login", IP)) for _ in range(5)
        ]
        await asyncio.sleep(0.01)
        # Five sign-ins wait for the held place; the reset form has its own.
        assert await turnstile.verify("reset-token", "password_reset", IP) is True
        assert await asyncio.gather(*flood) == [False] * 5
        assert seen == ["reset-token"]


class TestNoClientAddressCounter:
    """Refusals are not counted: ``require_turnstile`` never answers 429."""

    async def test_a_flood_of_refusals_stays_403(self, siteverify) -> None:
        for _ in range(200):
            with pytest.raises(TurnstileVerificationError) as raised:
                await turnstile.require_turnstile(TOKEN, "login", IP)
            assert raised.value.status_code == 403

        assert len(siteverify.forms) == 200

    async def test_a_valid_token_passes_after_a_flood_of_refusals(self, siteverify) -> None:
        for token in [TOKEN, None, "t" * 5000] * 50:
            with pytest.raises(TurnstileVerificationError):
                await turnstile.require_turnstile(token, "login", IP)

        siteverify.answers(passing("login"))
        await turnstile.require_turnstile(TOKEN, "login", IP)

    async def test_a_concurrent_flood_is_bounded_by_the_places_alone(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        monkeypatch.setitem(turnstile._call_slots, "login", asyncio.Semaphore(2))
        calls = _slow_siteverify(monkeypatch, 0.005)

        results = await asyncio.gather(
            *(turnstile.require_turnstile(TOKEN, "login", IP) for _ in range(40))
        )

        # Every one was checked and accepted; none was turned away uncounted.
        assert results == [None] * 40
        assert len(calls) == 40

    def test_the_module_reads_no_counter(self) -> None:
        for name in ("take_window_slot", "return_window_slot", "require_login_turnstile"):
            assert not hasattr(turnstile, name)


class TestOff:
    @pytest.mark.parametrize("token", [None, "", TOKEN, "t" * 5000])
    async def test_everything_passes_and_nothing_is_called(self, monkeypatch, token) -> None:
        turn_off(monkeypatch)
        siteverify = Siteverify().install(monkeypatch)

        assert await turnstile.verify(token, "login", IP) is True
        await turnstile.require_turnstile(token, "login", IP)

        assert siteverify.forms == []
        assert turnstile.turnstile_enabled() is False
        assert turnstile.turnstile_site_key() is None

    async def test_the_switch_turns_it_off_with_the_keys_set(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        monkeypatch.setattr(turnstile._settings(), "turnstile_enabled", False)
        siteverify = Siteverify().install(monkeypatch)

        assert await turnstile.verify(None, "login", IP) is True
        await turnstile.require_turnstile(None, "login", IP)

        assert siteverify.forms == []
        assert turnstile.turnstile_enabled() is False
        assert turnstile.turnstile_site_key() is None

    def test_the_site_key_is_published_only_while_on(self, monkeypatch) -> None:
        turn_on(monkeypatch)
        assert turnstile.turnstile_enabled() is True
        assert turnstile.turnstile_site_key() == SITE_KEY


class TestRequire:
    async def test_passes_an_accepted_token(self, siteverify) -> None:
        siteverify.answers(passing("password_reset"))
        await turnstile.require_turnstile(TOKEN, "password_reset", IP)

    async def test_refuses_with_403_auth_314(self, siteverify) -> None:
        with pytest.raises(TurnstileVerificationError) as raised:
            await turnstile.require_turnstile(TOKEN, "password_reset", IP)

        assert raised.value.status_code == 403
        assert raised.value.error_code == "AUTH-314"
        # ``verify`` wrote the request's line; the handler adds none.
        assert raised.value.logged is True
        assert TOKEN not in raised.value.message


class TestNothingSecretIsLogged:
    @pytest.mark.parametrize(
        "script",
        [
            lambda s: s.answers(passing("login")),
            lambda s: s.answers(passing("password_reset")),
            lambda s: s.answers(passing("login", hostname="evil.example.test")),
            lambda s: s.answers({"success": False, "error-codes": ["invalid-input-secret"]}),
            lambda s: s.answers(passing("login"), status_code=500),
            lambda s: s.answers("not an object"),
            lambda s: s.raises(lambda r: httpx.ConnectError(f"{SECRET_KEY} sent", request=r)),
        ],
    )
    async def test_no_log_line_carries_the_token_or_the_secret(
        self, siteverify, log, script
    ) -> None:
        secret_token = "secret-token-value.abcdefghijklmnopqrstuvwxyz"
        script(siteverify)

        await turnstile.verify(secret_token, "login", IP)

        logged = repr(log.mock_calls)
        assert secret_token not in logged
        assert SECRET_KEY not in logged
