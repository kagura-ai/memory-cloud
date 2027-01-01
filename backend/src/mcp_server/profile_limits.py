"""Request limits of the MCP endpoint of an additional host profile (#3428).

One ``ProfileRequestLimits`` per request, built by ``mcp_server.transport``; the
default host profile builds none and counts nothing. Counters in Redis, each
for one clock minute:

- the accepted requests of an account on the profile, against the minute number
  of the plan of its workspace there. All connections of the account share it;
  the web has a counter of its own. A batch counts its messages;
- the refusals of one token from one address. After
  ``PROFILE_MCP_REFUSED_TOKEN_LIMIT`` the token is not looked up any more;
- the refusals of one address. They only write one warning, because many people
  may be behind one address.

A request without a token that can be read from its one ``Authorization``
header is never counted. ``REQUEST_LIMITS_MODE=report`` counts the same way
and logs ``request_limit_would_refuse`` in place of refusing. Nothing here
breaks a request: a counter that cannot be read or moved refuses nothing.

Keys and log lines hold no token and no address, only keyed hashes.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypeVar

from starlette.types import Scope

from config.rate_limits import (
    PROFILE_MCP_REFUSED_CLIENT_WARNING,
    PROFILE_MCP_REFUSED_TOKEN_LIMIT,
    TIER_RATE_LIMITS,
)
from config.settings import get_settings
from mcp_server.auth import bearer_token
from services import request_limits
from utils.datetime import utcnow
from utils.exceptions import AuthenticationError
from utils.hashing import hmac_sha256_hex
from utils.logger import get_logger

if TYPE_CHECKING:
    from mcp_server.profile_connection import ProfileConnection

logger = get_logger(__name__)

_MINUTE = 60
_LABEL = "mcp-profile-limits"
T = TypeVar("T")


@dataclass(frozen=True)
class LimitRefusal:
    """The headers of a 429."""

    headers: dict[str, str]


@dataclass(frozen=True)
class _AccountCount:
    """The minute count of the account, for the second step of a batch."""

    key: str
    limit: int
    log: dict[str, str | None]


def sent_token(scope: Scope) -> str | None:
    """The Bearer token of the request; None without one, or when it cannot be told which."""
    values = [value for name, value in scope.get("headers", []) if name == b"authorization"]
    if len(values) != 1:
        return None
    try:
        return bearer_token(values[0])
    except AuthenticationError:
        return None


class ProfileRequestLimits:
    """The counts of one request; every method answers None when it refuses nothing."""

    def __init__(self, scope: Scope, *, host_profile: str) -> None:
        client = scope.get("client")
        self._profile = host_profile
        self._token = sent_token(scope)
        self._address = str(client[0]) if client else "unknown"
        self._path: str = scope.get("path", "")
        # Once per request: a batch whose body arrives later counts in one minute.
        self._minute = f"{utcnow():%Y-%m-%d-%H-%M}"
        self._account: _AccountCount | None = None
        #: A count failed: no further command for this request.
        self._off = False
        #: One line per request: the first limit it meets.
        self._logged = False

    # ------------------------------------------------------------------- the steps

    async def before_lookup(self) -> LimitRefusal | None:
        """Refuse a token that was refused too often in this minute, before it is looked up."""
        if self._token is None:
            return None
        return await self._safely(self._before_lookup(self._token))

    async def refused(self) -> None:
        """Count a token that was refused (401, or 403 for the account of the connection)."""
        if self._token is not None:
            await self._safely(self._refused(self._token))

    async def accepted(self, user_id: str, connection: ProfileConnection) -> LimitRefusal | None:
        """Count one accepted request; not when the plan could not be read."""
        return await self._safely(self._accepted(user_id, connection))

    async def batch(self, further: int) -> LimitRefusal | None:
        """Count the messages of a batch after its first one, under the same key."""
        if self._account is None:
            return None
        return await self._safely(self._add(self._account, further))

    # ------------------------------------------------------------------- the counts

    async def _before_lookup(self, token: str) -> LimitRefusal | None:
        log = self._log(None, None, None)
        quota = "mcp_refused_token"
        count = await request_limits.counted_requests(self._token_key(token), quota=quota, log=log)
        if count is None:
            self._off = True
            return None
        if count < PROFILE_MCP_REFUSED_TOKEN_LIMIT:
            return None
        enforced = self._over(
            quota, count, PROFILE_MCP_REFUSED_TOKEN_LIMIT, log | {"client": self._client()[:16]}
        )
        if not enforced:
            return None
        await self._refused_client()
        return LimitRefusal({"Retry-After": str(_MINUTE)})

    async def _refused(self, token: str) -> None:
        await self._count(self._token_key(token), "mcp_refused_token", self._log(None, None, None))
        await self._refused_client()

    async def _refused_client(self) -> None:
        client = self._client()
        count = await self._count(
            self._key("client", client), "mcp_refused_client", self._log(None, None, None)
        )
        # Equal, not above: each value is counted once, so one line per minute.
        if count == PROFILE_MCP_REFUSED_CLIENT_WARNING:
            logger.warning(
                "mcp_refused_requests_high",
                profile=self._profile,
                client=client[:16],
                count=count,
                window_seconds=_MINUTE,
            )

    async def _accepted(self, user_id: str, connection: ProfileConnection) -> LimitRefusal | None:
        allowance = connection.allowance
        if allowance is None:
            return None
        self._account = _AccountCount(
            self._key("user", f"{user_id}:minute"),
            TIER_RATE_LIMITS[allowance.plan].requests_per_minute,
            self._log(user_id, allowance.plan.value, str(connection.workspace_id)),
        )
        return await self._add(self._account, 1)

    async def _add(self, account: _AccountCount, amount: int) -> LimitRefusal | None:
        count = await self._count(account.key, "mcp_per_minute", account.log, amount)
        if count is None or count <= account.limit:
            return None
        if not self._over("mcp_per_minute", count, account.limit, account.log):
            return None
        return LimitRefusal(
            {
                "Retry-After": str(_MINUTE),
                "X-RateLimit-Limit": str(account.limit),
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": str(int(time.time()) + _MINUTE),
            }
        )

    # -------------------------------------------------------------------- the parts

    async def _safely(self, step: Awaitable[T]) -> T | None:
        """Run a step; an error is logged by its class, and the request goes on."""
        try:
            return await step
        except Exception as exc:  # noqa: BLE001 - a limit never breaks a request
            self._off = True
            logger.error(
                "mcp_profile_limit_failed", profile=self._profile, error=type(exc).__name__
            )
            return None

    async def _count(
        self, key: str, quota: str, log: dict[str, str | None], amount: int = 1
    ) -> int | None:
        """Move a counter; nothing after a first failure, so one wait and one warning."""
        if self._off:
            return None
        count = await request_limits.count_request(
            key, _MINUTE, quota=quota, log=log, amount=amount
        )
        self._off = count is None
        return count

    def _over(self, quota: str, count: int, limit: int, log: dict[str, str | None]) -> bool:
        """Log a used-up limit; whether it refuses the request."""
        enforced = get_settings().request_limits_mode == "enforce"
        if not self._logged:
            self._logged = True
            logger.warning(
                "rate_limit_exceeded" if enforced else "request_limit_would_refuse",
                quota=quota,
                count=count,
                limit=limit,
                **log,
            )
        return enforced

    def _log(
        self, user_id: str | None, plan: str | None, workspace_id: str | None
    ) -> dict[str, str | None]:
        return {
            "user_id": user_id,
            "path": self._path,
            "caller": "oauth_bearer",
            "plan": plan,
            "workspace_id": workspace_id,
            "profile": self._profile,
        }

    def _key(self, kind: str, subject: str) -> str:
        return f"rate_limit:mcp:{self._profile}:{kind}:{subject}:{self._minute}"

    def _token_key(self, token: str) -> str:
        return self._key("refused", self._hash("token", self._address, token))

    def _client(self) -> str:
        return self._hash("client", self._address)

    def _hash(self, kind: str, *values: str) -> str:
        """Keyed: a Redis error logs the key, and the database stores a plain digest of a token."""
        text = "\n".join((_LABEL, kind, self._profile, *values))
        return hmac_sha256_hex(text, get_settings().audit_hmac_key)[:32]
