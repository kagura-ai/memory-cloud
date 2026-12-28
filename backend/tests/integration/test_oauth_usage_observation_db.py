"""The OAuth usage flusher against real ``oauth_clients`` rows (#3356).

One row per client kind is stored, requests are counted under their client
ids, and one flush on a session of its own must report each under its class
and nothing that identifies a client.
"""

from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import pytest
import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.oauth_usage_observation import CLI_SEEDED_CLIENT_ID, OAuthUsageObserver
from models.auth import OAuth2Client


def _client(client_id: str, *, provider: str, owner_id: str | None, method: str) -> OAuth2Client:
    return OAuth2Client(
        client_id=client_id,
        client_secret_hash=hashlib.sha256(b"not-a-secret").hexdigest(),
        client_name=f"Usage test {client_id}",
        owner_id=owner_id,
        redirect_uris=["https://client.example.com/callback"],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="memory:read memory:write",
        token_endpoint_auth_method=method,
        provider=provider,
    )


@pytest.mark.asyncio
async def test_flush_resolves_real_client_rows_to_classes(async_engine):
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:12]
    owner = f"usage-owner-{tag}"
    kinds = {
        f"dep-{tag}": (
            "deployment",
            {"provider": "deployment", "owner_id": None, "method": "none"},
        ),
        f"op-{tag}": (
            "dcr_operator",
            {"provider": "operator_registered", "owner_id": None, "method": "none"},
        ),
        f"dcr-{tag}": ("dcr_builtin", {"provider": "claude", "owner_id": None, "method": "none"}),
        f"own-{tag}": (
            "user_created",
            {"provider": "custom", "owner_id": owner, "method": "client_secret_post"},
        ),
        f"old-{tag}": (
            "legacy_unowned",
            {"provider": "custom", "owner_id": None, "method": "none"},
        ),
    }
    created = list(kinds)
    async with factory() as session:
        for client_id, (_, columns) in kinds.items():
            session.add(_client(client_id, **columns))
        seeded = await session.scalar(
            select(OAuth2Client.token_endpoint_auth_method).where(
                OAuth2Client.client_id == CLI_SEEDED_CLIENT_ID
            )
        )
        if seeded is None:
            session.add(
                _client(CLI_SEEDED_CLIENT_ID, provider="custom", owner_id=None, method="none")
            )
            created.append(CLI_SEEDED_CLIENT_ID)
            seeded = "none"
        await session.commit()

    try:
        observer = OAuthUsageObserver(session_factory=factory)
        expected: dict[str, int] = {}
        for count, (client_id, (client_class, _)) in enumerate(kinds.items(), start=1):
            for _ in range(count):
                observer.record("rest", client_id, None, "memory:read")
            expected[client_class] = count
        observer.record("rest", f"gone-{tag}", None, "memory:read")
        expected["unknown"] = 1
        if seeded == "none":
            observer.record("rest", CLI_SEEDED_CLIENT_ID, None, "memory:read")
            expected["cli_seeded"] = 1

        with structlog.testing.capture_logs() as logs:
            await observer.flush()

        events = [entry for entry in logs if entry["event"] == "oauth_bearer_usage"]
        assert {e["client_class"]: e["count"] for e in events} == expected
        assert len(events) == len(expected)
        assert [e["event"] for e in logs if e not in events] == []
        emitted = json.dumps(logs, default=str)
        assert tag not in emitted
        assert CLI_SEEDED_CLIENT_ID not in emitted
        assert "Usage test" not in emitted
    finally:
        async with factory() as session:
            await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id.in_(created)))
            await session.commit()
