"""Share keys and the public surfaces never record a person (#3165).

Access events for people are written only for the person principal kinds
(``session``, ``api_key``, ``oauth``) an authentication adapter sets. The
share-key recall acts with the key creator's account id, and the public REST
search and the anonymous public MCP endpoint verify keys of their own: none
of them may set a person principal, or a reader's request would be recorded
as the creator's. The writer itself refuses every other kind (pinned in
``test_memory_access_event_writer_people``); this pins the surfaces.
"""

from __future__ import annotations

import inspect
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"

# Calls that set (or lead to setting) a person principal.
PERSON_SETTERS = (
    "set_history_principal",
    "verify_api_key(",
    "verify_api_key_user(",
    "get_user_from_api_key_or_session",
    "authenticate_mcp_request",
    "_session_user_or_401",
    "verify_oauth2_bearer",
)


def test_share_key_principal_sets_no_person() -> None:
    from auth.dependencies import get_share_key_principal

    source = inspect.getsource(get_share_key_principal)
    for name in PERSON_SETTERS:
        assert name not in source, name


@pytest.mark.parametrize(
    "relative",
    ["api/routes/public_search.py"]
    + sorted(str(p.relative_to(SRC)) for p in (SRC / "mcp_server" / "public").glob("*.py")),
)
def test_public_surfaces_set_no_person(relative: str) -> None:
    source = (SRC / relative).read_text(encoding="utf-8")
    for name in PERSON_SETTERS:
        assert name not in source, f"{relative}: {name}"


def test_share_key_routes_use_only_the_share_key_principal() -> None:
    from api.routes import share_keys

    source = inspect.getsource(share_keys.share_recall)
    assert "ShareKeyUser" in source
    for name in PERSON_SETTERS:
        assert name not in source, name
