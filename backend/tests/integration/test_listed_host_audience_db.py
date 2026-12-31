"""An audience that names a host of a listed entry, on the REST API (#3408).

The harness is the one of ``tests/integration/test_oauth_bearer_audience_pins_db.py``.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

from typing import Any

import pytest

from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration.test_oauth_bearer_audience_pins_db import (  # noqa: F401
    ON_LISTED_HOST,
    UNKNOWN,
    Bearers,
    bearers,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

LISTED_HOST_AUDIENCE: dict[str, Any] = {
    "status": 200,
    "body": b'{"user_id":"<account>","scope":"memory:read memory:write"}',
    "statements": ["SELECT oauth_tokens", "SELECT users"],
    "redis": ([], []),
    "events": [],
    "counted": {("rest", "<client>", "other", "memory"): 1},
    "refused": {},
}


@pytest.mark.parametrize("resource", [ON_LISTED_HOST, "https://LISTED.example.org.:8443/x"])
async def test_the_rest_api_with_an_audience_on_the_listed_host(
    bearers: Bearers, monkeypatch, resource: str
) -> None:
    """What the REST API answers, with an entry listed, to a token whose audience
    names a host of that entry."""
    use_profiles(monkeypatch, LISTED)
    seen = await bearers.rest(await bearers.seed(resource))
    assert {name: getattr(seen, name) for name in LISTED_HOST_AUDIENCE} == LISTED_HOST_AUDIENCE

    # A refused token is answered byte for byte as an unknown one.
    unknown = await bearers.rest(UNKNOWN)
    assert unknown.status == 401
    same = (seen.answer, seen.headers) == (unknown.answer, unknown.headers)
    assert same is (LISTED_HOST_AUDIENCE["status"] == 401)
