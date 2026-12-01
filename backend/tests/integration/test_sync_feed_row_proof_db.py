"""#3069: a run's search state keeps the feed proof per record between reads.

Real PostgreSQL: the feed commit, the indexer run and both run reads (the
member's activity read and the worker's run status) are the real code. Two
instruments: ``reads`` records every statement of ``sync_feed_row_proof``
(``"versions"``, ``"all"`` or the tuple of proved record ids) and
``statements`` the SQL text, where ``pg_input_is_valid`` marks a content
comparison. Rows a test adds directly are deleted again by their ids.
"""

import dataclasses
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from cachetools import TTLCache
from sqlalchemy import Uuid, event, insert, literal, select, text

from models.memory import Memory
from models.sync_feed import SyncRecord
from models.sync_installation import SyncInstallation
from services import sync_feed_row_proof, sync_management
from tests.integration import sync_feed_fixtures as fixtures
from tests.integration.sync_feed_fixtures import committed, human, product, service, staged
from tests.integration.test_sync_activity_db import activity  # noqa: F401  (fixture)
from tests.integration.test_sync_index_lock_busy_db import _run, indexing  # noqa: F401
from tests.integration.test_sync_management_db import (  # noqa: F401  (fixture)
    apply_pending,
    managed,
    manual,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")
store, worker, feeds = fixtures.store, fixtures.worker, fixtures.feeds


@pytest_asyncio.fixture(loop_scope="session")
async def rows(activity, indexing):  # noqa: F811
    """The feed, the vector doubles, and the extra memory rows to delete after."""
    sync_feed_row_proof.forget()
    activity.extra_memories = []
    yield activity
    sync_feed_row_proof.forget()
    if activity.extra_memories:
        async with activity.factory() as db:
            await db.execute(
                text("DELETE FROM memories WHERE id = ANY(:ids)"),
                {"ids": activity.extra_memories},
            )
            await db.commit()


class _Reads(list):
    """The statements of ``sync_feed_row_proof`` and hooks around a proof."""

    def __init__(self) -> None:
        super().__init__()
        self.hooks: dict = {}


@pytest.fixture
def reads(monkeypatch):
    log = _Reads()
    original = sync_feed_row_proof._read
    hooks = log.hooks

    async def spy(db, installation, feed_id, prove, *, prove_all=False):
        kind = "all" if prove_all else ("versions" if prove is None else tuple(prove))
        log.append(kind)
        if kind != "versions" and "before" in hooks:
            await hooks.pop("before")()
        result = await original(db, installation, feed_id, prove, prove_all=prove_all)
        if kind != "versions" and "after" in hooks:
            await hooks.pop("after")()
        return result

    monkeypatch.setattr(sync_feed_row_proof, "_read", spy)
    return log


@pytest.fixture
def statements(rows):
    seen: list[str] = []
    engine = rows.factory.kw["bind"]

    def listen(_conn, _cursor, statement, *_args):
        seen.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", listen)
    yield seen
    event.remove(engine.sync_engine, "before_cursor_execute", listen)


async def _member(feeds, run_id: str) -> dict:
    result = await human(feeds, "GET", f"activity/runs/{run_id}")
    assert result.status_code == 200, result.text
    return result.json()["search"]


async def _worker(feeds, run_id: str) -> str:
    result = await service(feeds, "GET", f"runs/{run_id}")
    assert result.status_code == 200, result.text
    return result.json()["index_status"]


async def _sql(feeds, statement: str, **params) -> None:
    async with feeds.factory() as db:
        await db.execute(text(statement), params)
        await db.commit()


async def _record(feeds, external_id: str) -> tuple[UUID, UUID | None]:
    """A record's id and its live memory row's id."""
    async with feeds.factory() as db:
        record = await db.scalar(
            select(SyncRecord).where(
                SyncRecord.feed_id == feeds.fid, SyncRecord.external_id == external_id
            )
        )
        memory = await db.scalar(
            select(Memory.id).where(
                Memory.context_id == UUID(feeds.target["context_id"]),
                Memory.resource_doc_id == record.doc_id,
                Memory.deleted_at.is_(None),
            )
        )
        return record.id, memory


async def _copy(feeds, memory_id: UUID) -> UUID:
    """A second live row of the same document, committed; deleted at teardown."""
    new_id = uuid4()
    table = Memory.__table__
    columns = [c for c in table.columns if c.computed is None and c.name != "id"]
    async with feeds.factory() as db:
        await db.execute(
            insert(table).from_select(
                ["id", *(c.name for c in columns)],
                select(literal(new_id, Uuid()), *columns).where(table.c.id == memory_id),
            )
        )
        await db.commit()
    feeds.extra_memories.append(new_id)
    return new_id


async def _canonical(feeds) -> bool:
    async with feeds.factory() as db:
        installation = await db.get(SyncInstallation, feeds.iid)
        return await sync_management.canonical_index_complete(db, installation, feed_id=feeds.fid)


async def _indexed(feeds, records) -> dict:
    row = await committed(feeds, records)
    await _run(feeds)
    return row


def _contents(statements: list[str]) -> int:
    return sum("pg_input_is_valid" in statement for statement in statements)


async def test_a_repeated_read_reuses_the_proof(rows, reads, statements):
    row = await _indexed(rows, [product("one"), product("two")])

    assert await _member(rows, row["run_id"]) == {"state": "complete", "reason": None}
    assert reads == ["versions", "all"]
    reads.clear()
    statements.clear()

    assert await _member(rows, row["run_id"]) == {"state": "complete", "reason": None}
    assert reads == ["versions"]
    assert _contents(statements) == 0
    # The worker's run status reads the same kept result.
    assert await _worker(rows, row["run_id"]) == "complete"
    assert reads == ["versions", "versions"]
    assert _contents(statements) == 0


CHANGES = {
    "content": 'UPDATE memories SET content = \'{"title": "edited"}\' WHERE id = :m',
    "embedding": "UPDATE memories SET embedding_status = 'failed' WHERE id = :m",
    "version": "UPDATE memories SET version = 2 WHERE id = :m",
    "resource_version": (
        "UPDATE memories SET details = jsonb_set(details::jsonb, '{version}', '99')::json"
        " WHERE id = :m"
    ),
    "author": "UPDATE memories SET user_id = 'someone-else' WHERE id = :m",
    "source": "UPDATE memories SET source = 'manual' WHERE id = :m",
    "soft_delete": "UPDATE memories SET deleted_at = now() WHERE id = :m",
    "hard_delete": "DELETE FROM memories WHERE id = :m",
    "payload": "UPDATE sync_records SET payload = payload || '{\"extra\": 1}' WHERE id = :r",
}


@pytest.mark.parametrize("change", [*CHANGES, "duplicate"])
async def test_a_changed_row_is_seen_and_matches_the_full_proof(rows, reads, change):
    row = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    record, memory = await _record(rows, "one")
    if change == "duplicate":
        await _copy(rows, memory)
    else:
        await _sql(rows, CHANGES[change], m=memory, r=record)
    reads.clear()

    assert await _member(rows, row["run_id"]) == {"state": "failed", "reason": "index_not_current"}
    assert reads == ["versions", (record,)]
    assert await _canonical(rows) is False
    # The failure is kept for the unchanged rows too.
    reads.clear()
    assert await _worker(rows, row["run_id"]) == "failed"
    assert reads == ["versions"]


async def test_a_repair_turns_the_run_complete_with_one_record_proved(rows, reads):
    row = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    record, memory = await _record(rows, "one")
    async with rows.factory() as db:
        content = await db.scalar(select(Memory.content).where(Memory.id == memory))
    await _sql(rows, CHANGES["content"], m=memory)
    assert (await _member(rows, row["run_id"]))["state"] == "failed"

    await _sql(rows, "UPDATE memories SET content = :c WHERE id = :m", c=content, m=memory)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,)]
    assert await _canonical(rows) is True
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions"]


async def test_an_unrelated_write_proves_only_its_record(rows, reads):
    row = await _indexed(rows, [product("one"), product("two"), product("three")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    record, memory = await _record(rows, "two")
    await _sql(rows, "UPDATE memories SET access_count = access_count + 1 WHERE id = :m", m=memory)
    reads.clear()

    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,)]
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions"]


async def test_a_deleted_record_with_a_live_row_again_fails(rows, reads):
    await _indexed(rows, [product("one"), product("two")])
    record, _memory = await _record(rows, "two")
    row = await staged(rows, [product("one")])
    approval = await human(
        rows, "POST", f"runs/{row['run_id']}/approvals", body={"diff_hash": row["diff_hash"]}
    )
    assert approval.status_code == 200, approval.text
    result = await service(
        rows,
        "POST",
        f"runs/{row['run_id']}/commit",
        body={"diff_hash": row["diff_hash"], "approval_id": approval.json()["approval_id"]},
    )
    assert result.status_code == 200, result.text
    await _run(rows)
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    _same, live = await _record(rows, "two")
    assert live is None

    # A live row for the deleted record's document.
    _one, kept = await _record(rows, "one")
    copy = await _copy(rows, kept)
    async with rows.factory() as db:
        doc_id = await db.scalar(select(SyncRecord.doc_id).where(SyncRecord.id == record))
    await _sql(
        rows,
        "UPDATE memories SET details = jsonb_set(details::jsonb, '{doc_id}', to_jsonb("
        "CAST(:d AS text)))::json WHERE id = :m",
        d=doc_id,
        m=copy,
    )
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "failed"
    assert reads == ["versions", (record,)]
    assert await _canonical(rows) is False


async def test_the_next_commit_proves_what_it_changed(rows, reads):
    first = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, first["run_id"]))["state"] == "complete"
    second = await committed(rows, [product("one"), product("two", title="Changed")])
    reads.clear()
    assert (await _member(rows, first["run_id"]))["state"] == "superseded"
    assert (await _member(rows, second["run_id"]))["state"] == "pending"
    assert reads == []

    await _run(rows)
    record, _memory = await _record(rows, "two")
    assert (await _member(rows, second["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,)]


async def test_an_unchanged_run_keeps_its_answer(rows, reads):
    records = [product("one"), product("two")]
    await _indexed(rows, records)
    row = await committed(rows, records)
    assert (await _member(rows, row["run_id"]))["state"] == "unchanged"
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "unchanged"
    assert reads == ["versions"]


async def test_a_changed_context_creator_proves_the_whole_feed(rows, reads):
    row = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    context = rows.target["context_id"]
    async with rows.factory() as db:
        creator = await db.scalar(
            text("SELECT created_by FROM contexts WHERE id = :c"), {"c": context}
        )
    try:
        await _sql(rows, "UPDATE contexts SET created_by = 'someone-else' WHERE id = :c", c=context)
        reads.clear()
        assert (await _member(rows, row["run_id"]))["state"] == "failed"
        assert reads == ["versions", "all"]
    finally:
        await _sql(rows, "UPDATE contexts SET created_by = :u WHERE id = :c", u=creator, c=context)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]


async def test_a_context_without_creator_reads_failed_and_holds_nothing(rows, reads):
    """``contexts.created_by`` is nullable: without a creator no indexed row
    has its author, so the read answers what the proof answers (failed) and
    keeps nothing, whether the creator is gone before the read or goes while
    the whole feed is proved."""
    row = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    context = rows.target["context_id"]
    async with rows.factory() as db:
        creator = await db.scalar(
            text("SELECT created_by FROM contexts WHERE id = :c"), {"c": context}
        )
    no_creator = "UPDATE contexts SET created_by = NULL WHERE id = :c"
    try:
        await _sql(rows, no_creator, c=context)
        reads.clear()
        assert (await _member(rows, row["run_id"]))["state"] == "failed"
        assert reads == ["versions"]
        assert await _canonical(rows) is False
        assert rows.fid not in sync_feed_row_proof._held

        # The statement itself counts every record with a row as failing.
        async with rows.factory() as db:
            installation = await db.get(SyncInstallation, rows.iid)
            read = await sync_feed_row_proof._read(db, installation, rows.fid, None, prove_all=True)
        assert read.creator is None
        assert read.failing == set(read.versions)

        # The creator goes between the version read and the whole-feed proof.
        await _sql(rows, "UPDATE contexts SET created_by = :u WHERE id = :c", u=creator, c=context)
        sync_feed_row_proof.forget()

        async def drop_creator():
            await _sql(rows, no_creator, c=context)

        reads.hooks["before"] = drop_creator
        reads.clear()
        assert (await _member(rows, row["run_id"]))["state"] == "failed"
        assert reads == ["versions", "all"]
        assert rows.fid not in sync_feed_row_proof._held
    finally:
        await _sql(rows, "UPDATE contexts SET created_by = :u WHERE id = :c", u=creator, c=context)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]


async def test_a_row_that_comes_and_goes_around_a_proof_is_not_carried(rows, reads):
    """The versions and the verdicts come from one statement: a row that
    exists only while the proof runs is part of the state the verdict is held
    for, so the next read sees it gone and proves its record again."""
    row = await _indexed(rows, [product("one"), product("two")])
    record, memory = await _record(rows, "one")
    # Missing row: the record cannot be complete ...
    await _sql(rows, "UPDATE memories SET deleted_at = now() WHERE id = :m", m=memory)
    transient: list[UUID] = []

    async def appear():
        await _sql(rows, "UPDATE memories SET deleted_at = NULL WHERE id = :m", m=memory)

    async def vanish():
        await _sql(rows, "UPDATE memories SET deleted_at = now() WHERE id = :m", m=memory)

    # ... except while the proof statement runs.
    reads.hooks.update(before=appear, after=vanish)
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "failed"
    assert reads == ["versions", (record,)]

    # The mirror: a duplicate that exists only during the proof.
    await _sql(rows, "UPDATE memories SET deleted_at = NULL WHERE id = :m", m=memory)

    async def duplicate():
        transient.append(await _copy(rows, memory))

    async def drop():
        await _sql(rows, "DELETE FROM memories WHERE id = :m", m=transient[0])

    reads.hooks.update(before=duplicate, after=drop)
    assert (await _member(rows, row["run_id"]))["state"] == "failed"
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,)]


async def test_a_record_moving_outside_the_restricted_list_proves_the_whole_feed(rows, reads):
    row = await _indexed(rows, [product("one"), product("two")])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    record, memory = await _record(rows, "one")
    _other, other = await _record(rows, "two")
    bump = "UPDATE memories SET access_count = access_count + 1 WHERE id = :m"
    await _sql(rows, bump, m=memory)

    async def move_other():
        await _sql(rows, bump, m=other)

    reads.hooks["before"] = move_other
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,), "all"]


async def test_finalize_proves_every_row_without_the_kept_result(managed, monkeypatch):  # noqa: F811
    sync_feed_row_proof.forget()
    row = await committed(managed, [product()])
    await apply_pending(managed, monkeypatch)
    assert await _worker(managed, row["run_id"]) == "complete"
    assert managed.fid in sync_feed_row_proof._held

    async def refused(*_args, **_kwargs):
        raise AssertionError("finalize must not use the kept result")

    calls: list = []
    original = sync_management.canonical_index_complete

    async def counted(db, installation, *, feed_id=None):
        calls.append(feed_id)
        return await original(db, installation, feed_id=feed_id)

    monkeypatch.setattr(sync_feed_row_proof, "feed_rows_current", refused)
    monkeypatch.setattr(sync_management, "canonical_index_complete", counted)
    try:
        assert (await manual(managed))["mode"] == "manual"
    finally:
        sync_feed_row_proof.forget()
    assert calls == [managed.fid, None]


async def test_bounds_send_the_read_to_a_full_proof(rows, reads, monkeypatch):
    row = await _indexed(rows, [product("one"), product("two")])
    record, memory = await _record(rows, "one")
    bump = "UPDATE memories SET access_count = access_count + 1 WHERE id = :m"
    now = [1000.0]
    monkeypatch.setattr(sync_feed_row_proof, "_clock", lambda: now[0])
    assert (await _member(rows, row["run_id"]))["state"] == "complete"

    # A restricted proof keeps the age of the last full one.
    now[0] += 10
    await _sql(rows, bump, m=memory)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", (record,)]
    assert sync_feed_row_proof._held[rows.fid].proved_at == 1000.0
    now[0] = 1000.0 + sync_feed_row_proof.MAX_AGE_SECONDS
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]

    # A transaction horizon behind the held one (the database went back).
    held = sync_feed_row_proof._held[rows.fid]
    sync_feed_row_proof._held[rows.fid] = dataclasses.replace(held, xmax=held.xmax + 10**9)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]

    # Another server start.
    held = sync_feed_row_proof._held[rows.fid]
    scope = (*held.scope[:4], None)
    sync_feed_row_proof._held[rows.fid] = dataclasses.replace(held, scope=scope)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]

    # The counter far past the last full proof.
    held = sync_feed_row_proof._held[rows.fid]
    proved_xmax = held.xmax - sync_feed_row_proof.XID_HORIZON
    sync_feed_row_proof._held[rows.fid] = dataclasses.replace(held, proved_xmax=proved_xmax)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]

    # More moved records than a restricted proof takes.
    monkeypatch.setattr(sync_feed_row_proof, "RESTRICTED_PROOF_MAX", 0)
    await _sql(rows, bump, m=memory)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all"]

    # A feed larger than the whole cache is proved on every read.
    small = TTLCache(maxsize=1, ttl=60, getsizeof=sync_feed_row_proof._size)
    monkeypatch.setattr(sync_feed_row_proof, "_held", small)
    reads.clear()
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert (await _member(rows, row["run_id"]))["state"] == "complete"
    assert reads == ["versions", "all", "versions", "all"]
    assert rows.fid not in small
