"""No MCP tool reply suggests a plan upgrade, a purchase or a re-subscription (#3328).

A reply names the limit, the usage and what helps without a purchase. The scan
covers every string literal under ``src/mcp_server`` (docstrings are not sent)
and in the modules whose exception messages the tools forward, so a new
suggestion fails here. A text that never reaches a tool is listed in
``_ALLOWED`` with the reason.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

SRC = Path(__file__).resolve().parents[2] / "src"

# What a tool can say: its own texts, and the messages it forwards from below.
_SCANNED = (
    "mcp_server",
    "services",
    "config/plan_tiers.py",
    "utils/exceptions.py",
    "utils/error_messages.py",
    "auth",
)

_SUGGESTION = re.compile(
    r"\bupgrad(?:e|es|ing)\b"
    r"|\bre-?subscri"
    r"|\bsubscribe\b"
    r"|\b(?:higher|paid|bigger|larger)[- ](?:tier|plan)"
    r"|\b(?:purchas|buy\b)"
    r"|\bpricing (?:page|plan)"
    r"|\bplan page\b|settings → plan"
    r"|\badd (?:\w+ )?(?:slots|seats)\b"
    r"|\badd-?ons? raises?\b"
    r"|\b(?:requires?|needs?|(?<!not )available (?:on|from)) (?:at least )?(?:the |an? )?['`\"]?"
    r"(?:basic|pro|max|promax|enterprise|m|l|xl|\{\w*\})['`\"]?(?:[- ](?:plan|tier)\b| (?:and|or) (?:above|higher)\b)"
    r"|\b(?:change|switch|renew) (?:your |the )?(?:plans?|subscription)\b"
    r"|\b(?:switch|move|change) to (?:the |an? )?\S+ plan\b"
    r"|\S+ plan (?:and|or) (?:above|higher|up)\b"
    r"|/settings/plan\b"
    r"|\b(?:pro|max|promax|enterprise|xl)[- ]tier (?:feature|only)\b"
    r"|アップグレード|再契約|再購読|料金プラン",
    re.IGNORECASE,
)

# (file under src, a fragment of the text, why it is no plan suggestion of a tool)
_ALLOWED: tuple[tuple[str, str, str], ...] = (
    ("mcp_server/tools/_helpers.py", "to upgrade your role to 'member'", "a role, not a plan"),
    # Web app only: no tool creates a workspace, invites a member or picks slots.
    ("services/quota_service.py", "to own up to", "workspace creation"),
    ("services/quota_service.py", "add member slots to invite more", "member invitation"),
    ("utils/exceptions.py", "Upgrade a workspace, or delete one", "slot selection"),
    ("services/capacity_lock.py", "/workspace/settings/plan", "REST and emails; tools drop it"),
    # Not about a plan.
    ("services/workspace_slots.py", "alembic upgrade head", "a startup error"),
    ("services/capacity_purge.py", "resubscribed", "a log value"),
)


def _files() -> list[Path]:
    found: list[Path] = []
    for entry in _SCANNED:
        path = SRC / entry
        found.extend(sorted(path.rglob("*.py")) if path.is_dir() else [path])
    # Emails keep their texts and never reach a tool.
    return [path for path in found if "email_providers" not in path.parts]


def _string_literals(tree: ast.AST) -> Iterator[tuple[int, str]]:
    """Every string literal except docstrings; an f-string's fixed parts as one text."""
    skip: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            skip.add(id(node.value))
        elif isinstance(node, ast.JoinedStr):
            skip.update(id(part) for part in node.values)
            text = "".join(
                part.value
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
                else "{}"
                for part in node.values
            )
            yield node.lineno, text
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in skip:
            yield node.lineno, node.value


def _suggestions() -> Iterator[tuple[str, int, str]]:
    for path in _files():
        name = path.relative_to(SRC).as_posix()
        for line, text in _string_literals(ast.parse(path.read_text(encoding="utf-8"))):
            if _SUGGESTION.search(text):
                yield name, line, text


def test_no_tool_text_suggests_a_plan_upgrade() -> None:
    found = [
        f"src/{name}:{line}: {text[:200]!r}"
        for name, line, text in _suggestions()
        if not any(name == file and part in text for file, part, _ in _ALLOWED)
    ]
    assert not found, (
        "An MCP reply must not suggest a plan upgrade, a purchase or a re-subscription "
        "(#3328). Name the limit and what helps without one:\n" + "\n".join(found)
    )


def test_the_allowlist_has_no_stale_entry() -> None:
    texts = [(name, text) for name, _, text in _suggestions()]
    stale = [
        (file, part)
        for file, part, _ in _ALLOWED
        if not any(name == file and part in text for name, text in texts)
    ]
    assert not stale


@pytest.mark.parametrize(
    "text",
    [
        "Delete unused contexts or upgrade your plan.",
        "remove data or re-subscribe from the web UI.",
        "Requires a higher-tier plan.",
        "Choose which workspaces stay active, or add slots, at {}",
        "Requires the Pro plan.",
        "Requires an XL plan.",
        "This feature requires {} plan.",
        "Available on the {} plan and above.",
        "Switch to the {} plan.",
        "Requires the '{}' plan.",
        "Requires {} or higher.",
        "Requires at least the {} plan.",
        "Available on Pro and above.",
        "Available from the {} plan.",
        "Change your plan to continue.",
        "Renew your subscription.",
        "https://example.com/workspace/settings/plan",
        "see the plan page in the web UI",
        "the extra_analysis_runs addon raises it",
    ],
)
def test_the_pattern_finds_a_suggestion(text: str) -> None:
    assert _SUGGESTION.search(text)


def test_the_guard_reads_the_parts_of_an_f_string() -> None:
    tree = ast.parse("""def f(x):
    "upgrade the docstring"
    return f"Limit {x}. " f"Upgrade to {x} plan."
""")
    assert [text for _, text in _string_literals(tree)] == ["Limit {}. Upgrade to {} plan."]


def test_every_plan_refusal_text_is_neutral() -> None:
    """The built texts, with real plan names in them."""
    from config.plan_tiers import PLAN_ORDER, feature_denied_message, paused_message
    from mcp_server.tools._errors import _REFUSAL_HELP, _slot_help
    from services.plan_headroom import (
        DIMENSIONS,
        QuotaReading,
        headroom_notices,
        memory_cap_help,
        memory_cap_remedies,
        tool_neutral_help,
        turn_cap_remedies,
    )
    from utils.exceptions import CapacityLockedError, WorkspaceSlotSuspendedError

    texts = list(_REFUSAL_HELP.values())
    remedies = [*memory_cap_remedies(), *turn_cap_remedies()]
    for plan in (*PLAN_ORDER, None):
        texts += [feature_denied_message(plan, "resources"), paused_message(plan, "connectors")]
        for billing in (True, False):
            readings = {d: QuotaReading(uuid4(), 99, 100, plan) for d in DIMENSIONS}
            for notice in headroom_notices(readings, billing=billing):
                remedies += notice["remedies"]
                texts += [notice["help"], tool_neutral_help(notice) or ""]
    for count in (None, 3):
        texts.append(memory_cap_help(count, memory_cap_remedies()))
    locked = CapacityLockedError(
        memory_count=12,
        memory_limit=10,
        over_memories=2,
        used_bytes=0,
        storage_limit_bytes=1,
        over_bytes=0,
        cleanup_url="https://example.com/workspace/settings/plan",
    )
    outsider = CapacityLockedError.for_outsider()
    texts += [locked.message, locked.help_text, outsider.message, outsider.help_text]
    for slot in (
        WorkspaceSlotSuspendedError.for_owner("w", "https://example.com/profile/workspaces"),
        WorkspaceSlotSuspendedError.for_member("w"),
        WorkspaceSlotSuspendedError.for_outsider(),
    ):
        texts += [slot.message, _slot_help(slot)]

    assert set(remedies) <= {"cleanup", "wait", "admin"}
    assert [text for text in texts if _SUGGESTION.search(text)] == []


def test_a_text_about_trust_tiers_is_no_suggestion() -> None:
    assert not _SUGGESTION.search("Only a memory of the trusted tier and above is pinned.")


@pytest.mark.parametrize("feature", ["contexts", "members"])
def test_a_refusal_over_the_cap_says_what_helps(feature: str) -> None:
    """#1943: neither "not enabled" nor a delete that frees nothing."""
    from mcp_server.tools._errors import describe_tool_exception, paused_help
    from utils.exceptions import FeatureNotAvailableError

    exc = FeatureNotAvailableError("Paused.", feature=feature)
    body = json.loads(describe_tool_exception("remember", exc).response()[0].text)
    assert body["help"] == paused_help(exc)["help"]
    assert ("older than this one" if feature == "contexts" else "owner") in body["help"]
    assert paused_help(FeatureNotAvailableError("No.", feature="resources")) == {}
