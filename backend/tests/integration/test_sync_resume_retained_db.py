"""Resume from manual mode with retained feeds (#3357).

One feed has no readable source any more, so no candidate exists for it. The
resume names it as retained: its unchanged rows are not touched, its edited and
deleted rows return to the last committed records, and every other feed needs
a fresh candidate as before.
"""

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from models.auth import AuditLog, Context
from models.deferred_point_delete import DeferredPointDelete
from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    MemoryRevision,
    NeuralMemoryEdge,
)
from models.resource import IndexerState, ResourceEvent
from models.sync_feed import SyncFeed, SyncIndexOutbox, SyncRecord, SyncRun
from models.sync_installation import SyncInstallation
from models.sync_management import (
    SyncManagedTarget,
    SyncManualRetirement,
    SyncResumeCandidate,
    SyncResumePreview,
)
from repositories.memory import MemoryRepository
from services import resource_indexer, sync_management, sync_resume
from services.sync_feed_index import index_status
from tests.integration import test_sync_management_db as management
from tests.integration.sync_feed_fixtures import committed, human, product, request, service, staged
from tests.integration.test_sync_management_db import apply_pending, finalize, manual, mint, stop

pytestmark = pytest.mark.asyncio(loop_scope="session")
store, worker, feeds = management.store, management.worker, management.feeds


@pytest_asyncio.fixture(loop_scope="session")
async def managed(feeds, monkeypatch):
    """The managed installation with a second configured feed, the switch on."""
    async for subject in management.managed.__wrapped__(feeds, monkeypatch):
        monkeypatch.setattr(
            sync_management.get_settings(), "sync_resume_retained_feeds_enabled", True
        )
        subject.other = uuid4()
        result = await human(
            subject,
            "PUT",
            f"feeds/{subject.other}",
            body={"kind": "product", "config_hash": "1" * 64},
        )
        assert result.status_code == 200, result.text
        yield subject


def ctx(subject):
    return UUID(subject.target["context_id"])


def pk(subject):
    return UUID(subject.target["resource_pk"])


async def pin(subject, records, feed_id=None):
    await mint(subject)
    row = await staged(subject, records, feed_id=str(feed_id or subject.other))
    result = await service(subject, "POST", "resume-candidates", body={"run_id": row["run_id"]})
    assert result.status_code == 200, result.text
    return result.json()


async def preview(subject, *retained):
    return await human(
        subject,
        "POST",
        "management/resume/preview",
        body={"retained_feed_ids": [str(feed) for feed in retained]},
    )


async def confirm(subject, shown, operation_id=None, **extra):
    return await human(
        subject,
        "POST",
        "management/resume/confirm",
        body={
            "operation_id": operation_id or str(uuid4()),
            "preview_id": shown["preview_id"],
            "diff_hash": shown["diff_hash"],
            **extra,
        },
    )


async def live_rows(subject):
    """Live rows by the external id of their record (hand-written rows by summary)."""
    async with subject.factory() as db:
        names = dict(
            (
                await db.execute(
                    select(SyncRecord.doc_id, SyncRecord.external_id).where(
                        SyncRecord.resource_pk == pk(subject)
                    )
                )
            ).all()
        )
        rows = (
            await db.scalars(
                select(Memory).where(Memory.context_id == ctx(subject), Memory.deleted_at.is_(None))
            )
        ).all()
        found = {names.get(row.resource_doc_id, row.summary): row for row in rows}
        assert len(found) == len(rows)
        return found


async def edit(subject, mid, **changes):
    async with subject.factory() as db:
        row = await db.get(Memory, mid)
        for name, value in changes.items():
            setattr(row, name, value)
        if "context" not in changes:
            row.version += 1
        await MemoryRepository(db).update(mid, row)
        await db.commit()


async def forget(subject, mid):
    async with subject.factory() as db:
        assert (
            await MemoryRepository(db).soft_delete(mid, deleted_by=subject.store.users["owner"])
            == 1
        )
        await db.commit()


async def note(subject):
    async with subject.factory() as db:
        row = Memory(
            user_id=subject.store.users["owner"],
            workspace_id=subject.store.wid,
            context_id=ctx(subject),
            summary="Hand-written note",
            content="Written in manual mode",
            type="note",
            client="pytest",
        )
        await MemoryRepository(db).create(row)
        await db.commit()
        return row.id


async def feed_state(subject, feed_id):
    """Everything canonical about one feed, for before/after comparisons."""
    async with subject.factory() as db:
        records = (
            await db.execute(
                select(
                    SyncRecord.external_id,
                    SyncRecord.version,
                    SyncRecord.last_event_id,
                    SyncRecord.payload,
                )
                .where(SyncRecord.feed_id == feed_id)
                .order_by(SyncRecord.external_id)
            )
        ).all()
        runs = (
            await db.scalars(select(SyncRun.id).where(SyncRun.feed_id == feed_id).order_by("id"))
        ).all()
        events = await db.scalar(
            select(func.count())
            .select_from(ResourceEvent)
            .where(
                ResourceEvent.resource_pk == pk(subject),
                ResourceEvent.doc_id.in_(
                    select(SyncRecord.doc_id).where(SyncRecord.feed_id == feed_id)
                ),
            )
        )
        revision = await db.scalar(select(SyncFeed.revision).where(SyncFeed.id == feed_id))
        return [tuple(row) for row in records], runs, events, revision


async def mode(subject):
    async with subject.factory() as db:
        return (await db.get(SyncManagedTarget, subject.iid)).mode


async def published(subject, monkeypatch, names=("a1", "a2", "a3", "a4")):
    """Two feeds with indexed records, then manual mode."""
    await committed(subject, [product(name) for name in names])
    await committed(subject, [product("b1")], feed_id=str(subject.other))
    await apply_pending(subject, monkeypatch)
    await manual(subject)
    return await live_rows(subject)


@pytest_asyncio.fixture(loop_scope="session")
async def scenario(managed, monkeypatch):
    """a2 edited, a3 deleted, a note added; a candidate for the other feed only."""
    rows = await published(managed, monkeypatch)
    await edit(managed, rows["a2"].id, content=json.dumps({"title": "Edited by hand"}))
    await forget(managed, rows["a3"].id)
    noted = await note(managed)
    await pin(managed, [product("b1", title="Fresh source")])
    return SimpleNamespace(
        rows=rows, note=noted, before=await feed_state(managed, managed.fid), subject=managed
    )


async def resume_audits(subject):
    """What the audit rows of this installation's confirmed resumes stored."""
    async with subject.factory() as db:
        rows = (
            await db.scalars(
                select(AuditLog)
                .where(
                    AuditLog.action == "sync.management.resumed",
                    AuditLog.resource == f"sync:{subject.iid}",
                )
                .order_by(AuditLog.id)
            )
        ).all()
        return [row.user_metadata for row in rows]


async def resumed(subject, *retained):
    shown = await preview(subject, *retained)
    assert shown.status_code == 200, shown.text
    result = await confirm(subject, shown.json())
    assert result.status_code == 200, result.text
    assert result.json()["mode"] == "feed"
    return shown.json()


async def test_the_preview_lists_what_happens_to_a_retained_feeds_rows(managed, scenario):
    result = await preview(managed, managed.fid)
    assert result.status_code == 200, result.text
    shown = result.json()
    assert shown["totals"] == {"retire": 3, "publish": 1, "restore": 2, "retained": 2}
    assert shown["retained_feed_ids"] == [str(managed.fid)]
    diff = await human(
        managed, "GET", "management/resume/diff", params={"preview_id": shown["preview_id"]}
    )
    assert diff.status_code == 200, diff.text
    page = diff.json()
    assert page["retained_feed_ids"] == [str(managed.fid)]
    items = page["items"]
    assert [item["op"] for item in items] == [
        "retain",
        *["retire"] * 3,
        "publish",
        *["restore"] * 2,
    ]
    assert items[0] == {"op": "retain", "feed_id": str(managed.fid), "retained": 2, "restore": 2}
    # Unchanged rows of the retained feed are in no other item.
    assert {item["memory_id"] for item in items[1:4]} == {
        str(scenario.rows["a2"].id),
        str(scenario.rows["b1"].id),
        str(scenario.note),
    }
    committed_payloads = {row[0]: row[3] for row in scenario.before[0]}
    assert items[5:] == [
        {
            "op": "restore",
            "feed_id": str(managed.fid),
            "external_id": "a2",
            "reason": "changed",
            "memory_ids": [str(scenario.rows["a2"].id)],
            "fields": committed_payloads["a2"],
        },
        {
            "op": "restore",
            "feed_id": str(managed.fid),
            "external_id": "a3",
            "reason": "missing",
            "memory_ids": [],
            "fields": committed_payloads["a3"],
        },
    ]
    assert items[5]["fields"]["title"] == "Public product a2"


async def test_unchanged_rows_stay_in_place_and_changed_ones_come_back(
    managed, scenario, monkeypatch
):
    await resumed(managed, managed.fid)
    # Before anything is indexed: the unchanged rows were never touched.
    async with managed.factory() as db:
        for name in ("a1", "a4"):
            old = scenario.rows[name]
            row = await db.get(Memory, old.id)
            assert (row.deleted_at, row.embedding_status) == (None, "success")
            assert (row.summary_embedding_id, row.version, row.updated_at) == (
                old.summary_embedding_id,
                old.version,
                old.updated_at,
            )
            for model in (MemoryRevision, SyncManualRetirement, DeferredPointDelete):
                assert (
                    await db.scalar(
                        select(func.count()).select_from(model).where(model.memory_id == old.id)
                    )
                    == 0
                )
        for mid in (scenario.rows["a2"].id, scenario.rows["a3"].id, scenario.note):
            assert (await db.get(Memory, mid)).deleted_at is not None
            assert await db.get(SyncManualRetirement, (managed.iid, mid)) is not None
    point_deletes = AsyncMock()
    monkeypatch.setattr(resource_indexer, "delete_points_from_qdrant", point_deletes)
    qdrant = await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert set(now) == {"a1", "a2", "a3", "a4", "b1"}
    for name in ("a1", "a4"):
        assert now[name].id == scenario.rows[name].id
    for name in ("a2", "a3", "b1"):
        assert now[name].id != scenario.rows[name].id
    for name in ("a2", "a3"):
        assert json.loads(now[name].content)["title"] == f"Public product {name}"
    assert "Fresh source" in now["b1"].content
    # Only the published rows are embedded; no kept row's point is written or deleted.
    written = [
        str(point.id) for call in qdrant.upsert.await_args_list for point in call.kwargs["points"]
    ]
    assert sorted(written) == sorted(str(now[name].point_id) for name in ("a2", "a3", "b1"))
    kept = [now[name] for name in ("a1", "a4")]
    deleted = {str(point) for call in point_deletes.await_args_list for point in call.args[0]}
    assert not deleted & {str(row.point_id) for row in kept}
    async with managed.factory() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(DeferredPointDelete)
                .where(DeferredPointDelete.memory_id.in_([row.id for row in kept]))
            )
            == 0
        )
        installation = await db.get(SyncInstallation, managed.iid)
        assert await sync_management.canonical_index_complete(db, installation)
        for feed_id in (managed.fid, managed.other):
            feed = await db.get(SyncFeed, feed_id)
            run = await db.scalar(
                select(SyncRun).where(
                    SyncRun.feed_id == feed_id,
                    SyncRun.state == "committed",
                    SyncRun.base_revision == feed.revision - 1,
                )
            )
            assert await index_status(db, run, feed) == "complete"
            assert run.generations[2] == installation.generation
            assert run.change_count == (2 if feed_id == managed.fid else 1)
    read = await human(managed, "GET", "records", params={"feed_id": str(managed.fid)})
    assert read.status_code == 200, read.text
    assert {item["external_id"] for item in read.json()["records"]} == {"a1", "a2", "a3", "a4"}


async def test_the_restore_is_a_committed_run_of_the_person_who_confirmed(managed, scenario):
    await resumed(managed, managed.fid)
    async with managed.factory() as db:
        added = (
            await db.scalars(
                select(SyncRun).where(
                    SyncRun.feed_id == managed.fid, SyncRun.id.not_in(scenario.before[1])
                )
            )
        ).all()
        assert len(added) == 1
        run = added[0]
        assert run.state == "committed" and run.expires_at > run.created_at
        assert [(item["external_id"], item["op"]) for item in run.diff] == [
            ("a2", "upsert"),
            ("a3", "upsert"),
        ]
        assert len((await db.get(SyncIndexOutbox, run.id)).event_ids) == 2
        audit = (
            await db.scalars(
                select(AuditLog).where(
                    AuditLog.action == "sync.run.committed",
                    AuditLog.user_id == managed.store.users["owner"],
                )
            )
        ).all()
        assert str(run.id) in json.dumps([entry.user_metadata for entry in audit], default=str)
    (entry,) = await resume_audits(managed)
    assert entry["retained_feed_ids"] == [str(managed.fid)]
    listed = await human(managed, "GET", f"runs/{run.id}/diff")
    assert listed.status_code == 200, listed.text


async def test_later_runs_and_a_later_stop_and_finalize_work_as_usual(
    managed, scenario, monkeypatch
):
    await resumed(managed, managed.fid)
    await apply_pending(managed, monkeypatch)
    await mint(managed)
    records = [product("a1", title="Read again")] + [product(n) for n in ("a2", "a3", "a4", "a5")]
    row = await committed(managed, records)
    # Compared with the last committed records: two changes, not five.
    assert row["changes"] == 2
    await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert set(now) == {"a1", "a2", "a3", "a4", "a5", "b1"}
    assert "Read again" in now["a1"].content and now["a4"].id == scenario.rows["a4"].id
    status = await service(managed, "GET", f"runs/{row['run_id']}")
    assert status.status_code == 200 and status.json()["index_status"] == "complete", status.text
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"


async def test_a_retained_feed_nobody_touched_is_left_exactly_as_it_was(managed, monkeypatch):
    rows = await published(managed, monkeypatch)
    before = await feed_state(managed, managed.fid)
    await pin(managed, [product("b1", title="Fresh source")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"] == {"retire": 1, "publish": 1, "restore": 0, "retained": 4}
    assert await feed_state(managed, managed.fid) == before
    await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert {name: now[name].id for name in before_names(before)} == {
        name: rows[name].id for name in before_names(before)
    }
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"
    # Retained once more, then deleted by an approved ordinary run.
    await pin(managed, [product("b1")])
    await resumed(managed, managed.fid)
    await apply_pending(managed, monkeypatch)
    await mint(managed)
    row = await staged(managed, [product(name) for name in ("a1", "a2", "a3")])
    body = {"diff_hash": row["diff_hash"]}
    approved = await human(managed, "POST", f"runs/{row['run_id']}/approvals", body=body)
    assert approved.status_code == 200, approved.text
    result = await service(
        managed,
        "POST",
        f"runs/{row['run_id']}/commit",
        body={**body, "approval_id": approved.json()["approval_id"]},
    )
    assert result.status_code == 200, result.text
    await apply_pending(managed, monkeypatch)
    assert set(await live_rows(managed)) == {"a1", "a2", "a3", "b1"}
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"


def before_names(state):
    return [row[0] for row in state[0]]


async def test_a_different_list_needs_a_new_preview(managed, scenario):
    first = (await preview(managed, managed.fid)).json()
    async with managed.factory() as db:
        first_source = (await db.get(SyncResumePreview, managed.iid)).source_hash
    await pin(managed, [product("a1")], feed_id=managed.fid)
    # The candidate of the retained feed changes nothing in the confirmed state.
    async with managed.factory() as db:
        assert (await db.get(SyncResumePreview, managed.iid)).source_hash == first_source
    # The route computes the hash again and compares it with the stored one.
    page = await human(
        managed, "GET", "management/resume/diff", params={"preview_id": first["preview_id"]}
    )
    assert page.status_code == 200, page.text
    second = await human(managed, "POST", "management/resume/preview")
    assert second.status_code == 200, second.text
    assert set(second.json()) == {"preview_id", "diff_hash", "totals", "expires_at"}
    async with managed.factory() as db:
        assert (await db.get(SyncResumePreview, managed.iid)).source_hash != first_source
    refused = await confirm(managed, first)
    assert refused.status_code == 409, refused.text
    named = await confirm(managed, second.json(), retained_feed_ids=[str(managed.fid)])
    assert named.status_code == 400, named.text
    mixed = await confirm(managed, {**second.json(), "diff_hash": first["diff_hash"]})
    assert mixed.status_code == 409, mixed.text
    assert await mode(managed) == "manual"
    assert await feed_state(managed, managed.fid) != scenario.before  # the pinned run only
    assert (await feed_state(managed, managed.fid))[0] == scenario.before[0]


@pytest.mark.parametrize("change", ["edited", "deleted", "config", "superseded", "switch"])
async def test_any_change_of_the_retained_feed_after_the_preview_refuses_it(
    managed, scenario, monkeypatch, change
):
    shown = (await preview(managed, managed.fid)).json()
    kept = scenario.rows["a1"].id
    if change == "edited":
        await edit(managed, kept, content=json.dumps({"title": "Edited late"}))
    elif change == "deleted":
        await forget(managed, kept)
    elif change == "superseded":
        await supersede(managed, scenario.rows["a4"], kept)
    elif change == "config":
        result = await human(
            managed,
            "PUT",
            f"feeds/{managed.fid}",
            body={"kind": "product", "config_hash": "a" * 64},
        )
        assert result.status_code == 200, result.text
    else:
        monkeypatch.setattr(
            sync_management.get_settings(), "sync_resume_retained_feeds_enabled", False
        )
    page = await human(
        managed, "GET", "management/resume/diff", params={"preview_id": shown["preview_id"]}
    )
    assert page.status_code == 409, page.text
    result = await confirm(managed, shown)
    assert result.status_code == 409, result.text
    assert await mode(managed) == "manual"


async def test_repeating_the_confirmation_returns_the_first_result(managed, scenario):
    shown = (await preview(managed, managed.fid)).json()
    operation = str(uuid4())
    first = await confirm(managed, shown, operation)
    after = await feed_state(managed, managed.fid)
    again = await confirm(managed, shown, operation)
    assert first.status_code == again.status_code == 200, first.text
    assert again.json() == first.json()
    assert first.json()["generation"] == 3
    assert await feed_state(managed, managed.fid) == after
    assert len(after[1]) == len(scenario.before[1]) + 1
    receipt = await human(
        managed,
        "POST",
        "management/resume/receipt",
        body={
            "operation_id": operation,
            "preview_id": shown["preview_id"],
            "diff_hash": shown["diff_hash"],
            "original_subject": managed.store.users["owner"],
        },
    )
    assert receipt.status_code == 200 and receipt.json()["result"] == "found", receipt.text


async def test_a_failure_after_the_restore_leaves_manual_mode_unchanged(
    managed, scenario, monkeypatch
):
    shown = (await preview(managed, managed.fid)).json()
    before = await live_rows(managed)
    other = await feed_state(managed, managed.other)
    original = sync_resume.restore_retained_feed

    async def advance_after_restore(*args, **kwargs):
        run = await original(*args, **kwargs)
        assert run is not None
        managed.store.clock.now += timedelta(minutes=15)
        return run

    monkeypatch.setattr(sync_resume, "restore_retained_feed", advance_after_restore)
    result = await confirm(managed, shown)
    assert result.status_code == 409, result.text
    after = await live_rows(managed)
    assert {name: (row.id, row.version, row.content) for name, row in after.items()} == {
        name: (row.id, row.version, row.content) for name, row in before.items()
    }
    assert await feed_state(managed, managed.fid) == scenario.before
    assert await feed_state(managed, managed.other) == other
    async with managed.factory() as db:
        assert (await db.get(SyncManagedTarget, managed.iid)).mode == "manual"
        assert (await db.get(SyncInstallation, managed.iid)).generation == 2
        for model in (MemoryRevision, SyncManualRetirement, DeferredPointDelete):
            assert (
                await db.scalar(
                    select(func.count())
                    .select_from(model)
                    .where(model.memory_id.in_([row.id for row in before.values()]))
                )
                == 0
            )
        candidate = await db.scalar(
            select(SyncResumeCandidate).where(SyncResumeCandidate.feed_id == managed.other)
        )
        assert candidate.active and candidate.records is not None


async def test_a_feed_is_never_left_out_by_accident(managed, monkeypatch):
    await published(managed, monkeypatch, names=("a1",))
    # Neither retained nor holding a candidate.
    assert (await preview(managed, managed.fid)).status_code == 409
    await pin(managed, [product("b1")])
    assert (await human(managed, "POST", "management/resume/preview")).status_code == 409
    for ids in ([uuid4()], [managed.fid, uuid4()], [managed.fid, managed.other]):
        result = await preview(managed, *ids)
        assert result.status_code == 409, result.text
        assert result.json() == {"error": "RES-002"}
    fid = str(managed.fid)
    for body in (
        {"retained_feed_ids": []},
        {"retained_feed_ids": None},
        {"retained_feed_ids": [fid, fid]},
        {"retained_feed_ids": [str(uuid4()) for _ in range(21)]},
        {"retained_feed_ids": ["one"]},
        {"retained": [fid]},
    ):
        result = await human(managed, "POST", "management/resume/preview", body=body)
        assert (result.status_code, result.json()) == (400, {"error": "invalid_request"})
    async with managed.factory() as db:
        assert await db.get(SyncResumePreview, managed.iid) is None
    assert (await preview(managed, managed.fid)).status_code == 200


async def raw_preview(subject, content, content_type="application/json"):
    from httpx import ASGITransport, AsyncClient

    async with AsyncClient(
        transport=ASGITransport(app=subject.store.app), base_url="https://test"
    ) as client:
        return await client.post(
            f"/api/v1/workspaces/{subject.store.wid}/sync-installations/{subject.iid}"
            "/management/resume/preview",
            content=content,
            headers={
                "Authorization": "Bearer " + subject.store.tokens["owner"],
                **({"Content-Type": content_type} if content_type else {}),
            },
        )


async def test_the_optional_body_is_bounded_and_strict(managed, monkeypatch):
    await published(managed, monkeypatch, names=("a1",))
    await pin(managed, [product("b1")])
    good = json.dumps({"retained_feed_ids": [str(managed.fid)]})
    assert (await raw_preview(managed, good)).status_code == 200
    repeated = good[:-1] + "," + good[1:]
    for content, content_type in (
        (good, "text/plain"),
        (good, None),
        (repeated, "application/json"),
        ("[]", "application/json"),
        ("null", "application/json"),
        ("{", "application/json"),
    ):
        result = await raw_preview(managed, content, content_type)
        assert (result.status_code, result.json()) == (400, {"error": "invalid_request"})
    result = await raw_preview(managed, " " * 9000)
    assert (result.status_code, result.json()) == (413, {"error": "request_too_large"})


async def test_while_the_switch_is_off_only_the_field_is_refused(managed, monkeypatch):
    """The route ignored its body before the feature; a client that sends one must
    not get a new error from a deployment that does not serve the field."""
    await published(managed, monkeypatch, names=("a1",))
    await pin(managed, [product("b1")])
    await pin(managed, [product("a1")], feed_id=managed.fid)
    monkeypatch.setattr(sync_management.get_settings(), "sync_resume_retained_feeds_enabled", False)
    json_type, form = "application/json", "application/x-www-form-urlencoded"
    fid = str(managed.fid)
    for content, content_type in (
        (b"", None),
        ("{}", json_type),
        ("{}", None),
        ("{}", "text/plain"),
        ("{}", form),
        ("a=b", form),
        ("retained_feed_ids=" + fid, form),
        ("null", json_type),
        ("[]", json_type),
        ('["retained_feed_ids"]', json_type),
        ('"retained_feed_ids"', json_type),
        ("{", json_type),
        (b"\xff\xfe\xff", json_type),
        ("[" * 8000, json_type),
        (" ", json_type),
        ("\n", json_type),
        (json.dumps({"operation_id": str(uuid4())}), json_type),
        (json.dumps({"padding": "x" * 9000}), json_type),
        (b"x" * 100_000, "application/octet-stream"),
        # Over the limit nothing is decoded, so the field is not seen either.
        (json.dumps({"retained_feed_ids": [fid], "padding": "x" * 9000}), json_type),
    ):
        result = await raw_preview(managed, content, content_type)
        assert result.status_code == 200, (content[:40], content_type, result.text)
        assert list(result.json()) == ["preview_id", "diff_hash", "totals", "expires_at"]
    async with managed.factory() as db:
        last = (await db.get(SyncResumePreview, managed.iid)).id
    for value in ([fid], [], None, "one"):
        for content_type in (json_type, "text/plain", None):
            result = await raw_preview(
                managed, json.dumps({"retained_feed_ids": value}), content_type
            )
            assert (result.status_code, result.json()) == (400, {"error": "invalid_request"})
    async with managed.factory() as db:
        assert (await db.get(SyncResumePreview, managed.iid)).id == last


@pytest.mark.parametrize(
    "prerequisite", ["mcp_public_endpoints_enabled", "sync_credentials_enabled"]
)
async def test_the_switch_alone_does_not_serve_the_field(
    managed, scenario, monkeypatch, prerequisite
):
    """The field is served exactly while discovery advertises the capability."""
    shown = (await preview(managed, managed.fid)).json()
    settings = sync_management.get_settings()
    monkeypatch.setattr(settings, prerequisite, False)
    assert settings.sync_resume_retained_feeds_enabled
    refused = await preview(managed, managed.fid)
    assert (refused.status_code, refused.json()) == (400, {"error": "invalid_request"})
    late = await confirm(managed, shown)
    assert late.status_code == 409, late.text
    assert await mode(managed) == "manual"
    # Nothing else was wrong with that preview.
    monkeypatch.setattr(settings, prerequisite, True)
    assert (await confirm(managed, shown)).status_code == 200


async def test_two_retained_feeds_with_the_same_external_ids_stay_apart(managed, monkeypatch):
    third = uuid4()
    result = await human(
        managed, "PUT", f"feeds/{third}", body={"kind": "product", "config_hash": "1" * 64}
    )
    assert result.status_code == 200, result.text
    retained = (managed.fid, third)
    for feed_id, title in zip(retained, ("First", "Third"), strict=True):
        await committed(
            managed,
            [product(name, title=f"{title} {name}") for name in ("x1", "x2")],
            feed_id=str(feed_id),
        )
    await committed(managed, [product("b1")], feed_id=str(managed.other))
    await apply_pending(managed, monkeypatch)
    await manual(managed)

    async def rows():
        async with managed.factory() as db:
            found = (
                await db.execute(
                    select(SyncRecord.feed_id, SyncRecord.external_id, Memory)
                    .join(Memory, Memory.resource_doc_id == SyncRecord.doc_id)
                    .where(
                        SyncRecord.resource_pk == pk(managed),
                        Memory.context_id == ctx(managed),
                        Memory.deleted_at.is_(None),
                    )
                )
            ).all()
            by_key = {(feed_id, name): row for feed_id, name, row in found}
            assert len(by_key) == len(found)
            return by_key

    before = await rows()
    assert len(before) == 5
    await edit(managed, before[managed.fid, "x1"].id, content=json.dumps({"title": "By hand"}))
    await forget(managed, before[third, "x2"].id)
    await pin(managed, [product("b1", title="Fresh source")])
    states = {feed_id: await feed_state(managed, feed_id) for feed_id in retained}

    shown = await preview(managed, *retained)
    assert shown.status_code == 200, shown.text
    shown = shown.json()
    assert shown["totals"] == {"retire": 2, "publish": 1, "restore": 2, "retained": 2}
    page = await human(
        managed, "GET", "management/resume/diff", params={"preview_id": shown["preview_id"]}
    )
    assert page.status_code == 200, page.text
    items = page.json()["items"]
    assert {
        item["feed_id"]: (item["retained"], item["restore"])
        for item in items
        if item["op"] == "retain"
    } == {str(feed_id): (1, 1) for feed_id in retained}
    assert {
        (item["feed_id"], item["external_id"], item["reason"], item["fields"]["title"])
        for item in items
        if item["op"] == "restore"
    } == {
        (str(managed.fid), "x1", "changed", "First x1"),
        (str(third), "x2", "missing", "Third x2"),
    }

    result = await confirm(managed, shown)
    assert result.status_code == 200, result.text
    async with managed.factory() as db:
        for feed_id, name in ((managed.fid, "x1"), (third, "x2")):
            (run,) = (
                await db.scalars(
                    select(SyncRun).where(
                        SyncRun.feed_id == feed_id, SyncRun.id.not_in(states[feed_id][1])
                    )
                )
            ).all()
            assert [item["external_id"] for item in run.diff] == [name]
            events = (await db.get(SyncIndexOutbox, run.id)).event_ids
            docs = (
                await db.scalars(select(ResourceEvent.doc_id).where(ResourceEvent.id.in_(events)))
            ).all()
            assert docs == [
                await db.scalar(
                    select(SyncRecord.doc_id).where(
                        SyncRecord.feed_id == feed_id, SyncRecord.external_id == name
                    )
                )
            ]
    (entry,) = await resume_audits(managed)
    assert entry["retained_feed_ids"] == sorted(str(feed_id) for feed_id in retained)

    await apply_pending(managed, monkeypatch)
    after = await rows()
    assert set(after) == set(before)
    for key in ((managed.fid, "x2"), (third, "x1")):
        assert after[key].id == before[key].id
    assert json.loads(after[managed.fid, "x1"].content)["title"] == "First x1"
    assert json.loads(after[third, "x2"].content)["title"] == "Third x2"
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"


async def test_without_the_field_the_answers_keep_their_shape(managed, monkeypatch):
    await published(managed, monkeypatch, names=("a1",))
    await pin(managed, [product("b1")])
    monkeypatch.setattr(sync_management.get_settings(), "sync_resume_retained_feeds_enabled", False)
    refused = await preview(managed, managed.fid)
    assert (refused.status_code, refused.json()) == (400, {"error": "invalid_request"})
    async with managed.factory() as db:
        assert await db.get(SyncResumePreview, managed.iid) is None
    await pin(managed, [product("a1")], feed_id=managed.fid)
    for enabled in (False, True):
        monkeypatch.setattr(
            sync_management.get_settings(), "sync_resume_retained_feeds_enabled", enabled
        )
        for content in (None, b"", "{}"):
            result = (
                await human(managed, "POST", "management/resume/preview")
                if content is None
                else await raw_preview(managed, content)
            )
            assert result.status_code == 200, result.text
            shown = result.json()
            assert list(shown) == ["preview_id", "diff_hash", "totals", "expires_at"]
            assert shown["totals"] == {"retire": 2, "publish": 2}
            page = await human(
                managed, "GET", "management/resume/diff", params={"preview_id": shown["preview_id"]}
            )
            assert list(page.json()) == [*shown, "items", "next_offset"]
            assert {item["op"] for item in page.json()["items"]} == {"retire", "publish"}
    # A full resume's audit row does not have the key at all.
    assert (await confirm(managed, shown)).status_code == 200
    (entry,) = await resume_audits(managed)
    assert "retained_feed_ids" not in entry


async def test_a_candidate_of_a_retained_feed_is_ignored_and_dropped(
    managed, scenario, monkeypatch
):
    await pin(managed, [product("a1", title="Never published")], feed_id=managed.fid)
    shown = await resumed(managed, managed.fid)
    assert shown["totals"]["publish"] == 1
    await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert set(now) == {"a1", "a2", "a3", "a4", "b1"}
    assert now["a1"].id == scenario.rows["a1"].id
    async with managed.factory() as db:
        left = (
            await db.scalars(
                select(SyncResumeCandidate).where(
                    SyncResumeCandidate.installation_id == managed.iid
                )
            )
        ).all()
        assert len(left) == 2
        assert not any(row.active or row.records is not None for row in left)


async def test_a_record_with_a_later_ordinary_event_is_published_again(managed, monkeypatch):
    """Its row still agrees with the record, but an ordinary run would refuse the
    document: its newest event is not the feed's."""
    rows = await published(managed, monkeypatch)
    async with managed.factory() as db:
        event = ResourceEvent(
            resource_pk=pk(managed),
            resource_id=managed.target["resource_id"],
            op="delete",
            doc_id=rows["a1"].resource_doc_id,
            version=7,
        )
        db.add(event)
        await db.flush()
        state = await db.scalar(select(IndexerState).where(IndexerState.context_id == ctx(managed)))
        state.last_offset = event.id
        await db.commit()
    await pin(managed, [product("b1")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"] == {"retire": 2, "publish": 1, "restore": 1, "retained": 3}
    await apply_pending(managed, monkeypatch)
    assert (await live_rows(managed))["a1"].resource_version == 8
    await mint(managed)
    records = [product("a1", title="Read again")] + [product(n) for n in ("a2", "a3", "a4")]
    assert (await committed(managed, records))["changes"] == 1
    await apply_pending(managed, monkeypatch)
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"


async def supersede(subject, source, target_id):
    async with subject.factory() as db:
        db.add(
            NeuralMemoryEdge(
                user_id=source.user_id,
                src_id=source.id,
                dst_id=target_id,
                workspace_id=subject.store.wid,
                context_id=ctx(subject),
                edge_type=EDGE_TYPE_SUPERSEDES,
                weight=1.0,
                origin=EDGE_ORIGIN_DECLARED,
            )
        )
        await db.commit()


async def test_a_row_hidden_by_a_supersedes_edge_is_published_again(managed, monkeypatch):
    """The edge would keep hiding the row from recall, and nobody can delete it
    in feed mode."""
    rows = await published(managed, monkeypatch)
    await supersede(managed, rows["a4"], rows["a1"].id)
    await pin(managed, [product("b1")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"] == {"retire": 2, "publish": 1, "restore": 1, "retained": 3}
    await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert now["a1"].id != rows["a1"].id and now["a4"].id == rows["a4"].id
    async with managed.factory() as db:
        assert (
            await db.scalar(
                select(func.count())
                .select_from(NeuralMemoryEdge)
                .where(NeuralMemoryEdge.context_id == ctx(managed))
            )
            == 0
        )


async def test_an_unversioned_field_does_not_count_as_an_edit(managed, monkeypatch):
    rows = await published(managed, monkeypatch)
    await edit(managed, rows["a1"].id, context={"meaning": "added by hand"})
    await pin(managed, [product("b1")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"]["retained"] == 4
    assert (await live_rows(managed))["a1"].id == rows["a1"].id


async def test_a_row_pinned_by_hand_is_restored(managed, monkeypatch):
    """A pin changes no version, and in ``feed`` mode nobody could remove it."""
    rows = await published(managed, monkeypatch)
    await edit(managed, rows["a1"].id, context=rows["a1"].context, delivery_mode="always")
    await pin(managed, [product("b1")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"]["retained"] == 3
    assert shown["totals"]["restore"] == 1
    await apply_pending(managed, monkeypatch)
    after = await live_rows(managed)
    assert after["a1"].id != rows["a1"].id
    assert after["a1"].delivery_mode == "on_recall"
    assert after["a2"].id == rows["a2"].id


async def test_a_deleted_record_of_a_retained_feed_stays_deleted(managed, monkeypatch):
    """``sync_records`` keeps deleted records without a payload: they are not
    restored, and a row a person left on such a document is retired."""
    await committed(managed, [product(f"a{n}") for n in range(1, 7)])
    await committed(managed, [product(f"a{n}") for n in range(1, 6)])
    await committed(managed, [product("b1")], feed_id=str(managed.other))
    await apply_pending(managed, monkeypatch)
    await manual(managed)
    async with managed.factory() as db:
        doc = await db.scalar(
            select(SyncRecord.doc_id).where(
                SyncRecord.feed_id == managed.fid, SyncRecord.payload.is_(None)
            )
        )
        context = await db.get(Context, ctx(managed))
        leftover = Memory(
            user_id=context.created_by,
            workspace_id=managed.store.wid,
            context_id=context.id,
            summary="Left on a deleted document",
            content="{}",
            type="note",
            client="pytest",
            details={"resource_id": managed.target["resource_id"], "doc_id": doc},
        )
        await MemoryRepository(db).create(leftover)
        await db.commit()
        leftover_id = leftover.id
    await pin(managed, [product("b1")])
    shown = await resumed(managed, managed.fid)
    assert shown["totals"] == {"retire": 2, "publish": 1, "restore": 0, "retained": 5}
    await apply_pending(managed, monkeypatch)
    now = await live_rows(managed)
    assert set(now) == {"a1", "a2", "a3", "a4", "a5", "b1"}
    async with managed.factory() as db:
        assert (await db.get(Memory, leftover_id)).deleted_at is not None
    await stop(managed)
    assert (await finalize(managed))["mode"] == "manual"


async def test_limits_count_the_restored_records(managed, scenario, monkeypatch):
    for name in ("a1", "a2", "a4"):
        await forget(managed, scenario.rows[name].id)
    # Two live rows; four restored records and one candidate record.
    monkeypatch.setattr(sync_resume, "MAX_RECORDS", 5)
    assert (await preview(managed, managed.fid)).json()["totals"]["restore"] == 4
    monkeypatch.setattr(sync_resume, "MAX_RECORDS", 4)
    assert (await preview(managed, managed.fid)).status_code == 409
    monkeypatch.setattr(sync_resume, "MAX_RECORDS", 5)
    monkeypatch.setattr(sync_resume, "MAX_RETAINED_RECORDS", 3)
    assert (await preview(managed, managed.fid)).status_code == 409
    monkeypatch.setattr(sync_resume, "MAX_RETAINED_RECORDS", 4)
    assert (await preview(managed, managed.fid)).status_code == 200
    async with managed.factory() as db:
        candidate = await db.scalar(
            select(SyncResumeCandidate).where(SyncResumeCandidate.feed_id == managed.other)
        )
        payloads = [row[3] for row in scenario.before[0]]
    size = candidate.byte_count + sum(
        len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode())
        for item in payloads
    )
    monkeypatch.setattr(sync_resume, "MAX_RESUME_BYTES", size)
    assert (await preview(managed, managed.fid)).status_code == 200
    monkeypatch.setattr(sync_resume, "MAX_RESUME_BYTES", size - 1)
    assert (await preview(managed, managed.fid)).status_code == 409


async def test_an_editor_can_resume_with_a_retained_feed_and_a_viewer_cannot(managed, scenario):
    path = (
        f"/api/v1/workspaces/{managed.store.wid}/sync-installations/{managed.iid}"
        "/management/resume/preview"
    )
    body = {"retained_feed_ids": [str(managed.fid)]}
    for role, status in (("member", 200), ("viewer", 404), ("outsider", 404)):
        result = await request(managed, "POST", path, token=managed.store.tokens[role], body=body)
        assert result.status_code == status, (role, result.text)
