"""Every reader of ``audit_logs`` state is covered by the purge's keep-list (#3166).

``AUDIT_LOG_RETENTION_DAYS`` deletes old ``audit_logs`` rows except the actions
in ``AUDIT_PURGE_KEPT_ACTIONS``. Code that reads rows of a given action back as
state (the erasure re-run finding its own row, the creator-transfer repair
pass, ...) would silently lose them to the purge. This test walks
``backend/src`` for reads of ``AuditLog.action`` (``==``, ``in_``, ``!=``,
``not_in``) and for raw SQL on ``audit_logs`` naming an action, and fails on:

- a read of actions that are not all kept, unless the reading function is
  listed in ``DISPLAY_ONLY_READS`` (it only shows the rows, so a purged row
  just is not shown) or in ``ROW_BOUND_READS`` (what it does is bound to the
  rows it reads, so a purged row leaves it nothing to do);
- a read of every action but some (``!=`` / ``not_in``), unless the function
  is listed in ``ANY_ACTION_READS`` with why the purge does not harm it;
- an entry of either list that no longer matches a read (a stale exemption).

A new reader of audit state therefore has to put its action on the keep-list
or say here why it does not need to.
"""

from __future__ import annotations

import ast
import importlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tasks.audit_log_tasks import AUDIT_PURGE_KEPT_ACTIONS

SRC = Path(__file__).resolve().parents[2] / "src"

# (file under src, function) → why a purged row does not matter to it.
DISPLAY_ONLY_READS: dict[tuple[str, str], str] = {
    ("services/sync_activity.py", "activity_events"): (
        "the sync activity feed shows sync.* rows; the sync prune already deletes them at 90 days"
    ),
    ("api/routes/admin_audit_logs.py", "_action_predicate"): (
        "GET /admin/audit-logs shows what the table holds"
    ),
    ("api/routes/me_sign_ins.py", "list_my_sign_ins"): (
        "GET /me/sign-ins shows the account's own recent sign-in rows; a purged row is just not shown"
    ),
    ("services/audit_export.py", "_conditions"): (
        "the audit export (#3166) copies out what the table holds in a window; a purged row is just not exported"
    ),
}
ROW_BOUND_READS: dict[tuple[str, str], str] = {
    ("services/erasure_details.py", "_address_metadata_candidates"): (
        "the rows whose address keys the erasure rewrites (#3168): a purged row has "
        "nothing left to rewrite; tests/integration/test_audit_log_purge_erasure_db.py"
    ),
    ("services/erasure_details.py", "_audit_metadata_address_values"): (
        "a plaintext source of recover_addresses (#3168), like the user_email and "
        "user:<address> values it reads from every action: a row still naming the "
        "address is itself a source, so the purge removes a plaintext only with the "
        "rows that would need it; tests/integration/test_audit_log_purge_erasure_db.py"
    ),
}
ANY_ACTION_READS: dict[tuple[str, str], str] = {
    ("tasks/audit_log_tasks.py", "_purgeable"): "the purge itself",
    ("services/erasure_details.py", "_first_activity"): (
        "the start of a re-run tenure, the account's first audit row: the purge keeps "
        "every row of an erased account (pseudonym user_id or user:<pseudonym> "
        "resource); tests/integration/test_audit_log_purge_erasure_db.py"
    ),
}

_ACTION_SQL = re.compile(r"\baction\s*(=|<>|!=|IN\b|NOT\s+IN\b)\s*(\([^)]*\)|'[^']*')", re.I)
_SQL_LITERAL = re.compile(r"'([^']*)'")


@dataclass(frozen=True)
class Read:
    path: str
    function: str
    line: int
    negated: bool
    actions: frozenset[str] | None  # None: not a fixed set of literals/constants


def _module(path: str) -> str:
    return path.removesuffix(".py").replace("/", ".")


def _resolve(path: str, node: ast.expr) -> frozenset[str] | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return frozenset({node.value})
    if isinstance(node, ast.Name):
        value = getattr(importlib.import_module(_module(path)), node.id, None)
        if isinstance(value, str):
            return frozenset({value})
        if isinstance(value, tuple | list | set | frozenset) and all(
            isinstance(item, str) for item in value
        ):
            return frozenset(value)
    if isinstance(node, ast.Tuple | ast.List | ast.Set):
        parts = [_resolve(path, element) for element in node.elts]
        if all(part is not None for part in parts):
            return frozenset().union(*parts)  # type: ignore[arg-type]
    return None


def _is_action_column(node: ast.expr) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "action"
        and isinstance(node.value, ast.Name)
        and node.value.id == "AuditLog"
    )


def _functions(tree: ast.AST) -> dict[ast.AST, str]:
    owner: dict[ast.AST, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for child in ast.walk(fn):
                owner.setdefault(child, fn.name)
    return owner


def _sql_reads(path: str, owner: dict[ast.AST, str], tree: ast.AST) -> Iterator[Read]:
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if "audit_logs" not in node.value:
            continue
        for match in _ACTION_SQL.finditer(node.value):
            negated = match.group(1).upper() in {"<>", "!="} or "NOT" in match.group(1).upper()
            yield Read(
                path,
                owner.get(node, "<module>"),
                node.lineno,
                negated,
                frozenset(_SQL_LITERAL.findall(match.group(2))),
            )


def _reads() -> list[Read]:
    found: list[Read] = []
    for file in sorted(SRC.rglob("*.py")):
        path = file.relative_to(SRC).as_posix()
        source = file.read_text(encoding="utf-8")
        if "AuditLog" not in source and "audit_logs" not in source:
            continue
        tree = ast.parse(source)
        owner = _functions(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare) and _is_action_column(node.left):
                op = node.ops[0]
                negated = isinstance(op, ast.NotEq | ast.NotIn)
                found.append(
                    Read(
                        path,
                        owner.get(node, "<module>"),
                        node.lineno,
                        negated,
                        _resolve(path, node.comparators[0]),
                    )
                )
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and _is_action_column(node.func.value)
            ):
                method = node.func.attr
                negated = method in {"not_in", "notin_", "isnot", "is_not"}
                found.append(
                    Read(
                        path,
                        owner.get(node, "<module>"),
                        node.lineno,
                        negated,
                        _resolve(path, node.args[0]) if node.args else None,
                    )
                )
        found.extend(_sql_reads(path, owner, tree))
    return found


def test_the_walk_finds_the_known_readers() -> None:
    """Guards the walk itself: the readers the keep-list was built from."""
    sites = {(read.path, read.function) for read in _reads()}
    assert {
        ("services/erasure_details.py", "email_sync_hashes"),
        ("services/erasure_details.py", "_sync_rows"),
        ("services/erasure_details.py", "pseudonymize_erasure_audit_initiator"),
        ("cli/reprocess_erasures.py", "_email_pseudonym"),
        ("cli/rekey_erasure_pseudonyms.py", "_email_pseudonyms"),
        ("cli/transfer_context_creator.py", "_previously_transferred"),
        ("db/key_issuer_backfill.py", "<module>"),  # raw SQL
    } <= sites


def test_every_reader_of_audit_state_is_kept_or_exempt() -> None:
    kept = frozenset(AUDIT_PURGE_KEPT_ACTIONS)
    problems: list[str] = []
    for read in _reads():
        site = (read.path, read.function)
        where = f"{read.path}:{read.line} ({read.function})"
        if read.negated:
            if site not in ANY_ACTION_READS:
                problems.append(f"{where} reads every action but some: list it in ANY_ACTION_READS")
            continue
        if read.actions is not None and read.actions <= kept:
            continue
        if site in DISPLAY_ONLY_READS or site in ROW_BOUND_READS:
            continue
        missing = sorted(read.actions - kept) if read.actions is not None else ["<not resolved>"]
        problems.append(
            f"{where} reads {missing}: add the action to AUDIT_PURGE_KEPT_ACTIONS "
            "(tasks/audit_log_tasks.py) or list the function in DISPLAY_ONLY_READS "
            "or ROW_BOUND_READS"
        )
    assert not problems, "\n".join(problems)


def test_no_stale_exemption() -> None:
    sites = {(read.path, read.function) for read in _reads()}
    assert set(DISPLAY_ONLY_READS) <= sites
    assert set(ROW_BOUND_READS) <= sites
    assert set(ANY_ACTION_READS) <= sites
