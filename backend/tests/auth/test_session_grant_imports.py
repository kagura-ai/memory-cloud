"""The recovery CLI and the MCP endpoint import without a database URL (#3388).

The session store imports the grant module, and that one the access decision
and its models. Run in a fresh interpreter: this pytest process has the
settings and every module loaded already.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize(
    "module",
    [
        "cli.reset_password",
        "mcp_server.auth",
        "mcp_server.transport",
        "api.middleware.session",
        "auth.session",
        "auth.session_grant",
    ],
)
def test_the_module_imports_without_a_database_url(module: str, tmp_path: Path) -> None:
    env = {
        # No setting of this process, and no ``.env`` file.
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(BACKEND / "src"),
        "ENV_FILE": str(tmp_path / "nonexistent.env"),
    }
    code = f"import os\nassert 'DATABASE_URL' not in os.environ\nimport {module}\n"
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
