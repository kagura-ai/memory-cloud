"""#3077 step 1: the recall LLM selector is off for everyone, the field is kept.

Nothing under ``backend/src`` reaches ``services.recall_selector`` (the model
call) or ``services.llm_selector_policy`` (the plan gate) any more, so no recall
can run the stage and no request can be refused by the plan gate, whatever is
stored or configured. The two modules stay, untouched, until the field goes.

``test_no_source_module_reaches_the_selector_or_its_policy``,
``test_recall_takes_no_llm_selector_argument``,
``test_the_mcp_recall_tool_passes_no_llm_selector_keyword`` and
``test_the_judge_lanes_no_longer_list_the_selector`` pin the change itself.
``test_the_settings_are_still_read_from_the_environment`` and the two plumbing
tests at the end are regression pins: the settings are still read (and
ignored), and the reply carrier the stage used to fill stays until step 2.
"""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from models.schemas import MemoryResponse, RecallRequest, RecallResponse, SelectorReport
from services.memory_service import MemoryService, _recall_audit_metadata

_SRC = Path(__file__).resolve().parents[2] / "src"
_MODULES = ("services.recall_selector", "services.llm_selector_policy")
_LEAVES = ("recall_selector", "llm_selector_policy")
_OWN_FILES = {
    _SRC / "services" / "recall_selector.py",
    _SRC / "services" / "llm_selector_policy.py",
}


def _offences(tree: ast.AST) -> list[str]:
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in _MODULES:
                    found.append(f"line {node.lineno}: import {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            names = {alias.name for alias in node.names}
            if node.level == 0:
                if module in _MODULES or (module == "services" and names & set(_LEAVES)):
                    found.append(f"line {node.lineno}: from {module} import ...")
            elif module.endswith(_LEAVES) or names & set(_LEAVES):
                found.append(f"line {node.lineno}: relative import of {module or names}")
        elif isinstance(node, ast.Constant) and node.value in _MODULES:
            found.append(f"line {node.lineno}: string {node.value!r}")
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "recall"
            and any(kw.arg == "llm_selector" for kw in node.keywords)
        ):
            found.append(f"line {node.lineno}: .recall(llm_selector=...)")
    return found


def test_no_source_module_reaches_the_selector_or_its_policy() -> None:
    offences: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        if path in _OWN_FILES:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        offences += [f"{path.relative_to(_SRC)} {o}" for o in _offences(tree)]
    assert offences == []


def test_the_walk_sees_every_spelling() -> None:
    """The walk itself: each spelling it must catch is caught."""
    source = "\n".join(
        [
            "import services.recall_selector",
            "from services.llm_selector_policy import llm_selector_effective",
            "from services import recall_selector",
            "from .llm_selector_policy import x",
            "from . import recall_selector",
            "importlib.import_module('services.recall_selector')",
            "svc.recall(request, llm_selector=True)",
            "PlanTierFeature(llm_selector=True)",
        ]
    )
    assert len(_offences(ast.parse(source))) == 7


def test_recall_takes_no_llm_selector_argument() -> None:
    assert "llm_selector" not in inspect.signature(MemoryService.recall).parameters
    assert not hasattr(MemoryService, "_recall_apply_llm_selector")


@pytest.mark.asyncio
async def test_the_mcp_recall_tool_passes_no_llm_selector_keyword() -> None:
    from mcp_server.tools import memory as mcp_memory
    from tests.services.test_recall_full_content import _get_db_yielding

    captured: dict[str, Any] = {}

    async def recall(request: Any, **kwargs: Any) -> RecallResponse:
        captured.update(kwargs)
        return RecallResponse(results=[])

    service = MagicMock()
    service.recall = recall
    with (
        patch("db.base.get_db", new=_get_db_yielding(AsyncMock())),
        patch(
            "mcp_server.tools.memory._resolve_context_for_read",
            new=AsyncMock(return_value=MagicMock()),
        ),
        patch("mcp_server.tools.memory._context_response_fields", return_value={}),
        patch("mcp_server.tools.memory._touch_context_last_used", new=AsyncMock()),
        patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()),
        patch("services.memory_service.MemoryService", new=MagicMock(return_value=service)),
    ):
        await mcp_memory.handle_recall({"query": "q", "context_id": str(uuid4())}, "u", None)
    assert "llm_selector" not in captured
    assert captured["related_index"] is True


def test_the_settings_are_still_read_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from config.settings import Settings

    monkeypatch.setenv("LLM_SELECTOR_REQUIRE_PLAN", "true")
    monkeypatch.setenv("LLM_SELECTOR_TIMEOUT_SECONDS", "3")
    monkeypatch.setenv("PLAN_PRO_MAX_LLM_SELECTOR_CONTEXTS", "10")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert settings.llm_selector_require_plan is True
    assert settings.llm_selector_timeout_seconds == 3
    assert settings.plan_pro_max_llm_selector_contexts == 10


def test_the_judge_lanes_no_longer_list_the_selector() -> None:
    from services.operations import llm_lanes

    assert llm_lanes._JUDGE_LANES == ("sleep_judge", "supersede_verify")


# ------------------------------------- kept plumbing; goes with it in step 2


def _row(content: str | None = "Body sentence long enough to be its own segment here.") -> Any:
    return MemoryResponse(
        memory_id=uuid4(),
        summary="s",
        context_summary=None,
        type="note",
        importance=0.5,
        scope="persistent",
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
        client="t",
        tags=[],
        context=None,
        score=0.5,
        content=content,
    )


def test_audit_metadata_counts_only_when_applied() -> None:
    rows = [_row()]
    applied = SelectorReport(applied=True, model="m", kept=1, dropped=3, dropped_memory_ids=[])
    meta = _recall_audit_metadata(rows, 0, applied)
    assert meta is not None
    assert meta["selector_applied"] is True and meta["selector_dropped_count"] == 3
    refused = _recall_audit_metadata(rows, 0, SelectorReport(applied=False, reason="timeout"))
    assert refused is not None and "selector_applied" not in refused
    assert "selector_applied" not in (_recall_audit_metadata(rows, 0) or {})


@pytest.mark.asyncio
async def test_a_page_emptied_by_the_selector_gets_no_tag_suggestions() -> None:
    svc = MemoryService(MagicMock())
    svc._tag_suggestions_for_empty_result = AsyncMock(return_value={"auth": ["oauth (3)"]})
    request = RecallRequest(query="q", full=3, filters={"tags": ["auth"]})
    with patch("services.memory_access_event_writer.emit_memory_access_event", new=AsyncMock()):
        emptied = await svc._recall_finalize_response(
            request,
            [],
            [],
            user_id="u",
            memories={},
            current_context_id=uuid4(),
            effective_workspace_id=uuid4(),
            neural_enabled=False,
            binding_row_filtered=0,
            selection_evidence=None,
            cross_context=False,
            degradation=None,
            selector=SelectorReport(
                applied=True, model="m", kept=0, dropped=2, dropped_memory_ids=[]
            ),
        )
        plain = await svc._recall_finalize_response(
            request,
            [],
            [],
            user_id="u",
            memories={},
            current_context_id=uuid4(),
            effective_workspace_id=uuid4(),
            neural_enabled=False,
            binding_row_filtered=0,
            selection_evidence=None,
            cross_context=False,
            degradation=None,
        )
    assert emptied.tag_suggestions is None
    assert plain.tag_suggestions == {"auth": ["oauth (3)"]}
