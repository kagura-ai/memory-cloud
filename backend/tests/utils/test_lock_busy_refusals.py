"""A refusal for a held row lock is a ``LockBusyError`` (#3075).

Where a ``NOWAIT`` row lock (or a lock timeout) loses, ``is_lock_not_available``
is true and the request succeeds once the other transaction ends. The refusal
raised there is a ``LockBusyError`` (or its subclass ``SyncLockBusyError``), so
the 409 carries ``Retry-After: 1``; a plain ``ConflictError`` or a raw
``HTTPException`` would drop the header.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"

# The workspace deletion route answers its own text through a raw
# HTTPException (a deadlock victim is retried by the same answer).
_ALLOWED = {("api/routes/admin.py", "HTTPException")}


def _calls_lock_check(handler: ast.ExceptHandler) -> bool:
    for node in ast.walk(handler):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "is_lock_not_available":
                return True
    return False


def _raised_name(node: ast.Raise) -> str | None:
    exc = node.exc
    if isinstance(exc, ast.Call):
        exc = exc.func
    if isinstance(exc, ast.Name):
        return exc.id
    if isinstance(exc, ast.Attribute):
        return exc.attr
    return None


def _offenders() -> list[tuple[str, int, str]]:
    found = []
    for path in sorted(_SRC.rglob("*.py")):
        relative = str(path.relative_to(_SRC))
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for handler in ast.walk(tree):
            if not isinstance(handler, ast.ExceptHandler) or not _calls_lock_check(handler):
                continue
            for node in ast.walk(handler):
                if not isinstance(node, ast.Raise):
                    continue
                name = _raised_name(node)
                if name in {"ConflictError", "HTTPException"} and (relative, name) not in _ALLOWED:
                    found.append((relative, node.lineno, name))
    return found


def test_held_row_lock_refusals_are_lock_busy_errors() -> None:
    assert _offenders() == [], (
        "A refusal for a held row lock (an except handler that checks "
        "is_lock_not_available) raises LockBusyError (or SyncLockBusyError), so the 409 "
        "carries Retry-After; ConflictError or HTTPException there drops the header."
    )


def test_the_scan_sees_the_known_refusal_sites() -> None:
    """The scan is not vacuous: it finds the lock checks the refusals sit in."""
    sites = set()
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            isinstance(node, ast.ExceptHandler) and _calls_lock_check(node)
            for node in ast.walk(tree)
        ):
            sites.add(str(path.relative_to(_SRC)))
    assert {
        "services/workspace_locks.py",
        "auth/sync_identity.py",
        "services/sync_authority.py",
        "services/sync_management.py",
        "services/sync_feed_authority.py",
        "services/sync_resume.py",
        "api/routes/admin.py",
    } <= sites
