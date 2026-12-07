"""Transcript-read probe for the Claude ``Stop`` turn hook (#3124).

Skipped unless ``KAGURA_HOOK_BENCH=1``, like the guardrail latency probes. The
Stop handler reads its turn from the end of the transcript, so the time does
not grow with the session: in a synthetic 50 MB transcript, mostly tool output
as real ones are, the last turn and the first one are found well inside the
hook's 9 s budget (the last under 0.1 s, the first, a full scan, under 2 s).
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
                {
                    "type": "user",
                    "origin": {"kind": "human"},
                    "promptId": f"p-{turns}",
                    "message": {"content": f"q{turns}"},
                },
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


def test_finding_a_turn_in_a_50_mb_transcript_stays_under_the_gate(tmp_path: Path) -> None:
    path = tmp_path / "big.jsonl"
    total = _write_transcript(path)
    turns = load_turns()
    started = time.perf_counter()
    last = turns.find_turn(str(path), f"p-{total}", time.monotonic() + 9)
    tail_s = time.perf_counter() - started
    started = time.perf_counter()
    first = turns.find_turn(str(path), "p-1", time.monotonic() + 9)
    full_s = time.perf_counter() - started
    print(f"\n{path.stat().st_size / 1e6:.0f} MB: last turn {tail_s:.3f} s, first {full_s:.2f} s")
    assert last.user_text == f"q{total}" and first.user_text == "q1"
    assert tail_s < 0.1 and full_s < GATE_S
