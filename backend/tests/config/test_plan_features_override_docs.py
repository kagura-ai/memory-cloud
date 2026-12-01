"""What the docs tell an operator about ``PLAN_<KEY>_FEATURES`` (#1559, #3076).

The override is parsed against the running release's ``KNOWN_FEATURES``; a
name that release does not know refuses to start it. So a feature name added
by a release (``user_fact_mark`` in v0.190.0) stops every earlier release
from starting while it stays in the environment, for example after a code
rollback. These tests pin that the docs list every known name, say when a new
name may be added and removed, and that the "Defaults shown" lines of
``.env.example`` are the code defaults (an operator who copies them must not
drop a feature silently).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from config.plan_tiers import (
    KNOWN_FEATURES,
    PLAN_BASIC,
    PLAN_FREE,
    PLAN_PRO,
    PLAN_PROMAX,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_DEPLOYMENT = _REPO_ROOT / "docs" / "deployment.md"
_ENV_EXAMPLE = _REPO_ROOT / ".env.example"

_CODE_DEFAULTS = {
    "FREE": PLAN_FREE.features,
    "BASIC": PLAN_BASIC.features,
    "PRO": PLAN_PRO.features,
    "PROMAX": PLAN_PROMAX.features,
}


def _section(text: str, heading: str) -> str:
    """The body of the markdown section ``heading`` up to the next heading of
    the same or a higher level (a ``#`` line inside a code fence is not one)."""
    level = len(heading.split(" ", 1)[0])
    start = text.index(heading + "\n")
    body: list[str] = []
    in_fence = False
    for line in text[start + len(heading) + 1 :].splitlines(keepends=True):
        if line.startswith("```"):
            in_fence = not in_fence
        elif not in_fence and re.match(rf"#{{1,{level}}} ", line):
            break
        body.append(line)
    return "".join(body)


def _one_line(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture(scope="module")
def override_section() -> str:
    return _section(
        _DEPLOYMENT.read_text(encoding="utf-8"),
        "### Feature set override (`PLAN_<KEY>_FEATURES`)",
    )


@pytest.fixture(scope="module")
def v0190_notes() -> str:
    return _section(
        _DEPLOYMENT.read_text(encoding="utf-8"),
        "### v0.190.0: the user-fact mark as a plan feature (#3076)",
    )


def test_override_section_lists_every_known_feature(override_section: str) -> None:
    listed = set(re.findall(r"`([a-z_]+)`", override_section))
    missing = sorted(KNOWN_FEATURES - listed)
    assert not missing, f"docs/deployment.md 'Feature set override' does not name {missing}"


def test_override_section_says_when_a_new_name_may_be_set(override_section: str) -> None:
    text = _one_line(override_section)
    assert "known features of the running release" in text
    assert "unknown to every earlier one, which then refuses to start" in text
    assert "remove it from the override before rolling back" in text


def test_override_example_keeps_the_basic_defaults(override_section: str) -> None:
    lines = re.findall(r"^PLAN_BASIC_FEATURES=(.+)$", override_section, flags=re.MULTILINE)
    assert len(lines) == 1
    example = {name.strip() for name in lines[0].split(",")}
    assert example <= KNOWN_FEATURES
    dropped = sorted(PLAN_BASIC.features - example)
    assert not dropped, f"the example says M keeps its defaults but drops {dropped}"


def test_v0190_notes_order_the_override_and_the_rollback(v0190_notes: str) -> None:
    text = _one_line(v0190_notes)
    overrides = text[text.index("3. **`PLAN_<KEY>_FEATURES` overrides**") :]
    overrides = overrides[: overrides.index("4. **Clients.**")]
    assert "only together with the v0.190.0 code or after it" in overrides
    assert "Keep the name out of the environment of every v0.189.0 process" in overrides

    rollback = text[text.index("5. **Rollback.**") :]
    assert "Remove `user_fact_mark` from every `PLAN_<KEY>_FEATURES` override first" in rollback
    assert "set the mode to `off` in the same rollback" in rollback
    assert "A code rollback needs nothing" not in text


def test_mark_section_names_the_order_of_the_override() -> None:
    text = _one_line(_DEPLOYMENT.read_text(encoding="utf-8"))
    start = text.index("A `PLAN_<KEY>_FEATURES` override replaces the whole feature set, so a tier")
    bullet = text[start : text.index("- To verify:", start)]
    assert "add it to an override only with the v0.190.0 code or after it" in bullet
    assert "remove it before rolling back to v0.189.0 or earlier" in bullet


def test_env_example_feature_lines_are_the_code_defaults() -> None:
    text = _ENV_EXAMPLE.read_text(encoding="utf-8")
    shown = dict(re.findall(r"^# PLAN_([A-Z]+)_FEATURES=(\S+)$", text, flags=re.MULTILINE))
    assert set(shown) == set(_CODE_DEFAULTS)
    for key, raw in shown.items():
        assert frozenset(raw.split(",")) == _CODE_DEFAULTS[key], f"PLAN_{key}_FEATURES"
    block = _one_line(text[: text.index("# PLAN_FREE_FEATURES=")][-800:])
    assert "refuses to boot every earlier release" in block
    assert "remove it before rolling back" in block
