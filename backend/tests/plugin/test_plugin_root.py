"""The Claude Code plugin is one self-contained directory (#3293).

Installing it copies ``plugins/kagura-memory-claude/`` only, so nothing in it may
reach outside, and the Python it shares with the Codex plugin is a copy that has
to stay byte-identical. The Codex files stay in their own root: Claude Code loads
``hooks/hooks.json`` and ``skills/`` of a plugin root whatever the manifest says.
"""

from __future__ import annotations

import json
import re

import pytest

from tests.plugin.conftest import CLAUDE_PLUGIN_ROOT, REPO_ROOT

CODEX_PLUGIN_ROOT = REPO_ROOT / "plugins" / "kagura-memory"
SHARED = ("hooks/kagura_guardrails.py", "hooks/_turns.py", "scripts/kagura_digest.py")
SKILL_FILES = sorted(CLAUDE_PLUGIN_ROOT.glob("skills/*/*.md"))


def test_the_marketplace_installs_the_plugin_directory_only() -> None:
    marketplace = json.loads(
        (REPO_ROOT / ".claude-plugin" / "marketplace.json").read_text(encoding="utf-8")
    )
    (entry,) = marketplace["plugins"]
    assert entry["name"] == "kagura-memory"
    assert (REPO_ROOT / entry["source"]).resolve() == CLAUDE_PLUGIN_ROOT
    assert not (REPO_ROOT / ".claude-plugin" / "plugin.json").exists()


@pytest.mark.parametrize("relative", SHARED)
def test_the_shared_python_is_byte_identical(relative: str) -> None:
    source = (CODEX_PLUGIN_ROOT / relative).read_bytes()
    assert (CLAUDE_PLUGIN_ROOT / relative).read_bytes() == source, "run `make plugin-sync`"


def test_the_plugin_holds_no_codex_file_and_stays_small() -> None:
    files = [
        path
        for path in CLAUDE_PLUGIN_ROOT.rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    ]
    assert not [path for path in files if path.is_symlink() or "codex" in path.name.lower()]
    assert sum(path.stat().st_size for path in files) < 1_000_000


@pytest.mark.parametrize("path", SKILL_FILES, ids=lambda path: f"{path.parent.name}/{path.name}")
def test_plugin_root_references_resolve_inside_the_plugin(path) -> None:
    text = path.read_text(encoding="utf-8")
    for relative in re.findall(r"(?:\$\{CLAUDE_PLUGIN_ROOT\}|<plugin root>)/([\w./-]+)", text):
        assert (CLAUDE_PLUGIN_ROOT / relative).is_file(), relative
    for relative in re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([\w./-]+)", text):
        assert (path.parent / relative).is_file(), relative
