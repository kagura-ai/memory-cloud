"""#3215 / #3227: the skills give the single-fact summary floor in CJK, as the lint does.

The lint counts a CJK character as two, and a mostly-CJK summary passes at
SUMMARY_SHORT_THRESHOLD_CJK (40), so a 20-character Japanese fact passes. A
skill that says "50 or more" without the CJK number makes an agent pad the
summary.
"""

from __future__ import annotations

from pathlib import Path

from models.schemas import SUMMARY_SHORT_THRESHOLD, SUMMARY_SHORT_THRESHOLD_CJK

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS = (
    "plugins/kagura-memory-claude/skills/remember/SKILL.md",
    "plugins/kagura-memory-claude/skills/session-summary/SKILL.md",
    "plugins/kagura-memory/skills/kagura-memory/SKILL.md",
)


def test_each_skill_gives_the_cjk_single_fact_floor():
    floor = f"{SUMMARY_SHORT_THRESHOLD} or more, {SUMMARY_SHORT_THRESHOLD_CJK // 2} in CJK"
    for rel in SKILLS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert floor in text, rel
