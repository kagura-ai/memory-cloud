"""A real MCP client against the public endpoint, in process (#2675).

The SDK's ``ClientSession`` over its Streamable HTTP client transport, with an
``httpx2.AsyncClient`` whose transport is the FastAPI app itself: the same
bytes a remote connector would send, without a network. Real rows on the
test database; the search service is patched to return every id.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.workspace_roles import WorkspaceRole
from config.settings import get_settings
from models.auth import Context, User, Workspace, WorkspaceMember
from models.memory import Memory
from models.public_mcp import PublicMcpEndpoint
from models.resource import Resource
from services.resource_indexer import resource_point_id

pytestmark = pytest.mark.asyncio(loop_scope="session")

httpx2 = pytest.importorskip("httpx2")
if not hasattr(httpx2, "ASGITransport"):  # pragma: no cover - depends on the installed SDK
    pytest.skip("httpx2 has no ASGITransport", allow_module_level=True)


@pytest_asyncio.fixture(loop_scope="session")
async def published(async_engine) -> AsyncIterator[dict[str, Any]]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    owner, slug = f"pc-owner-{tag}", f"faq-{tag}"
    async with factory() as s:
        s.add(User(email=f"{owner}@example.test", user_id=owner, name=owner, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"pc-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add(ws)
        await s.flush()
        resource = Resource(workspace_id=ws.id, resource_id=slug, created_by=owner)
        ctx = Context(
            id=uuid4(),
            workspace_id=ws.id,
            name=slug,
            created_by=owner,
            is_private=False,
            is_public=True,
            resource_id=slug,
        )
        s.add_all(
            [
                WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER),
                resource,
                ctx,
            ]
        )
        await s.flush()
        faq = Memory(
            id=uuid4(),
            workspace_id=ws.id,
            context_id=ctx.id,
            user_id=owner,
            summary="How do I return an item?",
            content="Returns are accepted within 30 days.",
            type="fact",
            scope="persistent",
            client="test",
            importance=0.5,
            embedding_status="success",
            tags=["returns"],
            details={"resource_id": slug, "doc_id": "faq-1", "version": 1},
            # As the resource indexer writes it: the row names the document's point.
            summary_embedding_id=resource_point_id(slug, "faq-1", 1),
            source_uri="https://help.example.test/returns",
        )
        endpoint = PublicMcpEndpoint(
            workspace_id=ws.id,
            context_id=ctx.id,
            resource_pk=resource.id,
            resource_id=slug,
            public_name="Help center FAQ",
            public_description="Answers to common questions.",
            created_by=owner,
        )
        s.add_all([faq, endpoint])
        await s.commit()
        data = {"factory": factory, "public_id": endpoint.public_id, "faq": faq.id, "slug": slug}
    try:
        yield data
    finally:
        async with factory() as s:
            await s.execute(delete(Workspace).where(Workspace.id == ws.id))
            await s.execute(delete(User).where(User.user_id == owner))
            await s.commit()


async def test_sdk_client_initializes_lists_and_calls(published, monkeypatch) -> None:
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client

    from api.main import app

    monkeypatch.setattr(get_settings(), "mcp_public_endpoints_enabled", True)
    factory = published["factory"]

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            yield s

    counts: dict[str, int] = {}

    async def incr(key: str, amount: int, ttl: int | None = None) -> int:
        counts[key] = counts.get(key, 0) + amount
        return counts[key]

    search = AsyncMock(return_value=[{"id": str(published["faq"]), "score": 0.77}])
    url = f"http://testserver/mcp/public/{published['public_id']}"
    with (
        patch("db.base.get_db", new=_db),
        patch("mcp_server.public.limits.incrby_counter", new=incr),
        patch("services.search_service.SearchService.hybrid_search", new=search),
    ):
        async with (
            httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
            ) as http_client,
            streamable_http_client(url, http_client=http_client) as streams,
            ClientSession(streams[0], streams[1]) as session,
        ):
            init = await session.initialize()
            assert init.server_info.name == "kagura-memory-cloud-public"
            assert "Help center FAQ" in (init.instructions or "")

            listed = await session.list_tools()
            names = [tool.name for tool in listed.tools]
            assert names == ["recall", "reference", "explore", "list_tags", "get_context_info"]
            assert all(
                tool.annotations and tool.annotations.read_only_hint for tool in listed.tools
            )

            info = await session.call_tool("get_context_info", {})
            assert not info.is_error
            payload = json.loads(info.content[0].text)
            assert payload["endpoint"]["name"] == "Help center FAQ"
            assert payload["resource"] == {"resource_id": published["slug"]}

            found = await session.call_tool("recall", {"query": "return policy"})
            assert not found.is_error
            payload = json.loads(found.content[0].text)
            assert [r["doc_id"] for r in payload["results"]] == ["faq-1"]
            assert payload["results"][0]["source_url"] == "https://help.example.test/returns"

            denied = await session.call_tool("remember", {"summary": "x"})
            assert denied.is_error
            assert json.loads(denied.content[0].text)["error"] == "unknown_tool"


MODERN = "2026-07-28"


def _modern_call(name: str, request_id: int) -> tuple[dict, dict[str, str]]:
    body = {
        "jsonrpc": "2.0",
        "id": request_id,
        "method": "tools/call",
        "params": {
            "name": name,
            "arguments": {},
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientCapabilities": {},
            },
        },
    }
    headers = {
        "content-type": "application/json",
        "accept": "application/json, text/event-stream",
        "mcp-protocol-version": MODERN,
        "mcp-method": "tools/call",
        "mcp-name": name,
    }
    return body, headers


async def test_usage_budget_is_shared_by_both_eras_and_every_endpoint(
    published, monkeypatch
) -> None:
    """#2805: limit 3 — the SDK (session era), a stateless retry with the same
    JSON-RPC id (counted twice), then every endpoint of the workspace refuses,
    while listing keeps answering."""
    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sqlalchemy import select, text

    import db.base as db_base
    from api.main import app

    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_public_endpoints_enabled", True)
    monkeypatch.setattr(settings, "mcp_public_usage_budget_enabled", True)
    monkeypatch.setattr(settings, "mcp_public_usage_budget_calls", 3)
    factory = published["factory"]
    monkeypatch.setattr(db_base, "async_session_factory", factory)

    async with factory() as s:
        endpoint = await s.scalar(
            select(PublicMcpEndpoint).where(PublicMcpEndpoint.public_id == published["public_id"])
        )
        ws_id = endpoint.workspace_id
        slug = f"second-{uuid4().hex[:6]}"
        resource = Resource(workspace_id=ws_id, resource_id=slug, created_by=endpoint.created_by)
        ctx = Context(
            id=uuid4(),
            workspace_id=ws_id,
            name=slug,
            created_by=endpoint.created_by,
            is_private=False,
            is_public=True,
            resource_id=slug,
        )
        s.add_all([resource, ctx])
        await s.flush()
        second = PublicMcpEndpoint(
            workspace_id=ws_id,
            context_id=ctx.id,
            resource_pk=resource.id,
            resource_id=slug,
            public_name="Second dataset",
            created_by=endpoint.created_by,
        )
        s.add(second)
        await s.commit()
        second_id = second.public_id

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            yield s

    counts: dict[str, int] = {}

    async def incr(key: str, amount: int, ttl: int | None = None) -> int:
        counts[key] = counts.get(key, 0) + amount
        return counts[key]

    async def used() -> int:
        async with factory() as s:
            return (
                await s.execute(
                    text("SELECT calls_used FROM public_usage_budgets WHERE workspace_id = :ws"),
                    {"ws": ws_id},
                )
            ).scalar_one()

    url = f"http://testserver/mcp/public/{published['public_id']}"
    with (
        patch("db.base.get_db", new=_db),
        patch("mcp_server.public.limits.incrby_counter", new=incr),
    ):
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="http://testserver"
        ) as http_client:
            async with (
                streamable_http_client(url, http_client=http_client) as streams,
                ClientSession(streams[0], streams[1]) as session,
            ):
                await session.initialize()
                info = await session.call_tool("get_context_info", {})
                assert not info.is_error
                assert await used() == 1

                body, headers = _modern_call("get_context_info", 42)
                for expected in (2, 3):
                    response = await http_client.post(url, json=body, headers=headers)
                    assert response.status_code == 200
                    assert "isError" not in response.json()["result"]
                    assert await used() == expected

                refused = await session.call_tool("get_context_info", {})
                assert refused.is_error
                payload = json.loads(refused.content[0].text)
                assert payload["error"] == "usage_budget_exhausted"
                assert 60 <= payload["retry_after_seconds"] <= 3600
                assert set(payload) == {"status", "error", "message", "retry_after_seconds"}
                listed = await session.list_tools()
                assert len(listed.tools) == 5

            response = await http_client.post(url, json=body, headers=headers)
            text_body = response.json()["result"]["content"][0]["text"]
            assert json.loads(text_body)["error"] == "usage_budget_exhausted"

            second_url = f"http://testserver/mcp/public/{second_id}"
            response = await http_client.post(second_url, json=body, headers=headers)
            assert response.status_code == 200
            text_body = response.json()["result"]["content"][0]["text"]
            assert json.loads(text_body)["error"] == "usage_budget_exhausted"

    assert await used() == 3


async def test_sdk_client_on_a_verified_custom_domain_both_eras(published, monkeypatch) -> None:
    """#2809: the SDK client against ``http://<alias>/mcp`` gets the same endpoint
    as on its fixed address, in the session era and in the stateless era."""
    from datetime import timedelta

    from mcp.client.session import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    from sqlalchemy import select

    from api.main import app
    from models.public_mcp_domain import PublicMcpDomain
    from utils.datetime import utcnow

    settings = get_settings()
    for name, value in {
        "mcp_public_endpoints_enabled": True,
        "mcp_public_domains_enabled": True,
        "mcp_public_domains_routing_target": "edge.example.net",
        "frontend_url": "https://app.example.com",
    }.items():
        monkeypatch.setattr(settings, name, value)
    factory = published["factory"]
    alias = f"sdk-{uuid4().hex[:10]}.example.org"
    async with factory() as s:
        endpoint = await s.scalar(
            select(PublicMcpEndpoint).where(PublicMcpEndpoint.public_id == published["public_id"])
        )
        now = utcnow()
        s.add(
            PublicMcpDomain(
                hostname=alias,
                workspace_id=endpoint.workspace_id,
                endpoint_id=endpoint.id,
                state="active",
                verification_token="a" * 64,
                serve_until=now + timedelta(hours=72),
                verified_at=now,
                proof_ok_at=now,
            )
        )
        await s.commit()

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            yield s

    counts: dict[str, int] = {}

    async def incr(key: str, amount: int, ttl: int | None = None) -> int:
        counts[key] = counts.get(key, 0) + amount
        return counts[key]

    search = AsyncMock(return_value=[{"id": str(published["faq"]), "score": 0.77}])
    try:
        with (
            patch("db.base.get_db", new=_db),
            patch("mcp_server.public.limits.incrby_counter", new=incr),
            patch("services.search_service.SearchService.hybrid_search", new=search),
        ):
            async with httpx2.AsyncClient(
                transport=httpx2.ASGITransport(app=app), base_url=f"http://{alias}"
            ) as http_client:
                async with (
                    streamable_http_client(
                        f"http://{alias}/mcp", http_client=http_client
                    ) as streams,
                    ClientSession(streams[0], streams[1]) as session,
                ):
                    init = await session.initialize()
                    assert init.server_info.name == "kagura-memory-cloud-public"
                    assert "Help center FAQ" in (init.instructions or "")
                    info = await session.call_tool("get_context_info", {})
                    assert not info.is_error
                    payload = json.loads(info.content[0].text)
                    assert payload["endpoint"]["public_id"] == published["public_id"]

                body, headers = _modern_call("get_context_info", 7)
                response = await http_client.post(f"http://{alias}/mcp", json=body, headers=headers)
                assert response.status_code == 200
                text_body = response.json()["result"]["content"][0]["text"]
                assert json.loads(text_body)["endpoint"]["public_id"] == published["public_id"]
    finally:
        async with factory() as s:
            await s.execute(delete(PublicMcpDomain).where(PublicMcpDomain.hostname == alias))
            await s.commit()
