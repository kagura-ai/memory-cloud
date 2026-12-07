# Codex turn hook fixtures (#3124)

Synthetic stdin payloads shaped after `codex-rs/hooks/schema/generated/`
`user-prompt-submit.command.input.schema.json` and `stop.command.input.schema.json`
(every required field: the common fields, `turn_id`, and `prompt` or
`stop_hook_active` / `last_assistant_message`). They live in their own folder so
the guardrail tests' fixture loop (`../*.json`, tool events only) does not
pick them up.
