# Pins, tool guardrails, touched memories

Read by `session-summary` steps 4a-4c, only for the part that applies: 4a and 4b before the step 4 save, 4c after it.

## 4a. Pinning standing guardrails (`delivery_mode="always"`) — sparingly

A pinned memory is loaded **deterministically every session** via `load_pinned` (see `session-start`). That makes it the right home for a true standing invariant — an active prod color, a non-negotiable policy, a release gate — but it also means every pinned memory costs context budget on every future session. Over-pinning degrades the signal of every session that follows.

Pin only when the knowledge must be seen *every* session, not merely recalled when relevant. Concretely:

- **Budget: keep a context at ≤7 pinned memories; treat 10 as a hard "stop and prune" line.** The server hard cap (`pinned_load_cap`, default 100) is a truncation safety net, **not** the editorial budget — do not let it stand in for judgment. Decisions, patterns, and status notes are NOT pin material; they belong in normal `recall`.
- **Pre-pin count check**: before pinning, call `load_pinned(context_id=...)`. If the context already has ≥7 pinned, unpin a stale one first.
- **Supersede = unpin old + pin new** (atomic). When a new invariant replaces an old one (e.g. active color `green` → `blue`), unpin the old one in the same step — never leave two competing invariants pinned:
  ```
  update_memory(memory_id=<old>, context_id=..., delivery_mode="on_recall")
  ```
  Then `remember(..., delivery_mode="always")` (or `update_memory(... delivery_mode="always")`) the new one.

To pin, put `delivery_mode="always"` on the item's own save in step 4 (a `remember_batch` item takes it too). Already saved: `update_memory(memory_id=..., context_id=..., delivery_mode="always")`.

## 4b. Tool guardrails (`details.tool_trigger`)

A pin is read every session; a **tool guardrail** is delivered at the one tool call it is about — by a client hook or the server digest — so it costs nothing until that call happens. When a troubleshooting lesson from this session names a specific command, file or MCP tool, put `details.tool_trigger` on the item's own save in step 4 (a `remember_batch` item takes it too). One memory, not a plain copy and a guardrail copy; already saved without it: `update_memory(memory_id=..., context_id=..., details_patch={"tool_trigger": {...}})`.

```
remember(..., type="troubleshooting",
         summary="<the safe alternative, stated as a fact>",
         details={"tool_trigger": {"tool": "Bash|PowerShell", "match": "<regex of the command that failed>", "action": "inform"}})
```

- One specific tool call per guardrail (`Bash|PowerShell` for shell traps, `mcp__.*__remember` for a write-tool trap, `Edit|Write` for a file trap); `on: "result"` matches the tool's output or error instead of its input.
- The `summary` is the text the model reads — write the safe alternative as a fact.
- `action: "block"` only when the call itself does the damage (hangs, destroys, irreversible); it needs `on: "pre"` and a `match` with at least one literal character. Otherwise `inform`.
- Test the pattern against the command that actually failed; the server accepts a safe regex subset and names the rejected construct.
- The plugin hook delivers the guardrails of the context it is configured with. When its session-start line asked to confirm a project context, tell the user that a guardrail saved there is not delivered at the tool call, only shown at session start.
- `details` is replaced wholesale on update — resend `tool_trigger` with any later `update_memory(details=...)`, or use `details_patch`, which merges. Authoring needs the context editor role and a user API key. Keep a context at 20 or fewer guardrails.

Full contract: `docs/mcp-tools.md#tool-guardrails` in the memory-cloud repository.

## 4c. Keep touched memories current

Only for memories this session saved or read. No extra recall, no review of the whole context. The rules in step 4c of the skill apply to every change here.

- **An item saved in step 4 replaces an earlier memory but was saved without `supersedes`**: link the two with `create_edge(source_id=<the memory just saved>, target_id=<the older memory>, edge_type="supersedes", context_id=...)`. Never save the item a second time. If the client does not list `create_edge`, say so (core lists it since v0.129.0; the client cannot call it until the MCP URL carries `?profile=full` or `?tools=…`).
- **A `recall` / `reference` result carried `supersede_candidate`**: show the pair. The carrier is the recalled memory that has the field, not the one just saved. Accept with `update_memory(memory_id=<memory_id of the result that carries the candidate>, accept_supersede_candidate=true, context_id=...)`; reject with `update_memory(memory_id=<memory_id of the result that carries the candidate>, dismiss_supersede_candidate=true, context_id=...)`.
- **A follow-up (`type="time"`) was completed in this session**: offer to retire it with `forget(memory_id=..., context_id=...)`. If step 4 did not already save the outcome, offer to record it first with `remember(context_id=..., type="note", summary=..., content=...)`. There is no "mark done": a time memory leaves `recall_upcoming` only when forgotten.
