"""Every HTTP entry sets the side of its host for the whole request (#3423). No database."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from fastapi import APIRouter

import api.main as main
import mcp_server.transport as transport
from config.settings import get_settings
from services.workspace_side import _request_side
from tests.auth._host_profiles import LISTED, SECOND, http_scope, recording_store, use_profiles

pytestmark = pytest.mark.asyncio

#: A path every profile serves (#3425); the probe stands before its route.
PROBE = "/health"


@pytest.fixture
def probed(monkeypatch) -> list[str | None]:
    """A route that notes the side it runs under; the route list is restored afterwards."""
    seen: list[str | None] = []
    router = APIRouter()

    @router.get(PROBE)
    async def _probe() -> dict[str, str | None]:
        seen.append(_request_side.get())
        return {}

    monkeypatch.setattr(main.app.router, "routes", [*router.routes, *main.app.router.routes])
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    return seen


@pytest.mark.parametrize("sessions", [True, False])
@pytest.mark.parametrize(
    ("profiles", "host", "side"),
    [
        ((), "app.example.com", "default"),
        ((LISTED,), "app.example.com", "default"),
        ((SECOND,), "app.example.com", "default"),
        ((SECOND,), "second.example.org", "second"),
    ],
)
async def test_a_route_sees_the_side_of_its_host(
    monkeypatch, probed, profiles, host, side, sessions
) -> None:
    use_profiles(monkeypatch, *profiles)
    manager = recording_store(monkeypatch, 3600)[0] if sessions else None
    monkeypatch.setattr(main, "_session_middleware_manager", manager)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app), base_url=f"https://{host}"
    ) as client:
        assert (await client.get(PROBE)).status_code == 200
    assert probed == [side]
    assert _request_side.get() is None


@pytest.mark.parametrize(
    ("host", "side"), [(b"app.example.com", "default"), (b"second.example.org", "second")]
)
@pytest.mark.parametrize("fails", [True, False])
async def test_the_mcp_endpoint_sets_its_own_side(monkeypatch, host, side, fails) -> None:
    """The endpoint called directly, without the middleware in front."""
    use_profiles(monkeypatch, SECOND)
    seen: list[str | None] = []

    async def _origin(*_args: Any, **_kwargs: Any) -> bool:
        seen.append(_request_side.get())
        if fails:
            raise RuntimeError
        return True

    monkeypatch.setattr(transport, "_reject_disallowed_origin", _origin)

    async def _nothing(*_args: Any) -> Any:
        raise AssertionError("nothing is received or sent")

    call = transport.mcp_asgi_app(http_scope(host), _nothing, _nothing)
    if fails:
        with pytest.raises(RuntimeError):
            await call
    else:
        await call
    assert seen == [side]
    assert _request_side.get() is None
    assert transport.mcp_asgi_app.__name__ == "mcp_asgi_app"
