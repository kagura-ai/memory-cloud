"""The creation source of a memory (#3346): what decides it, without a database.

Only what the authentication adapters verified decides the source; everything
else is unknown. ``source_ref`` is assigned where a row is built and nowhere
else.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from auth.agent_scope import AgentScope, set_agent_scope
from auth.history_principal import set_history_principal
from models.memory import VERSIONED_FIELDS
from models.memory_source import (
    SOURCE_KIND_AGENT,
    SOURCE_KIND_API_KEY,
    SOURCE_KIND_OAUTH_CLIENT,
)
from models.schemas import PatchMemoryRequest, RememberRequest, UpdateMemoryRequest
from services.memory_listing import compile_memory_filters, recall_row_predicates
from services.memory_source import (
    SourceIdentity,
    current_source_identity,
    parse_source_ref_filter,
    public_source_ref,
    resolve_source_ref,
)
from utils.public_id import PublicIdPrefix, new_public_id

SRC = Path(__file__).resolve().parents[2] / "src"
REF = "msrc_" + "a" * 22
KEY = "akey_" + "0" * 22


@pytest.fixture(autouse=True)
def _no_principal() -> Iterator[None]:
    set_history_principal()
    set_agent_scope(None)
    yield
    set_history_principal()
    set_agent_scope(None)


def test_an_oauth_client_is_its_client_id() -> None:
    set_history_principal("oauth", client_id="oauth_one")
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_OAUTH_CLIENT, "oauth_one")


def test_an_api_key_is_its_public_id_and_an_agent_key_its_agent() -> None:
    set_history_principal("api_key", credential_id=KEY, key_prefix="kagura_abcd")
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_API_KEY, KEY)
    agent = AgentScope(agent_id=uuid4(), enforcement_mode="enforce")
    set_agent_scope(agent)
    assert current_source_identity() == SourceIdentity(SOURCE_KIND_AGENT, str(agent.agent_id))


@pytest.mark.parametrize(
    ("kind", "ids"),
    [
        # A cookie names a person, not a client.
        ("session", {"session_ref": "ref"}),
        ("resource_token", {"credential_id": "rtok_" + "0" * 22}),
        ("management_grant", {"credential_id": str(uuid4())}),
        ("system", {}),
        ("operator", {}),
        ("unknown", {}),
        # Half an identity is none.
        ("oauth", {}),
        ("api_key", {}),
        ("oauth", {"client_id": "x" * 65}),
    ],
)
async def test_everything_else_is_unknown_and_asks_nothing(kind, ids) -> None:
    set_history_principal(kind, **ids)
    db = AsyncMock()
    assert current_source_identity() is None
    assert await resolve_source_ref(db, uuid4()) is None
    assert db.mock_calls == []


def test_a_request_without_a_principal_is_unknown() -> None:
    assert current_source_identity() is None


@pytest.mark.parametrize("value", ["unknown", REF, new_public_id(PublicIdPrefix.MEMORY_SOURCE)])
def test_the_filter_takes_a_reference_or_unknown(value: str) -> None:
    assert parse_source_ref_filter(value) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "Unknown",
        "oauth_abc",  # a registration's own id is not a reference
        KEY,
        "A Client Name",
        REF[:-1],
        REF + "a",
        REF + "\n",
        "unknown\n",
        [REF],
        {"eq": REF},
        True,
    ],
)
def test_the_filter_refuses_anything_else(value) -> None:
    with pytest.raises(ValueError, match="source_ref must be the source_ref of a memory"):
        parse_source_ref_filter(value)
    with pytest.raises(ValueError, match="source_ref must be the source_ref of a memory"):
        compile_memory_filters({"source_ref": value})


def test_an_unrecorded_source_reads_unknown() -> None:
    assert public_source_ref(None) == "unknown"
    assert public_source_ref(REF) == REF


def test_no_request_can_name_a_source() -> None:
    for model in (RememberRequest, UpdateMemoryRequest, PatchMemoryRequest):
        assert "source_ref" not in model.model_fields


def test_the_source_is_not_versioned_hashed_or_projected_from_recall() -> None:
    from services import sync_resume

    assert "source_ref" not in VERSIONED_FIELDS
    assert "source_ref" not in Path(sync_resume.__file__).read_text(encoding="utf-8")
    # recall refuses the key; the row filters taken from a recall never carry it.
    assert recall_row_predicates({"source_ref": REF}) == []


def test_only_a_new_row_gets_a_source() -> None:
    """``source_ref`` is given to ``Memory(...)`` in two places and written
    nowhere else: no attribute assignment and no UPDATE names it."""
    built: list[str] = []
    written: list[str] = []
    for path in sorted(SRC.rglob("*.py")):
        # Its own unrelated column of that name (a billing reference).
        if path.name == "integration_entitlements.py":
            continue
        text = path.read_text(encoding="utf-8")
        if "source_ref" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                named = any(k.arg == "source_ref" for k in node.keywords)
                if named and getattr(node.func, "id", None) == "Memory":
                    built.append(path.name)
                elif named and getattr(node.func, "attr", None) in ("values", "update"):
                    written.append(path.name)
            targets = (
                node.targets
                if isinstance(node, ast.Assign)
                else [node.target]
                if isinstance(node, ast.AugAssign | ast.AnnAssign)
                else []
            )
            written += [
                path.name
                for t in targets
                if isinstance(t, ast.Attribute) and t.attr == "source_ref"
            ]
    assert sorted(built) == ["context_service.py", "memory_service.py"]
    assert written == []
