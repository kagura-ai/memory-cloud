"""Only the worker credential boundary takes the paid guard's FOR NO KEY UPDATE (#3075).

``paid_integration_write(..., no_key_update=True)`` lets activity reads (FOR KEY
SHARE) hold the workspace row while the guard runs. A caller that locks the row
FOR UPDATE again inside the guard (``sync_authority(paid_guarded=True)``,
``management_boundary``) would then wait for those reads, so it keeps the
default FOR UPDATE.
"""

from __future__ import annotations

import ast
from pathlib import Path

_SRC = Path(__file__).resolve().parents[2] / "src"


def _guard_calls() -> list[tuple[str, int, ast.Call]]:
    calls = []
    for path in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", None)
            if name == "paid_integration_write":
                calls.append((str(path.relative_to(_SRC)), node.lineno, node))
    return calls


def test_only_the_worker_credential_boundary_takes_no_key_update() -> None:
    calls = _guard_calls()
    assert calls, "paid_integration_write callers not found"
    passing = [
        (path, line, keyword.value)
        for path, line, call in calls
        for keyword in call.keywords
        if keyword.arg == "no_key_update"
    ]
    assert all(
        isinstance(value, ast.Constant) and value.value is True for _path, _line, value in passing
    ), passing
    assert [path for path, _line, _value in passing] == ["services/sync_credentials.py"] * 2, (
        "paid_integration_write(no_key_update=True) is for the worker credential boundary "
        "(issue_token and sync_token_boundary) only: a caller that locks the workspace row "
        "FOR UPDATE inside the guard keeps the default, or its lock waits for activity reads. "
        f"Found: {[(path, line) for path, line, _value in passing]}"
    )
    # Every other caller uses the default (no keyword at all).
    others = [
        (path, line)
        for path, line, call in calls
        if path != "services/sync_credentials.py"
        and any(keyword.arg is None for keyword in call.keywords)
    ]
    assert others == [], f"paid_integration_write called with **kwargs: {others}"
