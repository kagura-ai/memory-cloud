"""When CI runs: nothing on a draft pull request, and a short backend-unit run
for a pull request that changes only the frontend and the docs."""

from __future__ import annotations

import importlib.util

import pytest
import yaml

from tests.ci.test_pytest_timeouts import CI_YML

pytestmark = pytest.mark.skipif(
    not CI_YML.is_file(),
    reason="not a repository checkout (e.g. tests mounted into the api container)",
)

_REPO_ROOT = CI_YML.parents[2]
_NOT_DRAFT = "github.event.pull_request.draft != true"


def _workflow() -> dict:
    return yaml.safe_load(CI_YML.read_text(encoding="utf-8"))


def test_marking_a_pull_request_ready_starts_the_run() -> None:
    # YAML 1.1 reads the key `on` as true.
    types = _workflow()[True]["pull_request"]["types"]
    assert set(types) == {"opened", "synchronize", "reopened", "ready_for_review"}


def test_no_job_runs_on_a_draft() -> None:
    """A job is skipped with a job it needs, unless its `if` asks for a status."""
    jobs = _workflow()["jobs"]
    for name, job in jobs.items():
        condition = str(job.get("if", ""))
        if "needs" not in job:
            assert condition == _NOT_DRAFT, name
        elif name == "backend-unit":  # runs in full when detect-changes failed
            assert condition == f"${{{{ !cancelled() && {_NOT_DRAFT} }}}}"
        else:
            assert not any(f in condition for f in ("always()", "cancelled()", "failure()")), name


def test_backend_unit_runs_exactly_one_of_its_two_test_steps() -> None:
    job = _workflow()["jobs"]["backend-unit"]
    assert job["needs"] == ["detect-changes"]
    output = "needs.detect-changes.outputs.backend-unit"
    conditions = [s["if"] for s in job["steps"] if "pytest" in s.get("run", "")]
    assert conditions == [f"${{{{ {output} == 'false' }}}}", f"${{{{ {output} != 'false' }}}}"]


def test_only_frontend_docs_and_root_markdown_shorten_the_run() -> None:
    job = _workflow()["jobs"]["detect-changes"]
    (step,) = [s for s in job["steps"] if s.get("id") == "beyond-text"]
    assert step["with"]["predicate-quantifier"] == "every"
    assert yaml.safe_load(step["with"]["filters"]) == {
        "backend-unit": ["**", "!frontend/**", "!docs/**", "!*.md"]
    }


def test_the_short_run_holds_the_tests_that_read_those_files() -> None:
    script = _REPO_ROOT / ".github" / "scripts" / "pytest_text_tests.py"
    spec = importlib.util.spec_from_file_location("pytest_text_tests", script)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    picked = module.select(_REPO_ROOT / "backend")
    assert {
        "tests/api/test_user_facts_lane_caps.py",
        "tests/mcp_server/test_tool_count_docs.py",
        "tests/test_docs_session_cookie_name.py",
        "tests/test_release_version_lockstep.py",
        "tests/utils/test_user_prefs.py",
    } <= set(picked)
    assert not [p for p in picked if p.startswith(("tests/integration/", "tests/e2e/"))]
