"""An authorize request never reaches a log line by its address.

``GET /api/v1/oauth/authorize?...`` carries the client's ``state`` and PKCE challenge,
and ``return_to=...`` repeats the whole address at the sign-in routes. uvicorn's access
line prints a path with its query. The shared scrubber ``_scrub_text`` replaces both.
"""

from __future__ import annotations

import logging

import pytest

from utils.logger import _RedactingStdlibFormatter, _scrub_text, redact_pg_detail

STATE = "state-of-the-client"
AUTHORIZE = "/api/v1/oauth/authorize"
ASKED = f"{AUTHORIZE}?client_id=app-1&state={STATE}&code_challenge=abc"
ENCODED = f"https%3A%2F%2Fsecond.example.org%2Fapi%2Fv1%2Foauth%2Fauthorize%3Fstate%3D{STATE}"


@pytest.mark.parametrize(
    ("target", "written"),
    [
        (ASKED, f"{AUTHORIZE}?[REDACTED]"),
        (f"{AUTHORIZE}/?state={STATE}", f"{AUTHORIZE}/?[REDACTED]"),
        (f"{AUTHORIZE}?state=it's\"{STATE}", f"{AUTHORIZE}?[REDACTED]"),
        (
            f"/api/v1/auth/login?return_to={ENCODED}",
            "/api/v1/auth/login?return_to=[REDACTED]",
        ),
        (
            f"/api/v1/auth/mfa/verify?a=1&return_to={ENCODED}&b=2",
            "/api/v1/auth/mfa/verify?a=1&return_to=[REDACTED]&b=2",
        ),
        (
            f"/login?return_to=https://second.example.org{ASKED}",
            "/login?return_to=[REDACTED]",
        ),
    ],
)
def test_the_access_line(target: str, written: str) -> None:
    record = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("198.51.100.7:40312", "GET", target, "1.1", 307),
        None,
    )
    line = _RedactingStdlibFormatter(logging.Formatter("%(message)s")).format(record)
    assert line == f'198.51.100.7:40312 - "GET {written} HTTP/1.1" 307'


def test_a_structured_field() -> None:
    event = redact_pg_detail(None, "info", {"event": "seen", "request": {"url": ASKED, "n": 1}})
    assert event == {"event": "seen", "request": {"url": f"{AUTHORIZE}?[REDACTED]", "n": 1}}


@pytest.mark.parametrize(
    ("text", "written"),
    [
        (
            f'{{"path": "{ASKED}", "status": 500}}',
            f'{{"path": "{AUTHORIZE}?[REDACTED]", "status": 500}}',
        ),
        (f"x (url={ASKED}): boom", f"x (url={AUTHORIZE}?[REDACTED]): boom"),
        ("    keep(return_to=return_to, n=1)", "    keep(return_to=[REDACTED], n=1)"),
        (f"'/login?return_to={ENCODED}'", "'/login?return_to=[REDACTED]'"),
        # A delimiter inside the value ends nothing.
        (f'{AUTHORIZE}?a=1),"{STATE}", b', f'{AUTHORIZE}?[REDACTED]", b'),
    ],
)
def test_the_text_around_an_address_stays(text: str, written: str) -> None:
    assert _scrub_text(text) == written
    assert _scrub_text(written) == written


def test_a_long_run_of_delimiters() -> None:
    assert _scrub_text(f"{AUTHORIZE}?{')' * 200_000}x y") == f"{AUTHORIZE}?[REDACTED] y"


@pytest.mark.parametrize(
    "text",
    [
        AUTHORIZE,
        f"GET {AUTHORIZE} HTTP/1.1",
        "/api/v1/oauth/device/authorize?x=1",
        "/api/v1/contexts?limit=5",
        "the return_to was not kept",
        "/api/v1/auth/login?return_to=",
    ],
)
def test_everything_else_is_untouched(text: str) -> None:
    assert _scrub_text(text) == text
