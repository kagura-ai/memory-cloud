# Claude Code turn hook fixtures (#3124)

`stop.json` is a `Stop` hook stdin payload with the fields a real Claude Code
2.1.337 Stop event carried (a headless probe): the common fields, `prompt_id`,
`stop_hook_active`, `last_assistant_message`, `background_tasks`,
`session_crons`. Its `prompt_id` is the background task's notification, so it
names the third turn. The tests point `transcript_path` at a copy of
`transcript.jsonl`.

`transcript.jsonl` is synthetic, shaped after the line kinds of real Claude
Code transcripts (keys only; no real content): prompts typed by the person
(`origin.kind == "human"`, `promptId`, `turnPosition`, a slash command among
them), assistant text, thinking and tool-use lines, tool results, `!` shell
input and output, a skill body and a peer message (`isMeta`), a sub-agent line
(`isSidechain`), a local command and its output (no `origin`), a compaction
summary, a background task's notification, a hook's attachment, a synthetic
and an API-error assistant line. Every text that must never be sent carries
`-CANARY`. It holds three turns.
