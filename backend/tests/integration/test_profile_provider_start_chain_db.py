"""One way through an additional host profile, from an app's request to one's own data.

A browser without a session opens the authorize address of an OAuth client, signs in with
Google for the first time there, confirms that the account starts using the profile, is back
at the same authorize request, and then reads the data of its workspace there.

The harness is the one of ``test_profile_front_contract_db.py``: the application with its
middleware, a browser with a cookie jar, and only routes the profile lists. Google is a
stand-in whose answers are made up. Nothing leaves the process.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from api.routes import auth as auth_routes
from models.auth import OAuth2AuthorizationCode, UserOAuthProvider
from tests.auth._host_profiles import SECOND_GOOGLE, use_google_clients
from tests.integration.test_mcp_profile_endpoint_db import BROWSER
from tests.integration.test_profile_front_contract_db import AUTH, served  # noqa: F401
from tests.integration.test_profile_google_sign_in_db import Google
from tests.integration.test_profile_start_return_db import Starting, starting  # noqa: F401

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

READS = ("contexts", "memory/list", "workspace/usage/current")


async def test_from_the_authorize_request_over_a_first_google_sign_in_to_the_reads(
    starting: Starting, monkeypatch
) -> None:
    use_google_clients(monkeypatch, SECOND_GOOGLE)
    google = Google()
    monkeypatch.setattr(auth_routes, "_oauth2_manager", google)
    monkeypatch.setattr(auth_routes, "spawn_link_offer", MagicMock())
    sub = f"g-{uuid4().hex}"
    async with starting.served.second.world.maker() as db:
        db.add(UserOAuthProvider(user_id=starting.user_id, provider="google", oauth_sub=sub))
        await db.commit()
    browser = starting.front.browser

    # The app's request leads to the sign-in page, which starts the Google sign-in.
    asked = starting.asked(state="s+1/2== 100%25")
    return_to = await starting.sent_to_sign_in(asked)
    begun = await browser.get(f"{AUTH}/google/login", params={"return_to": return_to})
    assert begun.status_code == 303, begun.text
    (state,) = parse_qs(urlsplit(begun.headers["location"]).query)["state"]
    step = await browser.get(
        f"{AUTH}/google/callback",
        params={"state": state, "code": google.code(sub, starting.login_id)},
    )

    # Back on the sign-in page with a start to confirm. Nothing is open yet.
    page = urlsplit(step.headers["location"])
    assert (step.status_code, f"{page.scheme}://{page.netloc}{page.path}") == (
        303,
        f"{BROWSER}/login",
    )
    assert parse_qs(page.query) == {
        "profile_start_required": ["1"],
        "provider": ["google"],
        "return_to": [asked],
    }
    assert not starting.front.signed_in()
    assert await starting.started() == 0
    for path in READS:
        assert (await browser.get(f"/api/v1/{path}")).status_code == 401, path

    # The confirmation opens the session and names the request of the app, unchanged.
    target = await starting.confirmed()
    assert target == asked
    assert await starting.started() == 1

    # The browser reads the workspace of the account there, and only that one.
    own = (await starting.front.user())["current_workspace_id"]
    assert own
    answers = {}
    for path in READS:
        answer = await browser.get(f"/api/v1/{path}")
        assert answer.status_code == 200, (path, answer.text)
        assert answer.headers["cache-control"] == "no-store"
        answers[path] = answer.json()
    assert answers["workspace/usage/current"]["workspace_id"] == own
    assert answers["memory/list"] == {"memories": [], "total": 0, "has_more": False}
    (context,) = answers["contexts"]["contexts"]
    metrics = await browser.get(f"/api/v1/contexts/{context['id']}/measurements/metrics")
    assert metrics.status_code == 200, metrics.text

    # None of this answered the app: the person decides on the consent page.
    assert await starting.count(OAuth2AuthorizationCode) == 0
    back = await starting.answer_consent(target)
    assert sorted(back) == ["code", "state"]
    assert back["state"] == "s+1/2== 100%25"
