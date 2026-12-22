# Session start on an older server

Read this only when `session-start` sends you here. The rules of its step 1 for reading a reply, and its step 3 template, still apply.

## `bootstrap` is listed, but not `format`

Also the path when the index call answered `error: invalid_argument` or `validation_error` naming `format` or `max_chars`. Call it once, and never try a third time:

```
bootstrap(context_id=..., since="7d")
```

The reply is the full shape: `summary` and `trigger` are whole, and `instructions` repeats the text `get_context_info` returns. When a component says `truncated: true` and the rest matters, call the standalone tool (`load_pinned`, `recall_upcoming`, `changes_since`).

## No `bootstrap` in the tool list

Read the same lanes one by one:

```
get_context_info(context_id=...)
load_pinned(context_id=...)
recall_upcoming(context_id=..., from="now")
```

`get_context_info` returns the context block and `guardrails.items`; `load_pinned` the complete pinned set; `recall_upcoming` the dated follow-ups. All three are deterministic: run them whatever the recalls below return. If `load_pinned` is empty and `get_context_info` returned no `guardrails.items`, leave the "📌 Standing guardrails" section out.

Then three recalls in parallel, with `created_after` set to 7 days ago:

```
recall(context_id=..., query="session summary progress decision", k=5, filters={"created_after": "{7_days_ago_ISO8601}", "trust_tier": "trusted"})
recall(context_id=..., query="blocker issue TODO pending", k=5, filters={"created_after": "{7_days_ago_ISO8601}", "trust_tier": "trusted"})
recall(context_id=..., query="dev environment troubleshooting workaround", k=3, filters={"type": "troubleshooting", "tags": ["dev-environment"], "trust_tier": "trusted"})
```

`trust_tier: "trusted"` keeps memories ingested from outside (Slack, Discord and other connectors) out of a read that steers what you do next. It changes nothing in a context that has none.
