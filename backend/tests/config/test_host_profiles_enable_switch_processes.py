"""Every process asks the same condition for an enabled host profile (#3421).

Run as subprocesses: the settings are built when the API is imported, when
``alembic/env.py`` runs and in the guard of each CLI command, and inside this
pytest process they are already cached.
"""

from __future__ import annotations

import json
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest

from tests.config.test_host_profiles_enable_switch import HOST, RULE, SECRETS, _entry
from tests.config.test_host_profiles_settings import _ENV_KEYS

_BACKEND = Path(__file__).resolve().parents[2]
_DROPPED = {*_ENV_KEYS, *SECRETS, "HOST_PROFILES_ALLOW_ENABLED", "ENVIRONMENT"}
#: What a process says when it got as far as the database.
_NO_DATABASE = ("Connect call failed", "Connection refused", "ConnectionRefusedError")

#: One price to write, so that the command below has something to do.
_PRICES = [
    {
        "provider": "self_hosted",
        "model": "example-model",
        "unit_type": "embedding_tokens",
        "price_per_unit": 0.02,
    }
]

_API = ["-c", "import api.main"]
_ALEMBIC = ["-m", "alembic", "current"]
_CLI = ["-m", "src.cli.sync_llm_pricing"]
PROCESSES = pytest.mark.parametrize("argv", [_API, _ALEMBIC, _CLI], ids=["api", "alembic", "cli"])


def _run(argv: list[str], **variables: str) -> subprocess.CompletedProcess[str]:
    env = {name: value for name, value in os.environ.items() if name not in _DROPPED}
    env |= {
        # Nothing listens on port 1.
        "DATABASE_URL": "postgresql+asyncpg://nobody:nobody@127.0.0.1:1/none",
        "ENV_FILE": str(_BACKEND / "nonexistent.env"),
        "PYTHONPATH": str(_BACKEND / "src"),
        "HOST_PROFILES": json.dumps([_entry()]),
        "HOST_PROFILES_ALLOW_ENABLED": "true",
        "AUDIT_HMAC_KEY": secrets.token_hex(32),
        "LLM_PRICING_OVERRIDES": json.dumps(_PRICES),
    }
    return subprocess.run(
        [sys.executable, *argv],
        cwd=_BACKEND,
        env=env | variables,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@PROCESSES
def test_without_an_environment_the_process_stops(argv: list[str]) -> None:
    result = _run(argv)
    assert result.returncode != 0
    assert f"HOST_PROFILES: entry 1 {RULE}" in result.stderr
    assert HOST not in result.stdout + result.stderr
    assert not any(text in result.stderr for text in _NO_DATABASE)
    if argv is _CLI:
        assert "Traceback" not in result.stderr


@PROCESSES
def test_with_every_condition_the_process_goes_on(argv: list[str]) -> None:
    result = _run(argv, ENVIRONMENT="staging")
    output = result.stdout + result.stderr
    assert "has an invalid 'enabled'" not in output
    if argv is _API:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0
        assert any(text in output for text in _NO_DATABASE), output
