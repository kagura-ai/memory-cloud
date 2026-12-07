# Codex turn hook fixtures (#3124)

Synthetic stdin payloads shaped after `codex-rs/hooks/schema/generated/` at
`rust-v0.145.0`: `session-start`, `user-prompt-submit` and `stop`
`.command.input.schema.json` (every required field: the common fields, plus
`source`, `turn_id` and `prompt`, or `turn_id`, `stop_hook_active` and
`last_assistant_message`). They live in their own folder so the guardrail
tests' fixture loop (`../*.json`, tool events only) does not pick them up.
