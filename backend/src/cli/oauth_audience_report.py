"""How the stored OAuth tokens are spread over audience classes (#3361). Read-only.

Runs where the API runs (same environment), e.g. inside the API container,
from ``backend/``::

    python -m src.cli.oauth_audience_report

It prints one line per client class and audience class that occurs, with the
number of live token rows, and a total. The classes are the ones of the OAuth
Bearer usage counters (``docs/deployment.md``) and, beside a configured host
profile, those two named below. Nothing identifies a row, a client or a user,
and nothing is written.

A row is live when it is not revoked and its access token, or its refresh
token, is not revoked. Expiry is not evaluated: a row whose tokens ran out
without being revoked is counted.

``mcp`` and ``surface`` are decided with ``FRONTEND_URL`` and
``MCP_BASE_PATH`` of this process. With other values than the API has, their
rows are reported as ``other``.

Each row is classified for the host profile it belongs to (#3408). Beside a
configured host profile two more classes can occur, ``profile_mcp`` and
``other_profile``; a line for one of them is printed only when a row has it.
A token of class ``profile_mcp`` is accepted on the MCP endpoint of its profile
and nowhere else, and there only when its audience is exactly the profile's
resource identifier.

While ``HOST_PROFILES`` lists a host, a second block counts, per client class,
the rows of class ``other`` whose audience names a listed host (#3379). Hosts
are compared without scheme, port or path; a name under a listed host does not
count. No host is printed.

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

from auth.host_profile import record_profile_id  # noqa: E402
from auth.mcp_resource import (  # noqa: E402
    PROFILE_AUDIENCE_CLASSES,
    audience_host,
    request_audience_class,
)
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
    """Live tokens of one client and one host profile with one stored audience. Never printed."""

    client_id: str
    # ``None`` when the client row is gone.
    client: ClientFacts | None
    resource: str | None
    tokens: int
    # #3408: the stored host profile of the rows; ``None`` is the default profile.
    profile_id: str | None = None


async def load_rows(db: AsyncSession) -> list[TokenGroup]:
    """The live token rows, counted per client, stored audience and host profile."""
    columns = (
        OAuth2Token.client_id,
        OAuth2Client.client_id,
        OAuth2Client.provider,
        OAuth2Client.owner_id,
        OAuth2Client.token_endpoint_auth_method,
        OAuth2Token.resource,
        OAuth2Token.host_profile,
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
            profile_id=profile_id,
        )
        for client_id, known_id, provider, owner_id, method, resource, profile_id, tokens in rows
    ]


def build_report(groups: Iterable[TokenGroup]) -> Counter[tuple[str, str]]:
    """Live tokens per ``(client_class, audience_class)``.

    Each group is classified for the host profile its rows belong to (#3408).
    """
    counts: Counter[tuple[str, str]] = Counter()
    for group in groups:
        audience = request_audience_class(group.resource, record_profile_id(group.profile_id))
        counts[classify_client(group.client), audience] += group.tokens
    return counts


def _listed_hosts() -> frozenset[str]:
    """Every host ``HOST_PROFILES`` lists, enabled or not (#3379).

    Its own function: a test replaces it.
    """
    from config.settings import get_settings

    return frozenset(host for profile in get_settings().host_profile_list for host in profile.hosts)


def build_listed_report(groups: Iterable[TokenGroup], hosts: frozenset[str]) -> Counter[str]:
    """Live tokens per client class of class ``other`` whose audience names one of ``hosts``.

    ``hosts`` are ASCII names. An audience stored with non-ASCII letters is
    compared in its IDNA 2003 form (``audience_host``), so for the few characters
    IDNA 2008 encodes differently (e.g. the German sharp s) its row can be missed,
    or counted for another listed name. An audience stored in ASCII, an A-label
    included, is compared exactly.
    """
    counts: Counter[str] = Counter()
    for group in groups:
        if classify_audience(group.resource) == "other" and audience_host(group.resource) in hosts:
            counts[classify_client(group.client)] += group.tokens
    return counts


def render(counts: Mapping[tuple[str, str], int], listed: Mapping[str, int] | None = None) -> str:
    """The report as text: class names and counts only.

    Args:
        counts: Live tokens per ``(client_class, audience_class)``.
        listed: The second block, per client class; ``None`` leaves it out.
    """
    lines = [
        "Live OAuth token rows per client class and audience class",
        "",
        f"{'client_class':<16}{'audience_class':<16}{'tokens':>10}",
    ]
    for client_class in CLIENT_CLASSES:
        for audience in (*AUDIENCE_CLASSES, *PROFILE_AUDIENCE_CLASSES):
            tokens = counts.get((client_class, audience), 0)
            if tokens:
                lines.append(f"{client_class:<16}{audience:<16}{tokens:>10}")
    lines.append(f"{'total':<32}{sum(counts.values()):>10}")
    if listed is not None:
        lines += [
            "",
            "Rows of audience class other whose audience names a host listed in HOST_PROFILES",
            "",
            f"{'client_class':<32}{'tokens':>10}",
        ]
        for client_class in CLIENT_CLASSES:
            tokens = listed.get(client_class, 0)
            if tokens:
                lines.append(f"{client_class:<32}{tokens:>10}")
        lines.append(f"{'total':<32}{sum(listed.values()):>10}")
    return "\n".join(lines)


async def run(args: argparse.Namespace) -> int:
    """The command; returns the exit code."""
    from cli._env_guard import require_settings

    configure_logging(args.log_level)
    require_settings()
    hosts = _listed_hosts()
    groups: list[TokenGroup] = []
    try:
        async for db in get_db():
            groups = await load_rows(db)
            await db.rollback()
            break
    except Exception as exc:  # noqa: BLE001 - CLI boundary: report and exit non-zero
        print(f"error: {type(exc).__name__}", file=sys.stderr)
        return 1
    listed = build_listed_report(groups, hosts) if hosts else None
    print(render(build_report(groups), listed))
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
