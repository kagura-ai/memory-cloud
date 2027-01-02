"""``GET /api/v1/memory/list?tag_groups=`` on Postgres: OR inside a group, AND between groups.

The whole app over HTTP on the test's own session. ``tag_groups`` is one more
predicate of the list, so the rows, ``total``, the order, the pages and
``has_more`` all describe the same set.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest

from models.memory import TURN_SOURCE, Memory
from tests._tag_group_cases import CASES, EQUIVALENT, ROWS
from tests.integration.test_3022_never_delivered_db import (  # noqa: F401
    _client,
    _context,
    _delete_committed_rows,
    _principal,
    _row,
    _user,
    _workspace,
)
from tests.integration.test_3376_rest_memory_list_db import T0, T1, URL, _get, _ids, _scope, _walk

pytestmark = pytest.mark.asyncio(loop_scope="session")

A_B = json.dumps([["A"], ["B"]])
COMPLEX = json.dumps([["A", "B"], ["C", "D"]])


async def _seed(db, owner: str, ws: UUID, ctx: UUID) -> dict[UUID, str]:
    return {
        await _row(db, owner, ws, ctx, tags=tags, created_at=T0): label
        for label, tags in ROWS.items()
    }


async def _refused(client, message: str, params: Any) -> None:
    r = await client.get(URL, params=params)
    assert r.status_code == 422, r.text
    body = r.json()
    assert body["error"] == "VAL-001"
    assert body["message"] == message
    assert body["details"]["field"] == "tag_groups"


# --------------------------------------------------------------- the selection


@pytest.mark.parametrize("with_context", [True, False])
async def test_the_shared_cases(db_session, with_context):
    db = db_session
    owner, ws, ctx = await _scope(db)
    labels = await _seed(db, owner, ws, ctx)
    await db.commit()
    params = {"context_id": str(ctx)} if with_context else {}

    async with _client(db, _principal(owner)) as c:
        for case, (groups, expected) in CASES.items():
            body = await _get(c, tag_groups=json.dumps(groups), **params)
            assert sorted(labels[i] for i in _ids(body)) == sorted(expected), case
            assert (body["total"], body["has_more"]) == (len(expected), False), case
        for case, (tags, match) in EQUIVALENT.items():
            old = await _get(c, tags=tags, tags_match=match, **params)
            new = await _get(c, tag_groups=json.dumps(CASES[case][0]), **params)
            assert old == new, case
        assert (await _get(c, **params))["total"] == len(ROWS)


async def test_two_memories_never_satisfy_the_groups_together(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    await _row(db, owner, ws, ctx, tags=["A"])
    await _row(db, owner, ws, ctx, tags=["B"])
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        body = await _get(c, context_id=str(ctx), tag_groups=A_B)
    assert body == {"memories": [], "total": 0, "has_more": False}


async def test_any_character_of_a_tag_survives_the_query(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    tags = ["a,b", 'q"uote', "it's", "a&b=c", "#1", "50%", "a+b", "あ", "back\\slash", "x" * 100]
    rows = {tag: await _row(db, owner, ws, ctx, tags=[tag]) for tag in tags}
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        for tag, row in rows.items():
            for ascii_only in (True, False):
                value = json.dumps([[tag]], ensure_ascii=ascii_only)
                assert _ids(await _get(c, tag_groups=value)) == [row], tag
        assert (await _get(c, tag_groups=json.dumps([tags])))["total"] == len(tags)


# ------------------------------------------------------------------- the pages


@pytest.mark.parametrize("with_context", [True, False])
@pytest.mark.parametrize("order", [{}, {"direction": "asc"}, {"order_by": "event_start"}])
async def test_the_pages_hold_every_match_once(db_session, with_context, order):
    db = db_session
    owner, ws, ctx = await _scope(db)
    # Matches and others in turn, most of them created at one instant.
    wanted = []
    for i, tags in enumerate(
        [["A", "C"], ["A", "B"], ["A", "B", "C", "D"], ["C", "D"], ["D", "B"]] * 3
    ):
        at = T1 if i == 7 else T0
        row = await _row(db, owner, ws, ctx, tags=tags, created_at=at)
        if i % 5 in (0, 2, 4):
            wanted.append((at, row))
    await db.commit()
    params = {"context_id": str(ctx)} if with_context else {}
    newest_first = [row for _at, row in sorted(wanted, reverse=True)]

    async with _client(db, _principal(owner)) as c:
        for limit in (1, 2, 9, 500):
            seen = await _walk(c, limit, tag_groups=COMPLEX, **order, **params)
            assert len(seen) == len(set(seen)) == 9
            if "order_by" in order:
                # No event date on any row: the id alone orders them.
                assert seen == sorted((row for _at, row in wanted), reverse=True)
            else:
                assert seen == (newest_first[::-1] if order else newest_first)
        past = await _get(c, tag_groups=COMPLEX, offset=9, **params)
    assert past == {"memories": [], "total": 9, "has_more": False}


async def test_a_page_of_other_groups_describes_the_other_set(db_session):
    """An offset carries no condition: each request answers for its own groups."""
    db = db_session
    owner, ws, ctx = await _scope(db)
    for i in range(4):
        await _row(db, owner, ws, ctx, tags=["A"], created_at=T0 + timedelta(minutes=i))
    only_b = await _row(db, owner, ws, ctx, tags=["B"], created_at=T0)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        first = await _get(c, tag_groups='[["A"]]', limit=2)
        assert (first["total"], first["has_more"]) == (4, True)
        changed = await _get(c, tag_groups='[["B"]]', limit=2, offset=2)
        assert changed == {"memories": [], "total": 1, "has_more": False}
        assert _ids(await _get(c, tag_groups='[["B"]]', limit=2)) == [only_b]


# --------------------------------------------------- beside the other conditions


async def test_it_joins_every_other_filter(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    other = await _context(db, ws, owner, private=False)
    known = "msrc_" + "A" * 22
    match: dict[str, Any] = {
        "tags": ["A", "C"],
        "created_at": T1,
        "summary": "alpha",
        "source_ref": known,
        "type": "note",
        "details": {"event_start": "2024-03-07"},
    }
    wanted = await _row(db, owner, ws, ctx, **match)
    for change in (
        {"tags": ["A", "B"]},
        {"created_at": T0},
        {"summary": "beta"},
        {"source_ref": None},
        {"type": "task"},
        {"details": {"event_start": "2024-04-07"}},
    ):
        await _row(db, owner, ws, ctx, **{**match, **change})
    await _row(db, owner, ws, other, **match)
    await db.commit()
    given = {
        "context_id": str(ctx),
        "tag_groups": COMPLEX,
        "created_after": T1.isoformat(),
        "q": "ALPHA",
        "source_ref": known,
        "type": "note",
        "event_before": "2024-04-01",
    }

    async with _client(db, _principal(owner)) as c:
        body = await _get(c, **given)
        assert (_ids(body), body["total"]) == ([wanted], 1)
        # Each condition is needed: without any one of them another row appears.
        for name in given:
            fewer = {k: v for k, v in given.items() if k != name}
            assert (await _get(c, **fewer))["total"] == 2, name


async def test_rows_outside_the_callers_rights_are_in_neither_rows_nor_total(db_session):
    db = db_session
    member = await _user(db, "tgm")
    owner, ws, shared = await _scope(db, member)
    private = await _context(db, ws, owner, private=True)
    _stranger, other_ws, other_ctx = await _scope(db)
    tags = ["A", "B"]
    own = await _row(db, owner, ws, shared, tags=tags)
    theirs = await _row(db, member, ws, shared, tags=tags)
    secret = await _row(db, owner, ws, private, tags=tags)
    await _row(db, member, ws, private, tags=tags)
    await _row(db, owner, ws, shared, tags=tags, deleted_at=T1)
    await _row(db, owner, ws, shared, tags=tags, source=TURN_SOURCE)
    # The caller's id on a row of a workspace it is no member of.
    await _row(db, owner, other_ws, other_ctx, tags=tags)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        for params, expected in (
            ({"context_id": str(shared)}, {own, theirs}),
            ({"context_id": str(private)}, {secret}),
            ({}, {own, secret}),
        ):
            body = await _get(c, tag_groups=A_B, **params)
            assert set(_ids(body)) == expected, params
            assert body["total"] == len(expected), params
    binding = AsyncMock(return_value=Memory.user_id != member)
    with patch("api.routes.memory.binding_memory_sql_predicate", binding):
        async with _client(db, _principal(owner)) as c:
            body = await _get(c, context_id=str(shared), tag_groups=A_B)
    assert (_ids(body), body["total"]) == ([own], 1)


# ----------------------------------------------------------------- the refusals


async def test_an_unreadable_context_is_404_before_the_value_is_read(db_session):
    db = db_session
    member = await _user(db, "tgm")
    _owner, _ws, ctx = await _scope(db, member, private=True)
    await db.commit()

    async with _client(db, _principal(member)) as c:
        bodies = []
        for more in (
            {},
            {"tag_groups": A_B},
            {"tag_groups": "["},
            {"tag_groups": A_B, "tags": "A"},
        ):
            r = await c.get(URL, params={"context_id": str(ctx), **more})
            assert r.status_code == 404, r.text
            bodies.append(r.json())
    assert all(body == bodies[0] for body in bodies)


@pytest.mark.parametrize("with_context", [True, False])
async def test_a_bad_value_is_422_and_never_an_unfiltered_list(db_session, with_context):
    db = db_session
    owner, ws, ctx = await _scope(db)
    await _row(db, owner, ws, ctx, tags=["A"])
    await db.commit()
    base = [("context_id", str(ctx))] if with_context else []
    not_json = "tag_groups must be a JSON array of arrays of tags"
    not_groups = "tag_groups must be a non-empty array of arrays of tags"

    async with _client(db, _principal(owner)) as c:
        for value, message in (
            ("", not_json),
            ("A", not_json),
            ('[["A"]', not_json),
            ("null", not_groups),
            ("[]", not_groups),
            ('"A"', not_groups),
            ("[[]]", "tag_groups[0] must be a non-empty array of tags"),
            ('["A"]', "tag_groups[0] must be a non-empty array of tags"),
            ('[[["A"]]]', "tag_groups[0][0] must be a string that is not blank"),
            ('[["A"],[" "]]', "tag_groups[1][0] must be a string that is not blank"),
            ('[["A",1]]', "tag_groups[0][1] must be a string that is not blank"),
            ('[["\\u0000A"]]', "tag_groups[0][0] contains characters that cannot be stored"),
            (json.dumps([["A"]] * 11), "tag_groups holds 11 groups; the limit is 10"),
            (json.dumps([["A"] * 51]), "tag_groups holds 51 tags; the limit is 50"),
            (json.dumps([["x" * 101]]), "tag_groups[0][0] has 101 characters; the limit is 100"),
            (
                json.dumps([["あ" * 100] * 50], ensure_ascii=False),
                "tag_groups is over 16000 characters URL-encoded",
            ),
        ):
            await _refused(c, message, [*base, ("tag_groups", value)])
        for twice in (A_B, "["):
            await _refused(
                c,
                "tag_groups must be given once",
                [*base, ("tag_groups", A_B), ("tag_groups", twice)],
            )
        # At the limits it is an ordinary request.
        for groups in ([["A"]] * 10, [["A"] * 50], [["A", "x" * 100]]):
            assert (await _get(c, tag_groups=json.dumps(groups)))["total"] == 1


async def test_not_beside_the_flat_parameters_the_caller_sent(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    await _row(db, owner, ws, ctx, tags=["A", "B"])
    await db.commit()
    message = "tag_groups cannot be combined with tags, tags_match or tags_normalize"

    async with _client(db, _principal(owner)) as c:
        for flat in (
            {"tags": "A"},
            {"tags": ""},
            {"tags_match": "any"},  # the default, but sent
            {"tags_match": "all"},
            {"tags_normalize": "true"},
        ):
            await _refused(c, message, {"tag_groups": A_B, **flat})
        # The server's own default of tags_match is not the caller's.
        assert (await _get(c, tag_groups=A_B))["total"] == 1


async def test_the_old_parameters_answer_as_before(db_session):
    db = db_session
    owner, ws, ctx = await _scope(db)
    labels = await _seed(db, owner, ws, ctx)
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        for params, expected in (
            ({"tags": ["A", "B"]}, CASES["A or B"][1]),
            (
                {"tags": [" A ", "", "x" * 65], "tags_match": "all"},
                {"A", "AB", "AC", "ACD", "ABCD"},
            ),
            ({"tags": ""}, set(ROWS)),
            ({"tags_match": "all"}, set(ROWS)),
            # Not a parameter of this route: ignored, like any unknown name.
            ({"_tag_groups": A_B}, set(ROWS)),
        ):
            body = await _get(c, **params)
            assert sorted(labels[i] for i in _ids(body)) == sorted(expected), params
            assert body["total"] == len(expected), params
