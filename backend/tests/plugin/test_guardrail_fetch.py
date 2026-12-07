"""SessionStart fetch, cache write, freshness and refresh tests over a loopback stub (#1619).

The stub is an ``http.server`` on ``127.0.0.1:0`` recording every request. The
hook runs through the real ``hooks.json`` command under ``sh -c``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.plugin.conftest import (
    CANARY_KEY,
    CLAUDE_PLUGIN_JSON,
    CONTEXT_ID,
    STORE_AUTHORITY_LINE,
    PluginEnv,
    RunHook,
    StubServer,
    bash_pre,
    command_for,
    free_closed_port,
    item,
    memory_id,
    payload,
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX-only hook")
fcntl = pytest.importorskip("fcntl")


def _env(plugin_env: PluginEnv, url: str) -> dict[str, str]:
    return {**plugin_env.env, "CLAUDE_PLUGIN_OPTION_SERVER_URL": url}


def _start(plugin_env: PluginEnv, run_hook: RunHook, url: str, source: str = "startup") -> Any:
    return run_hook(payload("SessionStart", source=source), env=_env(plugin_env, url))


def _lock_is_free(lock: Any) -> bool:
    fd = os.open(lock, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


STANDARD = [
    item(1, "Run gh pr view first", "Bash|PowerShell", match=r"gh pr merge\b.*--delete-branch"),
    item(
        2,
        "ps hangs the tool",
        "Bash|PowerShell",
        match=r"\bps\b",
        action="block",
        authored_by_caller=True,
    ),
    item(
        3,
        "Wrapper hid the failure",
        "Bash",
        on="result",
        match=r"summarised",
        authored_by_caller=False,
    ),
]


# ---------------------------------------------------------------------------
# Request and cache shape
# ---------------------------------------------------------------------------


def test_request_shape_and_cache_bytes(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD, pinned=[item(9, "pinned invariant", "x", importance=0.9)])
    result = _start(plugin_env, run_hook, stub_server.url + "?profile=core")
    assert result.returncode == 0 and result.stderr == ""
    assert len(stub_server.requests) == 1
    req = stub_server.requests[0]
    assert req.path == "/mcp/w/00000000-0000-0000-0000-000000000000?profile=core"
    assert req.headers["Authorization"] == "Bearer " + CANARY_KEY
    assert req.headers["Content-Type"] == "application/json"
    assert req.headers["Accept"] == "application/json"
    assert req.headers["MCP-Protocol-Version"] == "2026-07-28"
    assert req.headers["Mcp-Method"] == "tools/call"
    assert req.headers["Mcp-Name"] == "load_guardrails"
    manifest = json.loads(CLAUDE_PLUGIN_JSON.read_text(encoding="utf-8"))
    assert req.headers["User-Agent"] == f"kagura-memory-plugin-hooks/{manifest['version']} (claude)"
    body = req.json
    assert body["jsonrpc"] == "2.0" and body["method"] == "tools/call"
    assert body["params"]["name"] == "load_guardrails"
    assert body["params"]["arguments"] == {"context_id": CONTEXT_ID, "max_chars": 100_000}
    assert body["params"]["_meta"]["io.modelcontextprotocol/protocolVersion"] == "2026-07-28"
    assert set(body["params"]) == {"name", "arguments", "_meta"}

    raw = plugin_env.cache_path.read_bytes()
    assert raw.endswith(b"\n") and b"\n" not in raw[:-1]
    cache = json.loads(raw)
    assert list(cache) == [
        "format",
        "context_id",
        "fetched_at",
        "version",
        "pinned",
        "tool_triggered",
        "index",
        "index_total_available",
        "context_name",  # #2690
    ]
    assert (
        cache["format"] == 1
        and cache["context_id"] == CONTEXT_ID
        and cache["version"] == "3f9c1a7b2d4e6f80"
    )
    assert cache["fetched_at"].endswith("Z")
    datetime.strptime(cache["fetched_at"], "%Y-%m-%dT%H:%M:%SZ")
    assert [t["memory_id"] for t in cache["tool_triggered"]] == [
        memory_id(1),
        memory_id(2),
        memory_id(3),
    ]
    assert list(cache["tool_triggered"][0]) == [
        "memory_id",
        "summary",
        "importance",
        "tool_trigger",
    ]
    assert list(cache["tool_triggered"][1]) == [
        "memory_id",
        "summary",
        "importance",
        "authored_by_caller",
        "tool_trigger",
    ]
    assert cache["tool_triggered"][1]["authored_by_caller"] is True
    assert cache["tool_triggered"][2]["authored_by_caller"] is False
    for entry in cache["tool_triggered"]:
        assert set(entry) <= {
            "memory_id",
            "summary",
            "importance",
            "authored_by_caller",
            "tool_trigger",
        }
        assert list(entry["tool_trigger"])[:2] == ["tool", "on"]
    assert list(cache["pinned"][0]) == ["memory_id", "summary", "importance"]
    assert oct(plugin_env.cache_path.stat().st_mode & 0o777) == "0o600"
    assert oct(plugin_env.guardrails_dir.stat().st_mode & 0o777) == "0o700"
    assert b"context_summary" not in raw and b"source_type" not in raw and b"created_at" not in raw

    context = result.specific["additionalContext"]
    assert context == (
        f"{STORE_AUTHORITY_LINE}\n"  # #2341
        f"Kagura Memory: 3 tool guardrails active for context {CONTEXT_ID} (fetched); "
        "the kagura-memory plugin hook delivers each at its matching tool call."
    )
    message = result.json["systemMessage"]
    assert message.startswith("kagura-memory guardrails: +3 new — ")
    assert f"{memory_id(3)[:8]} Wrapper hid the failure (by another member)" in message
    assert "(by another member)" not in message.split(memory_id(2)[:8])[1].split(";")[0]


def test_unchanged_version_rewrites_fetched_at_only(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    plugin_env.write_cache(
        json.loads(json.dumps(STANDARD)), fetched_at=datetime.now(UTC) - timedelta(days=8)
    )
    before = json.loads(plugin_env.cache_path.read_text())
    result = _start(plugin_env, run_hook, stub_server.url)
    assert len(stub_server.requests) == 1
    after = json.loads(plugin_env.cache_path.read_text())
    assert after["fetched_at"] != before["fetched_at"]
    assert after["tool_triggered"] == before["tool_triggered"]
    assert after["version"] == before["version"]
    assert "systemMessage" not in result.json
    # 8-day cache + unchanged version: a matching PreToolUse fires again (fetched_at advanced)
    assert (
        run_hook(bash_pre("ps"), env=_env(plugin_env, stub_server.url)).specific[
            "permissionDecision"
        ]
        == "deny"
    )


def test_diff_names_new_changed_removed(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    old = [item(1, "old summary one", "Bash"), item(2, "two", "Bash"), item(3, "three", "Bash")]
    plugin_env.write_cache(old, fetched_at=datetime.now(UTC) - timedelta(minutes=5), version="v1")
    new = [
        item(1, "new summary one " + "x" * 100, "Bash"),
        item(2, "two", "Bash"),
        item(4, "four", "Bash", authored_by_caller=False),
    ]
    stub_server.set_guardrails(new, version="v2")
    result = _start(plugin_env, run_hook, stub_server.url)
    message = result.json["systemMessage"]
    assert "+1 new, ~1 changed, -1 removed" in message
    assert f"{memory_id(4)[:8]} four (by another member)" in message
    assert f"{memory_id(1)[:8]} new summary one " + "x" * 64 in message
    assert f"{memory_id(3)[:8]} three" in message
    assert len(message) <= 1000


def test_truncated_list_is_reported(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD, truncated=True)
    result = _start(plugin_env, run_hook, stub_server.url)
    assert "list truncated at 50" in result.json["systemMessage"]


# ---------------------------------------------------------------------------
# Redirects and schemes
# ---------------------------------------------------------------------------


def test_redirect_is_never_followed(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, second_stub: StubServer
) -> None:
    second_stub.set_guardrails(STANDARD)
    stub_server.status = 302
    stub_server.raw_body = b""
    stub_server.extra_headers = {"Location": second_stub.url}
    plugin_env.write_cache(
        [item(7, "kept", "Bash")], fetched_at=datetime.now(UTC) - timedelta(hours=1), version="keep"
    )
    before = plugin_env.cache_path.read_bytes()
    result = _start(plugin_env, run_hook, stub_server.url)
    assert len(stub_server.requests) == 1
    assert second_stub.requests == []
    assert plugin_env.cache_path.read_bytes() == before
    assert "server unreachable, using cache from 1h" in result.json["systemMessage"]
    assert "1 tool guardrails active" in result.specific["additionalContext"]
    assert "(cached 1h)" in result.specific["additionalContext"]


def test_http_non_loopback_is_rejected_without_a_request(
    plugin_env: PluginEnv, run_hook: RunHook
) -> None:
    result = _start(plugin_env, run_hook, "http://example.test/mcp/w/x")
    assert result.json == {
        "systemMessage": "kagura-memory guardrails: server_url is missing or invalid — configure the plugin (/plugin → kagura-memory)"
    }
    assert not plugin_env.guardrails_dir.exists()


def test_http_loopback_works(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    result = _start(plugin_env, run_hook, stub_server.url.replace("127.0.0.1", "localhost"))
    assert len(stub_server.requests) == 1
    assert "3 tool guardrails active" in result.specific["additionalContext"]


@pytest.mark.parametrize(
    ("field", "value", "named"),
    [
        ("CLAUDE_PLUGIN_OPTION_CONTEXT_ID", "", "context_id"),
        ("CLAUDE_PLUGIN_OPTION_CONTEXT_ID", "not-a-uuid", "context_id"),
        ("CLAUDE_PLUGIN_OPTION_SERVER_URL", "ftp://example.test/x", "server_url"),
        ("CLAUDE_PLUGIN_OPTION_API_KEY", "", "api_key"),
    ],
)
def test_partial_or_invalid_config_prints_one_message_and_no_request(
    plugin_env: PluginEnv,
    run_hook: RunHook,
    stub_server: StubServer,
    field: str,
    value: str,
    named: str,
) -> None:
    stub_server.set_guardrails(STANDARD)
    env = _env(plugin_env, stub_server.url)
    if value:
        env[field] = value
    else:
        del env[field]
    result = run_hook(payload("SessionStart", source="startup"), env=env)
    assert result.json == {
        "systemMessage": f"kagura-memory guardrails: {named} is missing or invalid — configure the plugin (/plugin → kagura-memory)"
    }
    assert stub_server.requests == []
    assert run_hook(bash_pre("ps"), env=env).stdout == ""


def test_guardrails_param_warning(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    result = _start(plugin_env, run_hook, stub_server.url + "?guardrails=" + CONTEXT_ID)
    assert len(stub_server.requests) == 1
    assert (
        "this URL also requests the server digest (guardrails=<context>); set guardrails=off"
        in result.json["systemMessage"]
    )
    assert "3 tool guardrails active" in result.specific["additionalContext"]
    stub_server.requests.clear()
    plugin_env.cache_path.unlink()
    result = _start(plugin_env, run_hook, stub_server.url + "?guardrails=off")
    assert "?guardrails=" not in result.json.get("systemMessage", "")


# ---------------------------------------------------------------------------
# Failures and fallback
# ---------------------------------------------------------------------------


def test_hanging_server_returns_within_deadline(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.hang = True
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(hours=2))
    started = time.monotonic()
    result = _start(plugin_env, run_hook, stub_server.url)
    assert time.monotonic() - started < 4.5
    assert "using cache from 2h" in result.json["systemMessage"]
    assert "3 tool guardrails active" in result.specific["additionalContext"]


def test_server_down_with_fresh_and_stale_cache(plugin_env: PluginEnv, run_hook: RunHook) -> None:
    url = f"http://127.0.0.1:{free_closed_port()}/mcp/w/x"
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(hours=1))
    result = _start(plugin_env, run_hook, url)
    assert "server unreachable, using cache from 1h" in result.json["systemMessage"]
    assert "3 tool guardrails active" in result.specific["additionalContext"]
    assert (plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed").exists()

    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(hours=25))
    (plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed").unlink()
    result = _start(plugin_env, run_hook, url)
    assert result.json == {
        "systemMessage": "kagura-memory guardrails: server unreachable and no usable cache"
    }
    assert not plugin_env.cache_path.exists()
    assert (plugin_env.guardrails_dir / f"{CONTEXT_ID}.json.stale").exists()
    assert run_hook(bash_pre("ps"), env=_env(plugin_env, url)).stdout == ""


# A POST that reaches the host but not the MCP endpoint answers 404 / 405 — the site root
# is the usual mistake (#1649). "server unreachable" would send the user to the network.
@pytest.mark.parametrize("status", [404, 405])
def test_wrong_endpoint_names_server_url_instead_of_the_network(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, status: int
) -> None:
    stub_server.status = status
    stub_server.raw_body = b"<html>nope</html>"
    result = _start(plugin_env, run_hook, stub_server.url)
    message = result.json["systemMessage"]
    assert "server_url must be the MCP endpoint" in message
    assert "https://<host>/mcp" in message
    assert "/mcp/w/<workspace-id>" in message
    assert "not the site root" in message
    assert "server unreachable" not in message
    assert "no guardrails fetched and no usable cache" in message
    assert result.json.get("hookSpecificOutput") is None
    assert stub_server.url.split("/")[2] not in result.stdout


def test_wrong_endpoint_still_falls_back_to_a_usable_cache(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.status = 405
    stub_server.raw_body = b"<html>nope</html>"
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(hours=1))
    result = _start(plugin_env, run_hook, stub_server.url)
    message = result.json["systemMessage"]
    assert "server_url must be the MCP endpoint" in message
    assert "no guardrails fetched, using cache from 1h" in message
    assert "3 tool guardrails active" in result.specific["additionalContext"]
    assert plugin_env.cache_path.exists()


# The second session inside FAIL_MARKER_S takes the negative-cache branch and sends no
# request; the endpoint guidance must survive it, carried by the marker (#1649).
@pytest.mark.parametrize("status", [404, 405])
def test_wrong_endpoint_guidance_survives_the_negative_cache(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, status: int
) -> None:
    stub_server.status = status
    stub_server.raw_body = b"<html>nope</html>"
    marker = plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed"
    first = _start(plugin_env, run_hook, stub_server.url)
    assert "server_url must be the MCP endpoint" in first.json["systemMessage"]
    requests_after_first = len(stub_server.requests)
    assert marker.exists()
    assert oct(marker.stat().st_mode & 0o777) == "0o600"

    second = _start(plugin_env, run_hook, stub_server.url)
    assert len(stub_server.requests) == requests_after_first, "negative cache: no request"
    message = second.json["systemMessage"]
    assert "server_url must be the MCP endpoint" in message
    assert "no guardrails fetched and no usable cache" in message
    assert "server unreachable" not in message
    assert oct(marker.stat().st_mode & 0o777) == "0o600"


def test_old_format_empty_marker_reads_as_the_generic_failure(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    # A marker written by the previous version is empty: it must still block the fetch
    # and read as the generic "server unreachable" case.
    marker = plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed"
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker.write_text("")
    os.chmod(marker, 0o600)
    result = _start(plugin_env, run_hook, stub_server.url)
    assert stub_server.requests == []
    assert result.json == {
        "systemMessage": "kagura-memory guardrails: server unreachable and no usable cache"
    }


def test_generic_failure_clears_a_recorded_endpoint_stage(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    marker = plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed"
    stub_server.status = 404
    stub_server.raw_body = b"<html>nope</html>"
    _start(plugin_env, run_hook, stub_server.url)
    assert marker.read_bytes() == b"http 404"
    old = time.time() - 120
    os.utime(marker, (old, old))  # expired: the next session fetches again
    stub_server.status = 401
    stub_server.raw_body = b'{"error":"unauthorized"}'
    _start(plugin_env, run_hook, stub_server.url)
    assert marker.read_bytes() == b""
    assert oct(marker.stat().st_mode & 0o777) == "0o600"
    result = _start(plugin_env, run_hook, stub_server.url)
    assert "server unreachable and no usable cache" in result.json["systemMessage"]
    assert "server_url must be the MCP endpoint" not in result.json["systemMessage"]


@pytest.mark.parametrize("status", [404, 401])
def test_marker_write_never_follows_a_symlink(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, tmp_path: Path, status: int
) -> None:
    # The marker now carries content, so writing it truncates: a symlink in its place must
    # not turn that into a truncation (or a stage write) of whatever the link points at.
    victim = tmp_path / "victim.txt"
    victim.write_bytes(b"keep me")
    marker = plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed"
    marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    old = time.time() - 120
    os.symlink(victim, marker)
    os.utime(victim, (old, old))  # the link's target is stale: the session fetches
    stub_server.status = status
    stub_server.raw_body = b"<html>nope</html>"
    result = _start(plugin_env, run_hook, stub_server.url)
    assert result.json is not None and "systemMessage" in result.json  # still fails open
    assert victim.read_bytes() == b"keep me"
    assert marker.is_symlink()


def test_other_http_errors_keep_the_unreachable_wording(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.status = 401
    stub_server.raw_body = b'{"error":"unauthorized"}'
    result = _start(plugin_env, run_hook, stub_server.url)
    assert result.json == {
        "systemMessage": "kagura-memory guardrails: server unreachable and no usable cache"
    }


@pytest.mark.parametrize(
    "shape",
    ["isError", "jsonrpc_error", "http500", "not_json", "format2", "status_error", "unknown_tool"],
)
def test_bad_responses_are_failures_and_leave_the_cache_alone(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, shape: str
) -> None:
    from tests.plugin.conftest import load_guardrails_response

    if shape == "isError":
        env = load_guardrails_response(STANDARD)
        env["result"]["isError"] = True
        stub_server.response = env
    elif shape == "jsonrpc_error":
        stub_server.response = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32601, "message": "unknown"},
        }
    elif shape == "unknown_tool":
        stub_server.response = {
            "jsonrpc": "2.0",
            "id": 1,
            "error": {"code": -32602, "message": "Unknown tool"},
        }
    elif shape == "http500":
        stub_server.status = 500
        stub_server.raw_body = json.dumps({"echo": "Bearer " + CANARY_KEY}).encode()
    elif shape == "not_json":
        stub_server.raw_body = b"<html>nope</html>"
    elif shape == "format2":
        stub_server.set_guardrails(STANDARD, fmt=2)
    elif shape == "status_error":
        stub_server.set_guardrails(STANDARD, status="error")
    plugin_env.write_cache(
        [item(7, "kept", "Bash")],
        fetched_at=datetime.now(UTC) - timedelta(minutes=10),
        version="keep",
    )
    before = plugin_env.cache_path.read_bytes()
    result = _start(plugin_env, run_hook, stub_server.url)
    assert plugin_env.cache_path.read_bytes() == before
    assert "server unreachable, using cache from 10m" in result.json["systemMessage"]
    assert CANARY_KEY not in result.stdout + result.stderr
    assert stub_server.url.split("/")[2] not in result.stdout


def test_fetch_failed_marker_suppresses_retries_for_60s(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    plugin_env.guardrails_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    (plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed").write_text("")
    result = _start(plugin_env, run_hook, stub_server.url)
    assert stub_server.requests == []
    assert "no usable cache" in result.json["systemMessage"]
    old = time.time() - 120
    os.utime(plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed", (old, old))
    _start(plugin_env, run_hook, stub_server.url)
    assert len(stub_server.requests) == 1
    assert not (plugin_env.guardrails_dir / f"{CONTEXT_ID}.fetch-failed").exists()


@pytest.mark.parametrize("source", ["startup", "resume", "clear", "compact", "fork"])
def test_fresh_cache_means_zero_requests_for_every_source(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, source: str
) -> None:
    stub_server.set_guardrails(STANDARD)
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(seconds=10))
    result = _start(plugin_env, run_hook, stub_server.url, source=source)
    assert stub_server.requests == []
    context = result.specific["additionalContext"]
    assert "3 tool guardrails active" in context
    # The cache was written 10 s ago to whole-second precision; the hook adds the dropped
    # fraction and its own start-up, so the printed age is 10 s or a little more. It is
    # never 60 s: that would have meant a refetch, and the request list above is empty.
    age = re.search(r"\(cached (\d+)s\)", context)
    assert age is not None, context
    assert 10 <= int(age.group(1)) < 60, context


def test_cache_older_than_60s_is_refetched(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(seconds=90))
    _start(plugin_env, run_hook, stub_server.url, source="resume")
    assert len(stub_server.requests) == 1


def test_skipped_items_are_named(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    bad = item(8, "bad", "Bash", match="(unclosed")
    stub_server.set_guardrails(STANDARD + [bad])
    result = _start(plugin_env, run_hook, stub_server.url)
    assert "3 tool guardrails active" in result.specific["additionalContext"]
    assert (
        f"1 skipped ({memory_id(8)[:8]}) — pattern unsupported by this client"
        in result.json["systemMessage"]
    )


def test_session_start_without_guardrails_prints_only_the_rule(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """#2341: a fetched context with no guardrails and no index gets the
    store-is-the-authority line and nothing else."""
    stub_server.set_guardrails([])
    result = _start(plugin_env, run_hook, stub_server.url)
    assert result.json is not None
    assert result.json["hookSpecificOutput"]["additionalContext"] == STORE_AUTHORITY_LINE
    assert "systemMessage" not in result.json
    assert plugin_env.cache_path.exists()


# ---------------------------------------------------------------------------
# --refresh
# ---------------------------------------------------------------------------


def test_refresh_writes_cache_and_prints_nothing(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    stub_server.set_guardrails(STANDARD)
    body = payload(
        "PostToolUse", tool_name="mcp__kagura-memory__remember", tool_input={}, tool_response={}
    )
    result = run_hook(body, env=_env(plugin_env, stub_server.url), refresh=True)
    assert result.returncode == 0 and result.stdout == "" and result.stderr == ""
    assert len(stub_server.requests) == 1
    assert json.loads(plugin_env.cache_path.read_text())["version"] == "3f9c1a7b2d4e6f80"
    lock = plugin_env.state_dir / f"refresh-{CONTEXT_ID}.lock"
    assert lock.exists() and lock.stat().st_mode & 0o077 == 0, "the lock file stays, 0600"
    assert _lock_is_free(lock), "released when the hook exits"


def test_concurrent_refreshes_are_coalesced(plugin_env: PluginEnv, stub_server: StubServer) -> None:
    stub_server.set_guardrails(STANDARD)
    stub_server.delay = 0.5  # keep the first fetch in flight while the burst arrives
    command = command_for("PostToolUse", refresh=True)
    env = _env(plugin_env, stub_server.url)
    plugin_env.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    # An old lock file nobody holds (a crashed holder) is what the six contenders
    # find: with a path-based takeover two of them could both "win" it.
    lock = plugin_env.state_dir / f"refresh-{CONTEXT_ID}.lock"
    lock.write_text("")
    old = time.time() - 60
    os.utime(lock, (old, old))
    body = json.dumps(
        payload(
            "PostToolUse", tool_name="mcp__kagura-memory__remember", tool_input={}, tool_response={}
        )
    ).encode()

    def run(_: int) -> int:
        return subprocess.run(
            ["sh", "-c", command],
            input=body,
            capture_output=True,
            cwd=plugin_env.project_dir,
            env=env,
            check=False,
        ).returncode

    with ThreadPoolExecutor(max_workers=6) as pool:
        codes = list(pool.map(run, range(6)))
    assert codes == [0] * 6
    # The flock coalesces the burst: the holder fetches; the others leave a "refresh
    # wanted" mark and exit, and the holder fetches once more for them (#3126) - a
    # write during the first fetch is not left out. Never one request per contender.
    assert 1 <= len(stub_server.requests) <= 3, len(stub_server.requests)
    assert os.stat(lock).st_ino == lock.stat().st_ino and _lock_is_free(lock)
    assert json.loads(plugin_env.cache_path.read_text())["version"] == "3f9c1a7b2d4e6f80"


def test_refresh_lock_is_a_live_flock_not_a_file_age(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """An old unheld file is no lock; a held file is one however old it is; the hook
    never unlinks or replaces the file, so a holder's lock cannot be removed under it."""
    stub_server.set_guardrails(STANDARD)
    plugin_env.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = plugin_env.state_dir / f"refresh-{CONTEXT_ID}.lock"
    body = payload(
        "PostToolUse", tool_name="mcp__kagura-memory__remember", tool_input={}, tool_response={}
    )
    env = _env(plugin_env, stub_server.url)
    old = time.time() - 60
    lock.write_text("")
    os.utime(lock, (old, old))
    run_hook(body, env=env, refresh=True)
    assert len(stub_server.requests) == 1, "an aged file nobody holds does not block"
    # Hold the lock from here, with the mtime the previous protocol called stale.
    plugin_env.write_cache(STANDARD)  # older than the 5 s minimum age again
    fd = os.open(lock, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    os.utime(lock, (old, old))
    try:
        result = run_hook(body, env=env, refresh=True)
        assert result.returncode == 0 and result.stdout == ""
        assert len(stub_server.requests) == 1, "a held lock is honoured however old the file"
        assert os.fstat(fd).st_ino == os.stat(lock).st_ino, "neither unlinked nor replaced"
    finally:
        os.close(fd)
    plugin_env.write_cache(STANDARD)
    run_hook(body, env=env, refresh=True)
    assert len(stub_server.requests) == 2, "released: the next refresh goes through"


# ---------------------------------------------------------------------------
# Canary: the key and the host never leave the hook
# ---------------------------------------------------------------------------


def _all_bytes_under(root: Any) -> bytes:
    chunks = []
    for path in root.rglob("*"):
        if path.is_file():
            chunks.append(path.read_bytes())
    return b"\n".join(chunks)


def test_canary_never_leaks_on_any_error_path(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer, tmp_path: Any
) -> None:
    host = "127.0.0.1"
    stub_server.status = 500
    stub_server.raw_body = json.dumps({"echo": "Bearer " + CANARY_KEY}).encode()
    outputs = []
    env = _env(plugin_env, stub_server.url)
    outputs.append(run_hook(payload("SessionStart", source="startup"), env=env))
    stub_server.raw_body = b"garbage"
    stub_server.status = 200
    outputs.append(run_hook(payload("SessionStart", source="startup"), env=env))
    closed = _env(plugin_env, f"http://{host}:{free_closed_port()}/mcp")
    outputs.append(run_hook(payload("SessionStart", source="startup"), env=closed))
    plugin_env.guardrails_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    plugin_env.cache_path.write_text("{malformed", encoding="utf-8")
    os.chmod(plugin_env.cache_path, 0o600)
    outputs.append(run_hook(bash_pre("ps"), env=env))
    plugin_env.write_cache([item(2, "s", "Bash", match="ps", action="block")])
    if os.geteuid() != 0:
        plugin_env.state_dir.mkdir(mode=0o500, exist_ok=True)
        outputs.append(run_hook(bash_pre("ps"), env=env))
        os.chmod(plugin_env.state_dir, 0o700)
    outputs.append(
        run_hook(
            json.dumps(bash_pre("ps " + "x" * (4 * 1024 * 1024 + 1))), env=env, event="PreToolUse"
        )
    )
    for result in outputs:
        assert result.returncode == 0
        assert CANARY_KEY not in result.stdout and CANARY_KEY not in result.stderr
        assert f"{host}:{stub_server.port}" not in result.stdout + result.stderr
    everything = _all_bytes_under(plugin_env.root)
    assert CANARY_KEY.encode() not in everything
    assert stub_server.url.encode() not in everything


# ---------------------------------------------------------------------------
# #3126: a write after the cached fetch started always leads to a fetch
# ---------------------------------------------------------------------------


def _remember_body() -> dict[str, Any]:
    return payload(
        "PostToolUse", tool_name="mcp__kagura-memory__remember", tool_input={}, tool_response={}
    )


def _cached_ids(plugin_env: PluginEnv) -> list[str]:
    cache = json.loads(plugin_env.cache_path.read_text(encoding="utf-8"))
    return [entry["memory_id"] for entry in cache["tool_triggered"]]


def test_two_writes_three_seconds_apart_both_reach_the_cache(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """The first write's refresh fetched G1; the second write, 3 s later, adds G2. The
    cache is younger than the old 5 s debounce, but it was fetched before the second
    write, so the second refresh fetches."""
    env = _env(plugin_env, stub_server.url)
    g1 = item(1, "first guardrail", "Bash", match="one")
    g2 = item(2, "second guardrail", "Bash", match="two")
    stub_server.set_guardrails([g1], version="v1")
    run_hook(_remember_body(), env=env, refresh=True)
    assert _cached_ids(plugin_env) == [memory_id(1)]
    # The first refresh's fetch happened 3 s ago; the second write happens now.
    plugin_env.write_cache([g1], fetched_at=datetime.now(UTC) - timedelta(seconds=3))
    stub_server.set_guardrails([g1, g2], version="v2")
    result = run_hook(_remember_body(), env=env, refresh=True)
    assert result.returncode == 0 and result.stdout == ""
    assert _cached_ids(plugin_env) == [memory_id(1), memory_id(2)]


@pytest.mark.parametrize(
    ("fetched_at", "trigger", "now", "needed"),
    [
        (99.0, 100.0, 100.5, True),  # fetched before the write: fetch
        (100.0, 100.0, 100.5, False),  # fetched after the write began: holds it
        (100.0, 99.5, 100.5, False),
        (200.0, 100.0, 100.5, True),  # #3126: in the future (clock stepped back): stale
    ],
)
def test_refresh_needed_compares_the_write_with_the_fetch(
    hook_module: Any, fetched_at: float, trigger: float, now: float, needed: bool
) -> None:
    assert hook_module.refresh_needed(fetched_at, trigger, now) is needed


def test_a_cache_fetched_in_the_future_does_not_stop_the_refresh(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """A clock stepped back leaves a fetched_at in the future (accepted up to 300 s):
    the refresh fetches anyway."""
    stub_server.set_guardrails(STANDARD, version="fresh")
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) + timedelta(seconds=120))
    run_hook(_remember_body(), env=_env(plugin_env, stub_server.url), refresh=True)
    assert len(stub_server.requests) == 1
    assert json.loads(plugin_env.cache_path.read_text())["version"] == "fresh"


def test_a_refresh_for_another_context_is_not_swallowed(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """The lock and the mark are per context: context B's refresh fetches while a
    refresh for context A holds A's lock."""
    from tests.plugin.conftest import OTHER_CONTEXT_ID

    stub_server.set_guardrails(STANDARD)
    plugin_env.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock_a = plugin_env.state_dir / f"refresh-{CONTEXT_ID}.lock"
    legacy = plugin_env.state_dir / "refresh.lock"
    fds = []
    for path in (lock_a, legacy):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fds.append(fd)
    try:
        env = {
            **_env(plugin_env, stub_server.url),
            "CLAUDE_PLUGIN_OPTION_CONTEXT_ID": OTHER_CONTEXT_ID,
        }
        result = run_hook(_remember_body(), env=env, refresh=True)
        assert result.returncode == 0 and result.stdout == ""
    finally:
        for fd in fds:
            os.close(fd)
    assert len(stub_server.requests) == 1
    assert (plugin_env.guardrails_dir / f"{OTHER_CONTEXT_ID}.json").exists()


def test_session_start_does_not_overwrite_a_newer_cache(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """SessionStart fetches without the refresh lock; a refresh that wrote newer data
    while SessionStart's fetch was in flight keeps its cache."""
    import threading

    stub_server.set_guardrails(STANDARD, version="old")
    stub_server.delay = 1.0
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(minutes=5))

    def newer_refresh() -> None:
        threading.Event().wait(0.5)
        plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC), version="newer")

    writer = threading.Thread(target=newer_refresh)
    writer.start()
    _start(plugin_env, run_hook, stub_server.url)
    writer.join()
    assert json.loads(plugin_env.cache_path.read_text())["version"] == "newer"


def test_session_start_honours_a_refresh_left_wanted(
    plugin_env: PluginEnv, run_hook: RunHook, stub_server: StubServer
) -> None:
    """A refresh asked for after the cache was fetched (a mark nobody fetched for) makes
    SessionStart fetch although the cache is under a minute old. The mark's time is
    read from its content, not from the file's mtime."""
    stub_server.set_guardrails(STANDARD, version="fresh")
    plugin_env.write_cache(STANDARD, fetched_at=datetime.now(UTC) - timedelta(seconds=10))
    plugin_env.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    mark = plugin_env.state_dir / f"refresh-{CONTEXT_ID}.wanted"
    mark.write_text(json.dumps({"at": time.time() - 5}), encoding="utf-8")
    os.chmod(mark, 0o600)
    old = time.time() - 3600
    os.utime(mark, (old, old))  # an mtime that says nothing (1 s or skewed clocks)
    _start(plugin_env, run_hook, stub_server.url)
    assert len(stub_server.requests) == 1
    assert json.loads(plugin_env.cache_path.read_text())["version"] == "fresh"


def test_name_resolution_is_bounded_by_the_deadline(
    hook_module: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """getaddrinfo is not bounded by a socket timeout; the fetch gives it the deadline."""
    import socket

    def slow(*_args: Any, **_kwargs: Any) -> Any:
        time.sleep(3)
        raise OSError("too late")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    url = hook_module.parse_server_url("https://slow-resolver.example/mcp")
    started = time.monotonic()
    raw, stage = hook_module.post_tools_call(url, "Bearer x", "load_guardrails", {}, "ua", 0.5)
    elapsed = time.monotonic() - started
    assert raw is None and stage in ("dns", "connect")
    assert elapsed < 1.5, elapsed


def test_concurrent_claude_refreshes_end_with_the_later_write(
    plugin_env: PluginEnv, stub_server: StubServer
) -> None:
    """Refresh A is fetching (the server answers after 1 s with G1 only) when a second
    write adds G2 and its refresh B finds A holding the lock. B leaves a "refresh wanted"
    mark; A, done, sees it is newer than its fetch and fetches again: G2 is cached."""
    import threading

    g1 = item(1, "first guardrail", "Bash", match="one")
    g2 = item(2, "second guardrail", "Bash", match="two")
    from tests.plugin.conftest import load_guardrails_response

    second_write = threading.Event()

    def respond(_request: Any) -> tuple[int, Any]:
        if not second_write.is_set():
            threading.Event().wait(1.0)
            return 200, load_guardrails_response([g1], version="v1")
        return 200, load_guardrails_response([g1, g2], version="v2")

    stub_server.responder = respond
    command = command_for("PostToolUse", refresh=True)
    env = _env(plugin_env, stub_server.url)
    body = json.dumps(_remember_body()).encode()
    first = subprocess.Popen(
        ["sh", "-c", command],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=plugin_env.project_dir,
        env=env,
    )
    first.stdin.write(body)  # type: ignore[union-attr]
    first.stdin.close()  # type: ignore[union-attr]
    deadline = time.monotonic() + 5
    while not stub_server.requests and time.monotonic() < deadline:
        time.sleep(0.02)
    assert stub_server.requests, "refresh A is fetching"
    second_write.set()  # the second write is committed; its refresh starts now
    second = subprocess.run(
        ["sh", "-c", command],
        input=body,
        capture_output=True,
        cwd=plugin_env.project_dir,
        env=env,
        check=False,
    )
    assert second.returncode == 0 and second.stdout == b""
    assert first.wait(timeout=20) == 0
    assert first.stdout.read() == b""  # type: ignore[union-attr]
    assert _cached_ids(plugin_env) == [memory_id(1), memory_id(2)]
