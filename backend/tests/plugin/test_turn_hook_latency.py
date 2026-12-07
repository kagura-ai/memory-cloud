"""Transcript-read probe for the Claude ``Stop`` turn hook (#3124).

Skipped unless ``KAGURA_HOOK_BENCH=1``, like the guardrail latency probes. The
Stop handler is async, so it never delays the user; the probe keeps its
transcript scan (the whole file, every Stop) well inside the hook's 9 s
budget on a large session: a synthetic 50 MB transcript, mostly tool output
as real ones are, must be read in under 2 s.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from tests.plugin.test_turn_hooks_claude import load_turns

pytestmark = pytest.mark.skipif(
    os.environ.get("KAGURA_HOOK_BENCH") != "1", reason="set KAGURA_HOOK_BENCH=1 to run the probe"
)

TARGET_BYTES = 50 * 1024 * 1024
GATE_S = 2.0


def _write_transcript(path: Path) -> int:
    turns = 0
    blob = "x" * 4000
    with path.open("w", encoding="utf-8") as fh:
        while fh.tell() < TARGET_BYTES:
            turns += 1
            lines = [
                {"type": "user", "origin": {"kind": "human"}, "message": {"content": f"q{turns}"}},
                {"type": "assistant", "message": {"content": [{"type": "text", "text": "ok"}]}},
                {
                    "type": "assistant",
                    "message": {"content": [{"type": "tool_use", "input": blob}]},
                },
                {
                    "type": "user",
                    "message": {"content": [{"type": "tool_result", "content": blob}]},
                },
                {"type": "api-request-blob", "body": blob},
                {"type": "attachment", "attachment": {"content": blob}},
            ]
            for line in lines:
                fh.write(json.dumps(line) + "\n")
    return turns


def test_reading_a_50_mb_transcript_stays_under_the_gate(tmp_path: Path) -> None:
    path = tmp_path / "big.jsonl"
    expected = _write_transcript(path)
    turns = load_turns()
    started = time.perf_counter()
    read = turns.read_claude_turns(str(path))
    elapsed = time.perf_counter() - started
    print(f"\nread {path.stat().st_size / 1e6:.0f} MB, {expected} turns in {elapsed:.2f} s")
    assert read is not None and len(read) == expected
    assert elapsed < GATE_S
