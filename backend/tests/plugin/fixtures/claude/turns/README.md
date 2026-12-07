# Claude Code turn hook fixtures (#3124)

`stop.json` is a `Stop` hook stdin payload with the fields the Claude Code hooks
reference lists for the event (common fields plus `stop_hook_active`,
`last_assistant_message`, `background_tasks`, `session_crons`); the tests point
`transcript_path` at a copy of `transcript.jsonl`.

`transcript.jsonl` is a synthetic transcript shaped after the line kinds of real
Claude Code transcripts: prompts typed by the person (`origin.kind == "human"`,
a slash command among them), assistant text, thinking and tool-use lines, tool
results, a skill body and a peer message (`isMeta`), a sub-agent line
(`isSidechain`), a local command and its output (no `origin`), a compaction
summary, a background task's notification, a hook's attachment, a synthetic
and an API-error assistant line. Every text that must never be sent carries
`-CANARY`. It holds three turns.
