"""The reference documents say what a host profile does. No database."""

from __future__ import annotations

from pathlib import Path

DOCS = Path(__file__).resolve().parents[3] / "docs"


def _line(document: str, start: str) -> str:
    """The one line of a document that begins with ``start``."""
    lines = (DOCS / document).read_text(encoding="utf-8").splitlines()
    (line,) = [line for line in lines if line.startswith(start)]
    return line


def test_the_reference_says_what_creates_a_workspace_of_a_host_profile() -> None:
    text = _line("api-reference.md", "**Workspaces of a host profile (Issue #3396).**")
    assert "Nothing creates a workspace" not in text
    assert "created when an account signs in on that profile while it is enabled" in text


def test_the_error_inventory_names_the_request_limit_answers_of_a_host_profile() -> None:
    text = _line("api-surface-1.0/error-responses.md", "- The request limits of the REST API")
    assert "`GET` and `POST /api/v1/oauth/authorize` of an additional host profile" in text
    assert "HTML page" in text
    assert "`RATE-001` 429" in text

    text = _line("api-surface-1.0/error-responses.md", "**Too many requests (#3428).**")
    assert '`{"error": "rate_limit_exceeded", "error_description": ' in text
    assert "HTTP **429**" in text
    assert "`Retry-After: 60`" in text
