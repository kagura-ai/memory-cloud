#!/usr/bin/env python3
"""Print the backend unit test files that mention the frontend or the docs.

    cd backend && python ../.github/scripts/pytest_text_tests.py

Some backend tests read files outside ``backend/``: the message catalogues,
the docs, the changelog. ``backend-unit`` runs only these files for a pull
request that changes nothing but the frontend and the docs. A test file is
picked by its text, which is wider than needed on purpose. No match is an
error: a job that ran no test must not pass.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

_MENTION = re.compile(r"frontend|docs\b|\.md\b")
# What backend-unit leaves out in its full run too.
_LEFT_OUT = ("tests/e2e/", "tests/integration/", "tests/smoke/test_all_routes.py")


def select(root: Path) -> list[str]:
    """The matching files under ``root/tests``, relative to ``root``."""
    picked = []
    for path in sorted((root / "tests").rglob("test_*.py")):
        name = path.relative_to(root).as_posix()
        if not name.startswith(_LEFT_OUT) and _MENTION.search(
            path.read_text(encoding="utf-8")
        ):
            picked.append(name)
    return picked


def main() -> int:
    picked = select(Path.cwd())
    if not picked:
        raise SystemExit(
            "pytest_text_tests: no test file matched; run it from backend/"
        )
    sys.stdout.write("".join(f"{name}\n" for name in picked))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
