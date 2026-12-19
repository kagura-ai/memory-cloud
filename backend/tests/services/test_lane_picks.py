"""#3245: ``services.lane_picks`` without a database.

The binding rule, the Sleep-managed predicate, the pick guard's conditions
and the structural pairing: every place a context stops being a private
target (a ``turn_store.refuse_if_turns`` call) withdraws Sleep's picks in the
same function, except the allowlisted merge site. Share-key creation is one
of them: a live share key's holder reads the context.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from sqlalchemy.dialects import postgresql

from services import lane_picks

SRC = Path(__file__).resolve().parents[2] / "src"

# The refuse_if_turns callers that need no withdrawal, with the reason.
_NO_WITHDRAWAL = {
    # The merge guard: ``ContextService.merge_contexts`` copies a
    # Sleep-typed row with its old type (``lane_picks.managed_prior_types``).
    ("services/turn_store.py", "refuse_merge_if_turns"),
}


@pytest.mark.parametrize(
    ("filters", "old_type", "conflict"),
    [
        # No binding with a type filter.
        ([], "preference", False),
        # Both types allowed, or neither: the bound agent reads the same.
        ([frozenset({"preference", "fact"})], "preference", False),
        ([frozenset({"decision"})], "preference", False),
        # One of them allowed: a pick changes what the agent may read.
        ([frozenset({"preference"})], "preference", True),
        ([frozenset({"fact"})], "preference", True),
        # Any binding decides.
        ([frozenset({"preference", "fact"}), frozenset({"fact"})], "preference", True),
        # An empty filter allows nothing, for either type.
        ([frozenset()], "preference", False),
    ],
)
def test_binding_conflict(filters, old_type, conflict) -> None:
    assert lane_picks.binding_conflict(filters, old_type) is conflict


def _sql(clause) -> str:
    return str(clause.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


def test_sleep_managed_is_a_pick_or_a_relayed_yes() -> None:
    sql = _sql(lane_picks.sleep_managed())
    assert "'picked'" in sql and "'confirmed'" in sql
    assert "'mcp'" in sql and "'rest'" in sql
    assert "'web'" not in sql and "'edit'" not in sql


def test_the_pick_guard_names_every_exclusion() -> None:
    sql = " ".join(_sql(c) for c in lane_picks.pickable("u1"))
    for needle in (
        "memories.user_id = 'u1'",
        "memories.deleted_at IS NULL",
        "memories.embedding_suppressed_at IS NULL",
        "memories.embedding_status = 'success'",
        "memories.embedded_text_digest IS NOT NULL",
        "delivery_mode",  # pinned
        "tool_trigger",  # tool guardrails
        "memories.source_type != 'connector'",
        "'fact'",
        "'conversation'",
        "'resource_data'",
        "'time'",
        "neural_memory_edges",  # hidden by a supersedes edge
    ):
        assert needle in sql, needle


def _calls(node: ast.AST) -> list[ast.Call]:
    return [n for n in ast.walk(node) if isinstance(n, ast.Call)]


def _name(call: ast.Call) -> str | None:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _is_withdraw(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "withdraw"
        and isinstance(func.value, ast.Name)
        and func.value.id == "lane_picks"
    )


def test_every_privacy_exit_withdraws_the_picks() -> None:
    """A function that calls ``refuse_if_turns`` (a context is about to stop
    being private to its creator) also calls ``lane_picks.withdraw``."""
    found: set[tuple[str, str]] = set()
    missing: list[tuple[str, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name == "refuse_if_turns":
                continue
            calls = _calls(node)
            if not any(_name(c) == "refuse_if_turns" for c in calls):
                continue
            # The innermost function holds the call: skip an outer one whose
            # nested function is checked on its own.
            inner = [
                n
                for n in ast.walk(node)
                if n is not node
                and isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                and any(_name(c) == "refuse_if_turns" for c in _calls(n))
            ]
            if inner:
                continue
            key = (rel, node.name)
            found.add(key)
            if key in _NO_WITHDRAWAL:
                continue
            if not any(_is_withdraw(c) for c in calls):
                missing.append(key)
    assert missing == []
    # Six sites withdraw, share-key creation among them; the allowlist names
    # real callers.
    assert _NO_WITHDRAWAL <= found
    assert ("api/routes/share_keys.py", "create_share_key") in found - _NO_WITHDRAWAL
    assert len(found - _NO_WITHDRAWAL) == 6, sorted(found)


class _RecordingDB:
    """An ``AsyncSession`` stand-in: records each statement, returns no row."""

    def __init__(self) -> None:
        self.statements: list = []

    async def execute(self, stmt, *_a, **_kw):
        from unittest.mock import MagicMock

        self.statements.append(stmt)
        result = MagicMock()
        result.all.return_value = []
        result.rowcount = 0
        return result


async def test_merge_reads_the_ledger_by_context_never_by_an_id_list() -> None:
    """``merge_contexts`` used to pass every live source id in one ``IN``
    list, which past 32,767 rows the driver refuses: one read by context."""
    from uuid import uuid4

    db = _RecordingDB()
    context_id = uuid4()
    assert await lane_picks.managed_prior_types(db, context_id) == {}  # type: ignore[arg-type]
    (stmt,) = db.statements
    compiled = stmt.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "sleep_lane_decisions.context_id = " in sql
    assert "memory_id IN" not in sql
    # The only lists are the fixed state and channel names.
    lists = [v for v in compiled.params.values() if isinstance(v, (list, tuple))]
    assert all(isinstance(x, str) for value in lists for x in value)
    assert context_id in compiled.params.values()


async def test_mark_names_at_most_one_chunk_of_ids_per_statement(monkeypatch) -> None:
    from uuid import uuid4

    monkeypatch.setattr(lane_picks, "MARK_CHUNK", 3)
    db = _RecordingDB()
    ids = [uuid4() for _ in range(7)]
    await lane_picks.mark(db, ids, lane_picks.STATE_WITHDRAWN, only_from=("picked",))  # type: ignore[arg-type]
    named = []
    for stmt in db.statements:
        params = stmt.compile(dialect=postgresql.dialect()).params
        chunk = [
            v for value in params.values() if isinstance(value, list) for v in value if v in ids
        ]
        assert len(chunk) <= 3
        named.extend(chunk)
    assert len(db.statements) == 3 and sorted(named, key=str) == sorted(ids, key=str)


def _rev(rev_id: int, writer: str, prior: dict):
    from types import SimpleNamespace

    return SimpleNamespace(id=rev_id, writer=writer, prior=prior)


@pytest.mark.parametrize(
    ("revisions", "current", "declining"),
    [
        # Sleep's pick, then the person's retype: that retype declined it.
        ([_rev(1, "sleep", {"type": "preference"}), _rev(2, "api", {"type": "fact"})], "note", 2),
        # ... and a later fact the person typed, then changed again: still 2.
        (
            [
                _rev(1, "sleep", {"type": "preference"}),
                _rev(2, "api", {"type": "fact"}),
                _rev(3, "api", {"type": "note"}),
                _rev(4, "api", {"type": "fact"}),
            ],
            "event",
            2,
        ),
        # A rollback restore that made the pick Sleep's again is the new pick.
        (
            [
                _rev(1, "sleep", {"type": "preference"}),
                _rev(2, "api", {"type": "fact"}),
                _rev(3, "rollback", {"type": "note", "lane_resume": True}),
                _rev(4, "api", {"type": "fact"}),
            ],
            "event",
            4,
        ),
        # A rollback of a retype the ledger had not recorded yet (still
        # ``picked``) restores Sleep's fact, marked: the later retype is the
        # one that declines the pick ...
        (
            [
                _rev(1, "sleep", {"type": "preference"}),
                _rev(2, "api", {"type": "fact"}),
                _rev(3, "rollback", {"type": "note", "lane_resume": True}),
                _rev(4, "api", {"type": "fact"}),
            ],
            "note",
            4,
        ),
        # ... unmarked, the earlier retype would still count as the decline.
        (
            [
                _rev(1, "sleep", {"type": "preference"}),
                _rev(2, "api", {"type": "fact"}),
                _rev(3, "rollback", {"type": "note"}),
                _rev(4, "api", {"type": "fact"}),
            ],
            "note",
            2,
        ),
        # Sleep's put-back is no pick; nothing declined the last pick.
        ([_rev(1, "sleep", {"type": "fact"})], "preference", None),
        ([_rev(1, "sleep", {"type": "preference"})], "fact", None),
        # No Sleep revision at all.
        ([_rev(1, "api", {"type": "fact"})], "note", None),
    ],
)
def test_declining_retype(revisions, current, declining) -> None:
    assert lane_picks.declining_retype(revisions, current) == declining


def _writes_binding_types(node: ast.AST) -> bool:
    """Whether a function writes a binding's ``allowed_memory_types``: builds
    an ``AgentContextBinding`` row, assigns the attribute, or ``setattr``s a
    field named through ``_ARRAY_FIELDS`` / the literal."""
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            name = _name(sub)
            if name == "AgentContextBinding" and any(
                kw.arg == "allowed_memory_types" for kw in sub.keywords
            ):
                return True
            if name in ("insert", "update") and any(
                isinstance(a, ast.Name) and a.id == "AgentContextBinding" for a in sub.args
            ):
                return True
            if name == "setattr" and len(sub.args) >= 2:
                target = sub.args[1]
                if isinstance(target, ast.Constant) and target.value == "allowed_memory_types":
                    return True
                if isinstance(target, ast.Name) and any(
                    isinstance(n, ast.Name) and n.id == "_ARRAY_FIELDS" for n in ast.walk(node)
                ):
                    return True
        if isinstance(sub, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = sub.targets if isinstance(sub, ast.Assign) else [sub.target]
            if any(
                isinstance(t, ast.Attribute) and t.attr == "allowed_memory_types" for t in targets
            ):
                return True
    return False


def _withdraws_binding_conflicts(call: ast.Call) -> bool:
    func = call.func
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "withdraw_binding_conflicts"
        and isinstance(func.value, ast.Name)
        and func.value.id == "lane_picks"
    )


def test_every_binding_type_write_withdraws_the_crossing_picks() -> None:
    """#3245: a function that writes a binding's ``allowed_memory_types``
    (which changes what a bound agent may read) also calls
    ``lane_picks.withdraw_binding_conflicts`` in that function, so a Sleep
    pick never stays across a binding's type filter. The REST route and the
    MCP tool write through ``AgentBindingService``."""
    found: set[tuple[str, str]] = set()
    missing: list[tuple[str, str]] = []
    for path in sorted(SRC.rglob("*.py")):
        rel = path.relative_to(SRC).as_posix()
        if rel.startswith("alembic/") or rel == "models/agent.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not _writes_binding_types(node):
                continue
            key = (rel, node.name)
            found.add(key)
            if not any(_withdraws_binding_conflicts(c) for c in _calls(node)):
                missing.append(key)
    assert missing == []
    assert found == {
        ("services/agent_binding_service.py", "create_binding"),
        ("services/agent_binding_service.py", "update_binding"),
    }, sorted(found)


async def test_a_binding_without_a_type_filter_reads_nothing() -> None:
    from uuid import uuid4

    db = _RecordingDB()
    for allowed in (None, []):
        result = await lane_picks.withdraw_binding_conflicts(db, uuid4(), allowed)  # type: ignore[arg-type]
        assert result.reverted == 0
    assert db.statements == []


@pytest.mark.parametrize(
    ("allowed", "needle"),
    [
        (["preference"], "prior_type IN ('preference')"),
        (["fact", "note"], "prior_type NOT IN ('fact', 'note')"),
    ],
)
def test_the_conflict_predicate_is_binding_conflict(allowed, needle) -> None:
    sql = _sql(lane_picks._conflicts(frozenset(allowed)))
    assert needle in sql
