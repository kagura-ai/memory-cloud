"""The two paths of a host profile start while no profile is listed (#3401).

``UNKNOWN_PATH`` holds what the application answers on them: the answer of an
unknown path. The literals were taken before the routes existed.
"""

from __future__ import annotations

from typing import Any, NamedTuple

import pytest

from api.main import app
from config.settings import get_settings
from tests.api.test_session_mfa_gate import manager, stack  # noqa: F401

PREFIX = "/api/v1/auth/profile-start"
TICKET = "A" * 43


class Case(NamedTuple):
    method: str
    path: str
    send: dict[str, Any]


JSON = {"content-type": "application/json"}
CASES: dict[str, Case] = {
    "preview": Case("POST", f"{PREFIX}/preview", {}),
    "preview, GET": Case("GET", f"{PREFIX}/preview", {}),
    "confirm": Case("POST", f"{PREFIX}/confirm", {"json": {}}),
    "confirm, GET": Case("GET", f"{PREFIX}/confirm", {}),
    "confirm, wrong shape": Case("POST", f"{PREFIX}/confirm", {"json": {"accepted_terms": 5}}),
    "confirm, not JSON": Case(
        "POST", f"{PREFIX}/confirm", {"content": b"{not json", "headers": JSON}
    ),
    "preview, with a ticket cookie": Case(
        "POST", f"{PREFIX}/preview", {"headers": {"cookie": f"kagura_profile_start={TICKET}"}}
    ),
    "confirm, with a ticket cookie": Case(
        "POST",
        f"{PREFIX}/confirm",
        {"json": {}, "headers": {"cookie": f"kagura_profile_start={TICKET}"}},
    ),
}

NOT_FOUND = b'{"error":"HTTP-404","message":"Not Found","details":{}}'

#: ``(status, body, a cookie was set)`` per case.
UNKNOWN_PATH: dict[str, tuple[int, bytes, bool]] = {
    "preview": (404, NOT_FOUND, False),
    "preview, GET": (404, NOT_FOUND, False),
    "confirm": (404, NOT_FOUND, False),
    "confirm, GET": (404, NOT_FOUND, False),
    "confirm, wrong shape": (404, NOT_FOUND, False),
    "confirm, not JSON": (404, NOT_FOUND, False),
    "preview, with a ticket cookie": (404, NOT_FOUND, False),
    "confirm, with a ticket cookie": (404, NOT_FOUND, False),
}


def answered(client: Any, case: Case) -> tuple[int, bytes, bool]:
    response = client.request(case.method, case.path, **case.send)
    return (response.status_code, response.content, "set-cookie" in response.headers)


@pytest.mark.parametrize("name", CASES)
def test_the_start_paths_are_unknown_paths(stack, name) -> None:  # noqa: F811
    client, _ = stack
    assert answered(client, CASES[name]) == UNKNOWN_PATH[name]


def test_the_running_application_has_no_start_route() -> None:
    assert get_settings().host_profile_list == ()
    paths = {getattr(route, "path", "") for route in app.routes}
    assert not [path for path in paths if path.startswith(PREFIX)]
    assert not [path for path in app.openapi()["paths"] if path.startswith(PREFIX)]
