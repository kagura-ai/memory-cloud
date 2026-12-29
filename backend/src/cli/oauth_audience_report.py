"""How the stored OAuth tokens are spread over audience classes (#3361). Read-only.

Runs where the API runs (same environment), e.g. inside the API container,
from ``backend/``::

    python -m src.cli.oauth_audience_report

It prints one line per client class and audience class that occurs, with the
number of live token rows, and a total. The classes are the ones of the OAuth
Bearer usage counters (``docs/deployment.md``). Nothing identifies a row, a
client or a user, and nothing is written.

A row is live when it is not revoked and its access token, or its refresh
token, is not revoked. Expiry is not evaluated: a row whose tokens ran out
without being revoked is counted.

``mcp`` and ``surface`` are decided with ``FRONTEND_URL`` and
``MCP_BASE_PATH`` of this process. With other values than the API has, their
rows are reported as ``other``.

Exit codes: 0 report printed · 1 error · 2 usage.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

sys.path.insert(0, str(Path(__file__).parent.parent))

from auth.oauth_usage_observation import (  # noqa: E402
    AUDIENCE_CLASSES,
    CLIENT_CLASSES,
    ClientFacts,
    classify_audience,
    classify_client,
)
from cli._oneshot import add_log_level_argument, configure_logging  # noqa: E402
from db.base import get_db  # noqa: E402
from models.auth import OAuth2Client, OAuth2Token  # noqa: E402


@dataclass(frozen=True)
class TokenGroup:
    """Live tokens of one client with one stored audience. Never printed."""

    client_id: str
    # ``None`` when the client row is gone.
    client: ClientFacts | None
    resource: str | None
    tokens: int


async def load_rows(db: AsyncSession) -> list[TokenGroup]:
    """The live token rows, counted per client and stored audience."""
    columns = (
        OAuth2Token.client_id,
        OAuth2Client.client_id,
        OAuth2Client.provider,
        OAuth2Client.owner_id,
        OAuth2Client.token_endpoint_auth_method,
        OAuth2Token.resource,
    )
    rows = await db.execute(
        select(*columns, func.count())
        .select_from(OAuth2Token)
        .outerjoin(OAuth2Client, OAuth2Client.client_id == OAuth2Token.client_id)
        .where(
            OAuth2Token.revoked.is_(False),
            or_(
                OAuth2Token.access_token_revoked_at.is_(None),
                and_(
                    OAuth2Token.refresh_token.is_not(None),
                    OAuth2Token.refresh_token_revoked_at.is_(None),
                ),
            ),
        )
        .group_by(*columns)
    )
    return [
        TokenGroup(
            client_id=client_id,
            client=None if known_id is None else ClientFacts(known_id, provider, owner_id, method),
            resource=resource,
            tokens=tokens,
        )
        for client_id, known_id, provider, owner_id, method, resource, tokens in rows
    ]


def build_report(groups: Iterable[TokenGroup]) -> Counter[tuple[str, str]]:
    """Live tokens per ``(client_class, audience_class)``."""
    counts: Counter[tuple[str, str]] = Counter()
    for group in groups:
        counts[classify_client(group.client), classify_audience(group.resource)] += group.tokens
    return counts


def render(counts: Mapping[tuple[str, str], int]) -> str:
    """The report as text: class names and counts only."""
    lines = [
        "Live OAuth token rows per client class and audience class",
        "",
        f"{'client_class':<16}{'audience_class':<16}{'tokens':>10}",
    ]
    for client_class in CLIENT_CLASSES:
        for audience in AUDIENCE_CLASSES:
            tokens = counts.get((client_class, audience), 0)
            if tokens:
                lines.append(f"{client_class:<16}{audience:<16}{tokens:>10}")
    lines.append(f"{'total':<32}{sum(counts.values()):>10}")
    return "\n".join(lines)


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    require_settings()
    groups: list[TokenGroup] = []
    try:
        async for db in get_db():
            groups = await load_rows(db)
            await db.rollback()
            break
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(render(build_report(groups)))
    return 0


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command line."""
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    add_log_level_argument(parser)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse())))
