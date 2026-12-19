"""Test doubles for Turnstile (#3243): the settings and a scripted siteverify.

The keys are Cloudflare's documented dummy test keys; no call leaves the
process (``httpx.MockTransport``).
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any
from urllib.parse import parse_qs

import httpx

from auth import turnstile
from config.settings import get_settings

SITE_KEY = "1x00000000000000000000AA"
SECRET_KEY = "1x0000000000000000000000000000000AA"
HOSTNAME = "app.example.test"
TOKEN = "XXXX.DUMMY.TOKEN.XXXX"


def turn_on(monkeypatch, *, hostnames: str = HOSTNAME) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_site_key", SITE_KEY)
    monkeypatch.setattr(settings, "turnstile_secret_key", SECRET_KEY)
    monkeypatch.setattr(settings, "turnstile_hostnames", hostnames)


def turn_off(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "turnstile_site_key", "")
    monkeypatch.setattr(settings, "turnstile_secret_key", "")
    monkeypatch.setattr(settings, "turnstile_hostnames", "")


def passing(action: str, *, hostname: str = HOSTNAME, **extra: Any) -> dict[str, Any]:
    """A siteverify answer that accepts a token solved for ``action``."""
    return {
        "success": True,
        "challenge_ts": "2026-01-01T00:00:00.000Z",
        "hostname": hostname,
        "error-codes": [],
        "action": action,
        "cdata": "",
        **extra,
    }


class Siteverify:
    """Stands in for siteverify: records each form, answers as scripted."""

    def __init__(self) -> None:
        self.forms: list[dict[str, str]] = []
        self.urls: list[str] = []
        self.timeouts: list[Any] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = lambda _r: httpx.Response(
            200, json={"success": False, "error-codes": ["invalid-input-response"]}
        )

    def answers(self, body: Any, status_code: int = 200) -> None:
        self.answer = lambda _r: httpx.Response(status_code, json=body)

    def raises(self, error: Callable[[httpx.Request], Exception]) -> None:
        def _raise(request: httpx.Request) -> httpx.Response:
            raise error(request)

        self.answer = _raise

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.urls.append(str(request.url))
        assert request.method == "POST"
        assert request.headers["content-type"] == "application/x-www-form-urlencoded"
        form = parse_qs(request.content.decode(), keep_blank_values=True)
        self.forms.append({key: values[0] for key, values in form.items()})
        return self.answer(request)

    def install(self, monkeypatch) -> Siteverify:
        real = httpx.AsyncClient

        def _client(**kwargs: Any) -> httpx.AsyncClient:
            self.timeouts.append(kwargs.get("timeout"))
            return real(transport=httpx.MockTransport(self._handle), **kwargs)

        monkeypatch.setattr(turnstile.httpx, "AsyncClient", _client)
        return self
