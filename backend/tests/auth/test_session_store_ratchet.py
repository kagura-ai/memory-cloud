"""Ratchet: every session creator says how the sign-in authenticated (#3162).

A browser session records its sign-in method (``amr``) on each identity. A
missing value reads as ``pwd``, the most restricted, so a creator that forgets
the keyword restricts its sessions rather than opening them. That is still a
bug, and this walk over ``backend/src`` makes it fail the build:

- every ``create_session(...)`` and ``add_account(...)`` call passes ``amr=``;
- every ``_create_password_session(...)`` and ``_open_password_session(...)``
  call passes ``amr=`` (both take it as a required keyword);
- ``update_session`` has no caller (it skips ``amr`` anyway, but nothing
  should be writing identities outside a sign-in);
- the pinned set of creators is exact, so a new one is reviewed here.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src"

_CREATORS = {
    "create_session",
    "add_account",
    "_create_password_session",
    "_open_password_session",
}

# (file, callee) -> number of calls. Each one passes ``amr`` (checked below).
PINNED: dict[tuple[str, str], int] = {
    # Google and GitHub callbacks: a new session, or an account added to one.
    ("api/routes/auth.py", "create_session"): 3,
    ("api/routes/auth.py", "add_account"): 2,
    # /auth/login without a second step, and /auth/mfa/verify.
    ("api/routes/auth.py", "_open_password_session"): 2,
    # _open_password_session itself.
    ("api/routes/auth.py", "_create_password_session"): 1,
    # Passkey sign-in and the passkey second step.
    ("api/routes/passkeys.py", "_create_password_session"): 2,
    # Email sign-up completion.
    ("api/routes/email_signup.py", "_create_password_session"): 1,
    # Link confirmation.
    ("api/routes/provider_link_confirm.py", "create_session"): 1,
}


def _callee(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _calls() -> list[tuple[str, str, int, ast.Call]]:
    found = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                name = _callee(node)
                if name in _CREATORS or name == "update_session":
                    found.append((rel, name, node.lineno, node))
    return found


def test_the_creators_are_the_pinned_set():
    counted = Counter((rel, name) for rel, name, _, _ in _calls() if name in _CREATORS)
    assert dict(counted) == PINNED


def test_every_creator_passes_amr():
    missing = [
        f"{rel}:{line} {name}"
        for rel, name, line, node in _calls()
        if name in _CREATORS and not any(kw.arg == "amr" for kw in node.keywords)
    ]
    assert missing == []


def _forwarded(path_rel: str) -> set[int]:
    """Lines of creator calls inside a function that takes ``amr`` itself."""
    tree = ast.parse((SRC_ROOT / path_rel).read_text(encoding="utf-8"))
    lines: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and any(
            arg.arg == "amr" for arg in fn.args.kwonlyargs
        ):
            lines.update(node.lineno for node in ast.walk(fn) if isinstance(node, ast.Call))
    return lines


def test_amr_is_a_literal_at_every_creator():
    """A reviewer reads the method off the call; no computed values.

    The exception forwards a parameter: ``_create_password_session`` and
    ``_open_password_session`` take a required ``amr`` and pass it on as is.
    """
    computed = []
    for rel, name, line, node in _calls():
        if name not in _CREATORS:
            continue
        for kw in node.keywords:
            if kw.arg != "amr" or isinstance(kw.value, ast.Constant):
                continue
            if isinstance(kw.value, ast.Name) and kw.value.id == "amr" and line in _forwarded(rel):
                continue
            computed.append(f"{rel}:{line} {name}")
    assert computed == []


def test_update_session_has_no_caller():
    callers = [f"{rel}:{line}" for rel, name, line, _ in _calls() if name == "update_session"]
    assert callers == []
