"""The Turnstile verifier (#3243).

A token is accepted only when siteverify answers 2xx with a JSON object whose
``success`` is true, whose ``action`` is the expected one and whose
``hostname`` is listed. Everything else is refused, an unreachable siteverify
included (fail closed). A missing, non-string or over-long token is refused
without a call. With the settings unset nothing is called and everything
passes. Neither the token nor the secret is logged.
"""

from __future__ import annotations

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
