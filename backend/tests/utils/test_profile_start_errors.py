"""The two refusals of a host profile start (#3401). No database."""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

import pytest
import structlog
from starlette.requests import Request

from api.main import memory_cloud_exception_handler
from utils.exceptions import (
    MemoryCloudException,
    ProfileStartTermsError,
    ProfileStartTicketError,
)

BACKEND = Path(__file__).resolve().parents[2]
SRC_ROOT = BACKEND / "src"
ERROR_TABLE = BACKEND.parent / "docs" / "api-surface-1.0" / "error-responses.md"

ANSWERS: list[tuple[type[Any], int, dict[str, Any]]] = [
    (
        ProfileStartTicketError,
        400,
        {
            "error": "AUTH-316",
            "message": "This confirmation is no longer valid. Sign in again.",
            "details": {},
        },
    ),
    (
        ProfileStartTermsError,
        409,
        {
            "error": "AUTH-317",
            "message": (
                "The terms have changed since this page was loaded. Reload to see the current version."
            ),
            "details": {},
        },
    ),
]
CLASSES = [answer[0] for answer in ANSWERS]


async def _answer(exc: MemoryCloudException) -> Any:
    request = Request(
        {"type": "http", "method": "POST", "path": "/start", "headers": [], "query_string": b""}
    )
    return await memory_cloud_exception_handler(request, exc)


@pytest.mark.parametrize(("error", "status", "body"), ANSWERS)
async def test_the_wire_answers(error: type[Any], status: int, body: dict[str, Any]) -> None:
    response = await _answer(error())
    assert (response.status_code, json.loads(response.body)) == (status, body)


@pytest.mark.parametrize("error", CLASSES)
def test_neither_takes_an_argument(error: type[Any]) -> None:
    """Nothing about the request can reach the body."""
    with pytest.raises(TypeError):
        error("x")
    with pytest.raises(TypeError):
        error(message="x")


@pytest.mark.parametrize("error", CLASSES)
async def test_both_are_logged_at_info(error: type[Any]) -> None:
    with structlog.testing.capture_logs() as logs:
        await _answer(error())
    assert [(log["event"], log["log_level"]) for log in logs] == [("exception_occurred", "info")]
    assert error.log_level == "info"


def test_the_codes_are_used_once() -> None:
    """A docstring that mentions a code is a longer constant and does not count."""
    found = [
        (path.relative_to(SRC_ROOT).as_posix(), node.value)
        for path in sorted(SRC_ROOT.rglob("*.py"))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and node.value in ("AUTH-316", "AUTH-317")
    ]
    assert found == [("utils/exceptions.py", "AUTH-316"), ("utils/exceptions.py", "AUTH-317")]


def test_both_are_in_the_error_table() -> None:
    lines = ERROR_TABLE.read_text(encoding="utf-8").splitlines()
    (last,) = [i for i, line in enumerate(lines) if line.startswith("| `AUTH-315` |")]
    ticket, terms = lines[last + 1 : last + 3]
    assert ticket.startswith("| `AUTH-316` | `ProfileStartTicketError` ")
    assert "| 400 |" in ticket
    assert terms.startswith("| `AUTH-317` | `ProfileStartTermsError` ")
    assert "| 409 |" in terms
    rows = [line for line in lines if line.startswith(("| `AUTH-316` |", "| `AUTH-317` |"))]
    assert rows == [ticket, terms]
    totals = [line for line in lines if line.startswith("**Total: ")]
    assert [line.split("** in ")[0] for line in totals] == [
        "**Total: 110 distinct error code values"
    ]
