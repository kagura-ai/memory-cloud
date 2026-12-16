"""#3215: the skills halve the single-fact summary floor in CJK, as the lint does.

The lint counts a CJK character as two, so a 25-character Japanese fact passes
SUMMARY_SHORT_THRESHOLD (50). A skill that says "50 or more" without halving it
for CJK makes an agent pad the summary.
"""

from __future__ import annotations

from pathlib import Path

from models.schemas import SUMMARY_SHORT_THRESHOLD

REPO_ROOT = Path(__file__).resolve().parents[3]
SKILLS = (
    "claude-skills/remember.md",
    "claude-skills/session-summary.md",
    "plugins/kagura-memory/skills/kagura-memory/SKILL.md",
)


def test_each_skill_gives_the_cjk_single_fact_floor():
    floor = f"{SUMMARY_SHORT_THRESHOLD} or more, {SUMMARY_SHORT_THRESHOLD // 2} in CJK"
    for rel in SKILLS:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert floor in text, rel
