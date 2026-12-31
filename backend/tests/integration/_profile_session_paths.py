"""The identity, terms and account-link routes as drivable paths, on PostgreSQL (#3402).

``PATHS`` names what a request does, ``World`` runs it and records what it did:
the answer, the commands of the session store's Redis client, the shapes of its
SQL statements and what it left in the tables. The expected values are in the
tests that use it. Nothing here touches the profile table, so one path can be
run in any state of it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from types import SimpleNamespace
from typing import Any, NamedTuple
from uuid import uuid4

from fastapi import BackgroundTasks, HTTPException, Response
from pydantic import BaseModel
from sqlalchemy import select

from api.routes import auth as auth_routes
from api.routes import me_account, me_terms
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from models.auth import IdentityLink, User, UserOAuthProvider
from models.terms import TermsAcceptance
from services.identity_link_service import IdentityLinkService
from tests.api._profile_requests import DEFAULT_HOST, call_route, profile_request, raised
from tests.auth._mfa_policy import set_policy
from tests.integration._sign_in_pins import bind_get_db, commands, shapes, watching_store
from tests.integration._slot_world import StatementRecorder
from utils.datetime import utcnow
from utils.exceptions import MemoryCloudException

STATE = "st1"
VERSION = "2026-09"


class Seen(NamedTuple):
    """What one path did. ``rows`` is what the path is about, read after it."""

    answer: Any
    redis: list[tuple[str, str]]
    sql: list[str]
    rows: list[Any]


class World:
    """One path: its recorders, its accounts and what it did."""

    def __init__(self, mp: Any, maker: Any, engine: Any) -> None:
        self.mp = mp
        self.maker = maker
        self.engine = engine
        #: The host the requests come in on.
        self.host = DEFAULT_HOST
        self.manager, self.recording = watching_store(mp, 3600)
        self.tokens: dict[str, str] = {}
        #: The recorded statements in full, across the paths run.
        self.statements: list[str] = []
        bind_get_db(mp, maker)
        mp.setattr(auth_routes, "_session_manager", self.manager)
        mp.setenv("FRONTEND_URL", "https://app.example.com")
        set_policy(mp, "off")
        self.terms("")

    # --- set-up, not recorded ---

    def terms(self, version: str) -> None:
        self.mp.setattr(get_settings(), "terms_version", version)

    async def account(self, name: str) -> SimpleNamespace:
        """A committed account; ``name`` is what the pins call it."""
        user_id = f"{name}-{uuid4().hex[:10]}"
        user = User(
            user_id=user_id,
            email=f"{user_id}@example.test",
            name=name,
            role="user",
            auth_method="oauth",
            auth_provider="google",
        )
        async with self.maker() as db:
            db.add(user)
            await db.commit()
        self.tokens[user_id] = f"<{name}>"
        return SimpleNamespace(id=user.id, user_id=user_id, email=user.email, name=name)

    def session(self, *accounts: Any, host_profile: str = "default") -> str:
        """A session that holds ``accounts``, each proven now; the last one is active."""
        first, *others = [_identity(account) for account in accounts]
        sid = self.manager.create_session(
            first, amr="oauth", proven_at=utcnow(), host_profile=host_profile
        )
        for other in others:
            assert self.manager.add_account(
                sid, other, amr="oauth", proven_at=utcnow(), expected_profile=host_profile
            )
        self.tokens[sid] = "<sid>"
        return sid

    async def linked(self, one: Any, other: Any) -> None:
        async with self.maker() as db:
            await IdentityLinkService(db).link(one.user_id, other.user_id)
            await db.commit()

    # --- the requests ---

    async def _record(
        self, call: Callable[[], Awaitable[Any]], rows: Callable[[Any], Awaitable[list[Any]]] | None
    ) -> Seen:
        self.recording.commands.clear()
        with StatementRecorder(self.engine) as recorder:
            try:
                answer = _answer(await call())
            except (HTTPException, MemoryCloudException) as exc:
                answer = raised(exc)
        self.statements += recorder.statements
        redis = commands(self.recording, self.tokens)
        left: list[Any] = []
        if rows is not None:
            async with self.maker() as db:
                left = await rows(db)
        return Seen(self.named(answer), redis, shapes(recorder.statements), self.named(left))

    async def _route(self, route: Callable[..., Any], account: Any, **kwargs: Any) -> Any:
        """Call ``route`` for ``account`` on a request session, as the application would."""
        async with self.maker() as db:
            try:
                result = await call_route(
                    route,
                    user={**_identity(account), "current_workspace_id": None},
                    db=db,
                    background_tasks=BackgroundTasks(),
                    **kwargs,
                )
                await db.commit()
            except Exception:
                await db.rollback()
                raise
        return result

    def _request(self, method: str, path: str, sid: str | None = None) -> Any:
        return profile_request(
            self.host,
            method=method,
            path=path,
            cookies={SESSION_COOKIE_NAME: sid} if sid else None,
        )

    async def identity(self, account: Any) -> Seen:
        """``GET /api/v1/auth/me``."""
        request = self._request("GET", "/api/v1/auth/me")
        return await self._record(
            lambda: self._route(auth_routes.get_current_user_info, account, request=request), None
        )

    async def accept_terms(self, account: Any, version: str) -> Seen:
        """``POST /api/v1/me/terms-acceptance``."""
        request = self._request("POST", "/api/v1/me/terms-acceptance")

        async def _rows(db: Any) -> list[Any]:
            found = await db.execute(
                select(
                    TermsAcceptance.version,
                    TermsAcceptance.source,
                    TermsAcceptance.host_profile,
                )
                .where(TermsAcceptance.user_id == account.user_id)
                .order_by(TermsAcceptance.accepted_at)
            )
            return [tuple(row) for row in found]

        return await self._record(
            lambda: self._route(
                me_terms.accept_terms,
                account,
                request=request,
                payload=me_terms.TermsAcceptanceRequest(version=version),
            ),
            _rows,
        )

    async def provider_link(self, account: Any, sid: str) -> Seen:
        """The callback of a provider link ``account`` started in the session ``sid``."""
        fake = self.recording.fake
        for name, value in (
            ("oauth2_state_intent", "link"),
            ("oauth2_state_user", account.user_id),
            ("oauth2_state_session", sid),
            ("oauth2_return_to", "/profile?linked=1"),
        ):
            fake.setex(f"{name}:{STATE}", 300, value)
        sub = f"github-{uuid4().hex[:10]}"
        self.tokens[sub] = "<github sub>"
        request = self._request("GET", "/api/v1/auth/github/callback", sid)

        async def _rows(db: Any) -> list[Any]:
            found = await db.execute(
                select(UserOAuthProvider.user_id, UserOAuthProvider.oauth_sub).where(
                    UserOAuthProvider.user_id == account.user_id
                )
            )
            return [tuple(row) for row in found]

        return await self._record(
            lambda: auth_routes._maybe_link_redirect(
                state=STATE,
                request=request,
                provider="github",
                idp_sub=sub,
                idp_email="from-provider@example.test",
                ip_address="203.0.113.7",
                user_agent="pytest",
            ),
            _rows,
        )

    async def identity_links(self, account: Any, sid: str) -> Seen:
        """``GET /api/v1/me/account/identity-links``."""
        request = self._request("GET", "/api/v1/me/account/identity-links", sid)
        return await self._record(
            lambda: self._route(me_account.list_identity_links, account, request=request), None
        )

    async def identity_link(self, account: Any, target: Any, sid: str) -> Seen:
        """``POST /api/v1/me/account/identity-links`` naming ``target``."""
        request = self._request("POST", "/api/v1/me/account/identity-links", sid)

        async def _rows(db: Any) -> list[Any]:
            found = await db.scalars(
                select(IdentityLink.user_id).where(
                    IdentityLink.user_id.in_([account.user_id, target.user_id])
                )
            )
            return sorted(found)

        return await self._record(
            lambda: self._route(
                me_account.link_identity,
                account,
                request=request,
                body=me_account.IdentityLinkTarget(user_id=target.user_id),
            ),
            _rows,
        )

    def named(self, value: Any) -> Any:
        """``value`` with the random parts of the run replaced by their names."""
        if isinstance(value, dict):
            return {key: self.named(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return type(value)(self.named(item) for item in value)
        if isinstance(value, datetime):
            return "<time>"
        if isinstance(value, str):
            for random, name in self.tokens.items():
                value = value.replace(random, name)
        return value


def _identity(account: Any) -> dict[str, Any]:
    return {
        "sub": account.user_id,
        "user_id": account.user_id,
        "email": account.email,
        "name": account.name,
        "role": "user",
    }


def _answer(result: Any) -> Any:
    if isinstance(result, Response):
        return (result.status_code, result.headers.get("location"))
    if isinstance(result, BaseModel):
        return result.model_dump()
    if isinstance(result, dict) and "user" in result:
        user = dict(result["user"])
        for name in ("created_at", "server_time"):
            user[name] = "<time>" if user[name] else None
        return {"user": user}
    return result


# --- the paths ----------------------------------------------------------------------------


Path = Callable[[World], Awaitable[Seen]]


async def _identity_route(world: World) -> Seen:
    return await world.identity(await world.account("owner"))


async def _identity_with_terms(world: World) -> Seen:
    world.terms(VERSION)
    return await world.identity(await world.account("owner"))


async def _identity_of_a_linked_account(world: World) -> Seen:
    owner, other = await world.account("owner"), await world.account("other")
    await world.linked(owner, other)
    return await world.identity(owner)


async def _terms_switched_off(world: World) -> Seen:
    return await world.accept_terms(await world.account("owner"), VERSION)


async def _terms_of_another_version(world: World) -> Seen:
    world.terms(VERSION)
    return await world.accept_terms(await world.account("owner"), "2020-01")


async def _terms_accepted(world: World) -> Seen:
    world.terms(VERSION)
    return await world.accept_terms(await world.account("owner"), VERSION)


async def _terms_accepted_again(world: World) -> Seen:
    world.terms(VERSION)
    owner = await world.account("owner")
    await world.accept_terms(owner, VERSION)
    return await world.accept_terms(owner, VERSION)


async def _provider_link(world: World) -> Seen:
    owner = await world.account("owner")
    return await world.provider_link(owner, world.session(owner))


async def _provider_link_session_lost(world: World) -> Seen:
    """The session ends between the check at the callback and the one under the lock."""
    owner = await world.account("owner")
    sid = world.session(owner)
    held = world.manager.session_holds_user

    def _holds_once(session_id: str, user_id: str) -> bool:
        answer = held(session_id, user_id)
        world.recording.fake.delete(f"session:{session_id}")
        return answer

    world.mp.setattr(world.manager, "session_holds_user", _holds_once)
    return await world.provider_link(owner, sid)


async def _identity_links(world: World) -> Seen:
    owner, other = await world.account("owner"), await world.account("other")
    return await world.identity_links(owner, world.session(other, owner))


async def _identity_link(world: World) -> Seen:
    owner, other = await world.account("owner"), await world.account("other")
    return await world.identity_link(owner, other, world.session(other, owner))


async def _identity_link_of_a_stranger(world: World) -> Seen:
    owner, stranger = await world.account("owner"), await world.account("stranger")
    return await world.identity_link(owner, stranger, world.session(owner))


PATHS: dict[str, Path] = {
    "identity": _identity_route,
    "identity, terms to accept": _identity_with_terms,
    "identity, a linked account": _identity_of_a_linked_account,
    "terms, switched off": _terms_switched_off,
    "terms, another version": _terms_of_another_version,
    "terms, accepted": _terms_accepted,
    "terms, accepted again": _terms_accepted_again,
    "provider link": _provider_link,
    "provider link, session lost": _provider_link_session_lost,
    "identity links": _identity_links,
    "identity link": _identity_link,
    "identity link, not in the session": _identity_link_of_a_stranger,
}
