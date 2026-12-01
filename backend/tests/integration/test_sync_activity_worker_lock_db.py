"""Activity reads and worker requests share the workspace row (#3075).

A worker request (token issuance and every feed operation) holds the workspace
row ``FOR NO KEY UPDATE`` through its commit; an activity read holds it ``FOR
KEY SHARE``. The two modes do not conflict, so neither waits for the other.
Every writer that takes the row ``FOR UPDATE`` still excludes both.

Every test runs real PostgreSQL sessions against the HTTP routes, so the lock
modes are the database's own.
"""

import asyncio
from contextlib import asynccontextmanager
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from api.routes import sync_feeds
from models.auth import Workspace
from models.sync_feed import SyncFeed
from services import integration_entitlements, sync_activity
from services import sync_credentials as credential_service
from services.workspace_locks import lock_workspace_for_update
from tests.integration import sync_credential_fixtures as credentials
from tests.integration import test_sync_activity_db as fixtures
from tests.integration.sync_feed_fixtures import committed, human, product, service, staged
from tests.integration.test_sync_credentials_concurrency_db import paused_write
from tests.integration.test_sync_installation_concurrency_db import wait_blocked
from tests.integration.test_sync_management_shared_lock_db import workspace_locks_emitted
from utils.exceptions import ConflictError

pytestmark = pytest.mark.asyncio(loop_scope="session")
store, worker, feeds, activity = fixtures.store, fixtures.worker, fixtures.feeds, fixtures.activity

SUFFIXES = [
    "activity",
    "activity/runs",
    "activity/runs/{run_id}",
    "activity/events",
]
ORIGINS = ["plain", "manual"]


def suffix_of(template, activity, run_id):
    return template.format(fid=activity.fid, run_id=run_id)


async def manual_request(activity):
    """A manual request the reading member makes."""
    made = await human(
        activity, "POST", "activity/requests", role="member", body={"operation_id": str(uuid4())}
    )
    assert made.status_code == 201, made.text
    return made.json()["request_id"]


async def prepared_run(activity, origin):
    """A prepared run and its commit body.

    ``manual``: the reading member's request, with a destructive diff that
    member approved, so the commit holds the member's users, membership,
    context-membership and OIDC rows.
    """
    if origin == "plain":
        row = await staged(activity, [product()])
        return row, {"diff_hash": row["diff_hash"]}
    await committed(activity, [product("one"), product("two")])
    request_id = await manual_request(activity)
    row = await staged(activity, [product("one")], manual_request_id=request_id)
    assert row["requires_approval"] is True
    approval = await human(
        activity,
        "POST",
        f"runs/{row['run_id']}/approvals",
        role="member",
        body={"diff_hash": row["diff_hash"]},
    )
    assert approval.status_code == 200, approval.text
    return row, {"diff_hash": row["diff_hash"], "approval_id": approval.json()["approval_id"]}


@asynccontextmanager
async def open_commit(activity, monkeypatch, run_id, body):
    """Hold a worker commit open after the commit ran, before its transaction commits.

    The worker transaction then holds every lock a real commit holds.
    """
    inside, release = asyncio.Event(), asyncio.Event()
    original = sync_feeds.commit_run

    async def paused(*args, **kwargs):
        result = await original(*args, **kwargs)
        inside.set()
        await release.wait()
        return result

    monkeypatch.setattr(sync_feeds, "commit_run", paused)
    task = asyncio.create_task(service(activity, "POST", f"runs/{run_id}/commit", body=body))
    outcome = {}
    try:
        await asyncio.wait_for(inside.wait(), 10)
        yield outcome
    finally:
        release.set()
        outcome["response"] = await asyncio.wait_for(task, 10)
        monkeypatch.setattr(sync_feeds, "commit_run", original)


def pause_after_boundary(monkeypatch):
    """Hold every activity read after its boundary took all its locks."""
    inside, release = asyncio.Event(), asyncio.Event()
    original = sync_activity.lock_membership

    async def paused(*args, **kwargs):
        await original(*args, **kwargs)
        inside.set()
        await release.wait()

    monkeypatch.setattr(sync_activity, "lock_membership", paused)
    return inside, release


async def feed_revision(activity):
    async with activity.factory() as db:
        return await db.scalar(select(SyncFeed.revision).where(SyncFeed.id == activity.fid))


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize("template", SUFFIXES)
async def test_activity_read_answers_while_a_worker_commit_is_open(
    activity, monkeypatch, template, origin
):
    row, body = await prepared_run(activity, origin)
    run_id = row["run_id"]
    role = "member" if origin == "manual" else "owner"
    suffix = suffix_of(template, activity, run_id)
    before = await feed_revision(activity)
    async with open_commit(activity, monkeypatch, run_id, body) as outcome:
        seen, stop_recording = workspace_locks_emitted(activity)
        try:
            response = await asyncio.wait_for(human(activity, "GET", suffix, role=role), 10)
        finally:
            stop_recording()
        assert response.status_code == 200, response.text
        # One shared attempt, no retry.
        assert seen == ["FOR KEY SHARE NOWAIT"], seen
        if template == "activity/runs/{run_id}":
            assert response.json()["state"] == "prepared"
            assert response.json()["search"] == {"state": "not_committed", "reason": None}
            assert response.json()["index_progress"] == {"indexed": 0, "total": 0}
        if template == "activity/feeds":
            assert [item["revision"] for item in response.json()["items"]] == [before]
        if template == "activity/feeds/{fid}":
            assert response.json()["revision"] == before
    assert outcome["response"].status_code == 200, outcome["response"].text
    after = await human(activity, "GET", f"activity/runs/{run_id}", role=role)
    assert after.status_code == 200, after.text
    assert after.json()["state"] == "committed"
    assert await feed_revision(activity) == before + 1
    if template.startswith("activity/feeds"):
        feed = await human(activity, "GET", f"activity/feeds/{activity.fid}", role=role)
        assert feed.json()["revision"] == before + 1


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize("template", SUFFIXES)
async def test_worker_requests_proceed_while_an_activity_read_is_open(
    activity, monkeypatch, template, origin
):
    first = await committed(activity, [product("one")])
    request_id = await manual_request(activity) if origin == "manual" else None
    role = "member" if origin == "manual" else "owner"
    inside, release = pause_after_boundary(monkeypatch)
    reader = asyncio.create_task(
        human(activity, "GET", suffix_of(template, activity, first["run_id"]), role=role)
    )
    try:
        await asyncio.wait_for(inside.wait(), 10)
        token = await asyncio.wait_for(credentials.mint(activity), 10)
        assert token["expires_in"] == 300
        extra = {"manual_request_id": request_id} if request_id else {}
        cycle = await asyncio.wait_for(
            committed(activity, [product("one"), product("two")], **extra), 10
        )
        assert cycle["state"] == "committed"
    finally:
        release.set()
    response = await asyncio.wait_for(reader, 10)
    assert response.status_code == 200, response.text


async def test_activity_read_answers_while_a_token_issuance_is_open(activity, monkeypatch):
    inside, release = asyncio.Event(), asyncio.Event()
    original = credential_service._authority

    @asynccontextmanager
    async def paused(*args, **kwargs):
        async with original(*args, **kwargs) as authority:
            inside.set()
            await release.wait()
            yield authority

    monkeypatch.setattr(credential_service, "_authority", paused)
    issuance = asyncio.create_task(credentials.mint(activity))
    try:
        await asyncio.wait_for(inside.wait(), 10)
        for suffix in ("activity",):
            response = await asyncio.wait_for(human(activity, "GET", suffix), 10)
            assert response.status_code == 200, response.text
    finally:
        release.set()
    assert (await asyncio.wait_for(issuance, 10))["expires_in"] == 300


async def test_an_open_read_excludes_every_writer_that_takes_the_row(activity, monkeypatch):
    inside, release = pause_after_boundary(monkeypatch)
    reader = asyncio.create_task(human(activity, "GET", "activity"))
    try:
        await asyncio.wait_for(inside.wait(), 10)
        async with activity.factory() as writer:
            with pytest.raises(
                ConflictError, match=r"^Workspace is being modified; retry the operation$"
            ):
                await lock_workspace_for_update(writer, activity.store.wid, nowait=True)
            await writer.rollback()
        async with activity.factory() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
            # The waiting form waits; its lock timeout is the same 55P03.
            with pytest.raises(ConflictError) as timed_out:
                await lock_workspace_for_update(writer, activity.store.wid)
            assert "lock timeout" in str(timed_out.value.__cause__)
            await writer.rollback()
        async with activity.factory() as writer:
            await writer.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError, match="lock timeout"):
                await writer.execute(
                    text("DELETE FROM workspaces WHERE id = :wid"), {"wid": activity.store.wid}
                )
            await writer.rollback()
    finally:
        release.set()
    assert (await asyncio.wait_for(reader, 10)).status_code == 200
    async with activity.factory() as db:
        assert await db.get(Workspace, activity.store.wid) is not None


async def test_manual_request_still_waits_for_a_worker_request(activity, monkeypatch):
    row, body = await prepared_run(activity, "plain")
    async with open_commit(activity, monkeypatch, row["run_id"], body) as outcome:
        denied = await human(
            activity,
            "POST",
            "activity/requests",
            role="member",
            body={"operation_id": str(uuid4())},
        )
        assert denied.status_code == 409, denied.text
        assert denied.json() == {"error": "RES-002"}
    assert outcome["response"].status_code == 200, outcome["response"].text
    created = await human(
        activity, "POST", "activity/requests", role="member", body={"operation_id": str(uuid4())}
    )
    assert created.status_code == 201, created.text


async def test_worker_guard_lock_mode_and_what_it_excludes(activity):
    token = (await credentials.mint(activity))["access_token"]
    task, finish = await paused_write(activity, token)
    try:
        for mode, clause in (
            ("key_share", {"read": True, "key_share": True}),
            ("share", {"read": True}),
            ("no_key_update", {"key_share": True}),
            ("update", {}),
        ):
            async with activity.factory() as other:
                statement = (
                    select(Workspace.id)
                    .where(Workspace.id == activity.store.wid)
                    .with_for_update(nowait=True, **clause)
                )
                if mode == "key_share":
                    assert await other.scalar(statement) == activity.store.wid
                else:
                    with pytest.raises(DBAPIError) as busy:
                        await other.execute(statement)
                    assert busy.value.orig.sqlstate == "55P03", mode
                await other.rollback()
    finally:
        finish.set()
        await asyncio.wait_for(task, 10)
    seen, stop_recording = workspace_locks_emitted(activity)
    try:
        response = await service(activity, "GET", "schema")
    finally:
        stop_recording()
    assert response.status_code == 200, response.text
    assert seen == ["FOR NO KEY UPDATE", "FOR NO KEY UPDATE"], seen


async def test_two_worker_requests_still_take_turns(activity, monkeypatch):
    token = (await credentials.mint(activity))["access_token"]
    task, finish = await paused_write(activity, token)
    original, pids = integration_entitlements._workspace, asyncio.Queue()

    async def observed(db, wid, *, lock, **kwargs):
        if lock:
            await pids.put(await db.scalar(text("SELECT pg_backend_pid()")))
        return await original(db, wid, lock=lock, **kwargs)

    monkeypatch.setattr(integration_entitlements, "_workspace", observed)

    async def second():
        async with activity.factory() as db:
            async with credential_service.sync_token_boundary(
                db, token, UUID(activity.target["installation_id"]), operation="records:write"
            ):
                pass

    follower = asyncio.create_task(second())
    try:
        pid = await asyncio.wait_for(pids.get(), 10)
        await wait_blocked(activity.store, pid)
        assert not follower.done()
    finally:
        finish.set()
    await asyncio.wait_for(task, 10)
    await asyncio.wait_for(follower, 10)
