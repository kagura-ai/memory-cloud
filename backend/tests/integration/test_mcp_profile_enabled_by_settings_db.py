"""A host profile that the settings enable, on PostgreSQL and Redis (#3421).

The walk of ``test_mcp_profile_endpoint_db.py`` with the resolver as it is: the
profile comes from ``HOST_PROFILES``, read by ``Settings`` with its validators.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from api.main import app
from api.middleware.host_profile_gate import register_host_profile_gate
from auth.host_profile import configured_profiles
from config.settings import get_settings
from mcp_server.public.transport import NOT_PUBLISHED_BODY
from tests.auth._host_profiles import LISTED
from tests.auth.test_oauth_surface_table import SPLIT
from tests.config._host_profile_switch import serve_profiles
from tests.integration._oauth_profile_pins import World
from tests.integration.test_mcp_profile_endpoint_db import ERAS, Client, Served, serve, walk
from tests.integration.test_oauth_host_profile_walk_db import world
from tests.integration.test_oauth_profile_authorize_db import account_of_second

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixture.
__all__ = ["world"]

ENTRIES = [
    {
        "id": profile.id,
        "hosts": list(profile.hosts),
        "base_url": profile.base_url,
        "oauth_issuer": profile.oauth_issuer,
        "enabled": profile.enabled,
    }
    for profile in (SPLIT, LISTED)
]


@pytest_asyncio.fixture(loop_scope="session")
async def enabled(world: World, monkeypatch) -> AsyncIterator[Served]:  # noqa: F811
    """``second`` enabled and another entry listed, behind the gate and the guard."""
    # Before any session, token or hash of the walk: the key changes here.
    settings = serve_profiles(monkeypatch, *ENTRIES)
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", True)
    monkeypatch.setattr(app, "user_middleware", list(app.user_middleware))
    monkeypatch.setattr(app, "middleware_stack", None)
    assert register_host_profile_gate(app, settings) is True
    async with account_of_second(world) as second, serve(second, monkeypatch) as built:
        yield built


async def test_the_profiles_are_those_of_the_settings(enabled: Served) -> None:
    assert configured_profiles() == get_settings().host_profile_list == (SPLIT, LISTED)


@ERAS
async def test_the_walk_on_an_enabled_profile(enabled: Served, era: str) -> None:
    await walk(enabled, era)


@ERAS
async def test_a_listed_host_is_answered_by_the_gate(enabled: Served, era: str) -> None:
    client = Client(enabled, era, url=f"{LISTED.base_url}/mcp")
    refused = await client.record("ping")
    assert (refused.status, refused.body) == (404, NOT_PUBLISHED_BODY)
    assert (refused.statements, refused.store, refused.redis) == ([], [], [])
    # The enabled one is not held.
    client.url = f"{SPLIT.oauth_issuer}/mcp"
    assert (await client.ask("ping")).status_code == 401
