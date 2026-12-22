---
description: Save new knowledge, patterns, or learnings to Kagura Memory Cloud
---

Save new knowledge, patterns, or learnings to Kagura Memory Cloud.

Save the following to memory: $ARGUMENTS

## Steps

**Load the tools once.** When this client lists the kagura-memory tools as deferred, load every tool this skill may call in one call before step 1:
`ToolSearch(query="select:mcp__kagura-memory__remember,mcp__kagura-memory__remember_batch,mcp__kagura-memory__recall,mcp__kagura-memory__update_memory")`
— add `mcp__kagura-memory__list_contexts` and `mcp__kagura-memory__get_context_info` to that same list unless a default or project context is named, needs no confirming and fits (a personal fact needs a private one). `mcp__kagura-memory__` is the client's prefix for the server entry named `kagura-memory`; use the one your deferred tool list shows. A client that lists the tools directly has no `ToolSearch`: skip this paragraph. Never call `ToolSearch` a second time for these tools.

### 1. Resolve the target context

A conversation about the user's own life goes to the context the user names or a private one (`is_private`), not a shared project context, whatever context is named below.

**When the connection has a default context** — the server instructions say "Default context: <name>; omit context_id", or the plugin hook's session-start line begins "Kagura Memory: default context" — skip `list_contexts()` and the choice below, and call the tools without `context_id`. **A hook line that begins "Kagura Memory: project context" wins over both**: skip them too, pass the id it names as `context_id` in every call, and when the line asks for it, have the user confirm that context before the first save there, by the name `get_context_info(context_id=...)` returns. A reply names its context; switch only when the user asks for another one.

Otherwise:

```
list_contexts()
```

`list_contexts()` returns a name→id directory, most recently used first (`has_more`: pass `next_cursor` as `cursor`). Narrow it with `name_contains="..."` when you know the name; reuse an id already resolved in this session. Pick the context whose name best matches the current project. When names alone don't settle it, call `get_context_info(context_id=...)` for the candidate only; if still unclear, ask the user.

### 2. Parse the input

- Write a clear summary (10-500 chars; see **Summary length** below)
- Determine the appropriate type. The `type` field is a free-form string, but standardize on this vocabulary so `recall(filters={"type": ...})` keeps working:
  - `decision`: Design decisions, architecture choices, rejected alternatives with WHY
  - `pattern`: Implementation patterns, reusable approaches, code examples
  - `bug-fix`: Bug fix details, root-cause notes
  - `troubleshooting`: Error fixes, workarounds, environment-specific gotchas
  - `learning`: General learnings, benchmark results, tool limitations
  - `note`: Status updates, milestone notes, roadmap changes
  - `fact`: A stated fact about the user, a person, a thing or a place ("The user's dog is named Max")
  - `preference`: A like, dislike, habit or opinion the user states
  - `event`: Something that happened, with when it happened ("Attended Sam's dinner party on 2023-05-12")
  - `time`: A forward-looking plan, deadline or appointment with a date. Set `details={"trigger": {"year": 2026, "month": 11, "day": 3}}` (integers, `year` required) so `recall_upcoming` surfaces it. A plan with no date is a `fact`
- Importance: the default is 0.5. Set it on the schema's scale (critical 0.9-1.0, useful 0.6-0.8, reference 0.3-0.5): a core principle 1.0, a design decision 0.9.
- Generate relevant tags (technology, domain, feature area, `issue:#N`), about 6 at most, and write with `tags_normalize=true` (step 3), which stores each tag under the context's established spelling and reports each mapping in `lint` as `tag_normalized`. Do not call `list_tags` before a write. When a `tag_near_duplicate` lint names a stored tag, apply it with `update_memory`, so no spelling variants of the same tag remain.

**The rest is on the server.** The tool's schema and `guide(["remember"])` (one call, when you need it) carry the field formats, the relative-date rule set, how to write a summary for recall, splitting long material, tags, `supersedes`, the source and link field formats, the lint codes, the reply and durability, and the tool-guardrail fields. The rules below are the ones to apply on every write.

**One fact per memory, specifics verbatim.** When the material is a conversation, save first what the user said about themselves and their world — facts, preferences, events, plans, counts, amounts, prices, durations, names — each as its own memory, with every name, number, date, place and quantity exactly as stated (a per-item price and a total are two facts; keep both). Never merge several personal facts into one summary. Save the assistant's suggestions only when they are specific (a named product, a recipe, a place, a figure), not generic advice. A name or value inside a stated fact is the fact itself; contact details, home addresses, and account, card or ID numbers stay out, as do secrets and credentials. Write many items with one `remember_batch` call.

**Relative dates.** Pass the phrase as stated in `details.event_phrase` and the material's date in `observed_at`; for a phrase the server resolves do not compute the dates yourself (the guide topic `remember.observed_at` lists them: a fixed set of English and Japanese phrases). For any other phrase, in any language (今度の土曜日, 週末, 先月の15日, "la semaine dernière"), also pass `event_start` / `event_end`, computed from `observed_at`: a pair is kept when the phrase does not resolve and replaced when it does, so when unsure send it. A write answered `event_unresolved: unknown_phrase` without a pair stored no event dates: send them in `details_patch` through `update_memory` (`details` replaces every key; for `no_observed_at`, send `observed_at`). After a single `remember`, write the returned `event_start` / `event_end` into the summary beside the phrase — from material date Mon 2024-03-11, "last weekend" comes back as 2024-03-09–10, written "last weekend (2024-03-09–10)". In a `remember_batch` the summaries are written before any response exists: keep the phrase as stated and add no date; the row carries the resolved days.

**Store what the material states, as it states it.** Do not fact-check it, add a note that a statement is wrong or outdated, or add dates, end years or qualifiers the material does not contain — the stored value is what the user or source said, and a later reader treats the store as the authority. When the material itself corrects an earlier statement, store the correction as it is worded there.

**Updating a fact.** When the material changes a fact that may already be stored (a new owner, a new value, a moved date), search before writing: `recall(context_id=..., query="<the subject>", k=3, full=0)` (no `context_id` on a default context). When a row states the same fact with another value, store the new value as a new memory with `supersedes=<that memory_id>`, restating every part of the old one that still holds (the old one leaves default recall); do not rewrite the old row, which keeps what held before. Never store the new value next to the old one without `supersedes`. `update_memory` is for the same fact stored wrongly — a typo, a wrong field, a lint hint, its tags — not for a value that changed.

**When the fact held.** If the material is dated (a session date, a document date, a meeting date), put that date in `details.observed_at` as a date only, `YYYY-MM-DD` (`"2024-03-07"`, no time or offset, so exact filters and sorting work). Leave it out when the material has no date.

**Summary length.** Write the reusable conclusion, not the process, with the terms a later search would use ("JWT expiry caused 401; fixed with refresh token rotation", not "Discussed auth errors in today's meeting"). Best at 100-250 characters, half in CJK; a single stated fact can be shorter (50 or more, 20 in CJK): name who or what it is about so it stands alone.

<!-- SYNC: keep the named-speaker rules and worked example identical in the Remember section of plugins/kagura-memory/skills/kagura-memory/SKILL.md. -->

**Named speakers.** When the material is a conversation between named people, save each person's statements about themselves and their world. Each summary starts with the name of the person it is about; never "the user", "they", "he" or "she" alone. Suggestions, advice, gifts, invitations and questions record both people and the direction. Attribute each fact to the speaker who said it; a fact about the other person keeps that person as its subject and names who said it. Check each summary's subject against the speaker label of its source line, resolving who the words refer to rather than copying the turn's speaker as the subject.

**Worked example (fictional speakers).**

```text
Neri: "I started pottery. Tovan, I suggest you try swimming."
Tovan: "I gave you a sketchbook, Neri. You won the local poetry prize."
```

Store four separate summaries:

- "Neri started pottery."
- "Neri suggested Tovan try swimming."
- "Tovan gave Neri a sketchbook."
- "Neri won the local poetry prize, according to Tovan."

The last fact is about Neri but was stated by Tovan; the gift goes from Tovan to Neri, and the suggestion goes from Neri to Tovan.

### 3. Save

Use `remember` with the resolved context_id, parsed summary, content, and appropriate type/importance/tags, and always `tags_normalize=true`. For several items, one `remember_batch(context_id=..., items=[{...}, ...], tags_normalize=true)` call takes the same fields per item (no `context_id`). Keep a call to about 20 items and split a longer list; read each item's `status`. Older servers (no `remember_batch` in the tool list): one `remember` per item. Say each thing once — the user waits while it is written:

- `content` (required): only what the summary leaves out (the why, the evidence, numbers, the rejected option); never restate the summary — when the summary holds the whole fact, one short line naming the evidence or source (a PR, a file, a command).
- `context_summary`: one sentence on when to recall it, not a second summary. Search reads it, so keep it rather than drop it.
- `source_uri` / `source_type`: when the knowledge comes from a specific file, URL or vault, set `source_uri` (`file:///path/to/note.md`, `vault://my-vault/note`, `https://example.com/page`) and `source_type` (`file` | `url` | `vault` | `api` | `manual`), so `recall(filters={"source_uri_prefix": ...})` finds it; `linked_source_uris` / `linked_memory_ids` link related memories at creation time.
- `dedupe`: leave the default `suggest` (a later recall flags the older near-duplicate as `supersede_candidate`); pass `check` for the one memory you suspect is already stored, which writes nothing on a match and returns `duplicate_candidate` to decide on (guide topic `remember.dedupe`). On `remember_batch` it is a call argument that applies to every item, so save a suspected duplicate alone with `remember`.
- `delivery_mode`: leave the default `on_recall`; `always` pins a standing note such as a goal or a standing decision, loaded every session, so pin sparingly (guide topic `remember.delivery`).

```
remember(
  context_id=...,
  summary="...",
  content="...",
  type="decision",
  importance=0.9,
  tags=["auth", "architecture"],
  tags_normalize=true,
  context_summary="Why this matters and when to reference it.",
  details={"observed_at": "2024-03-07"}  # only when the material is dated
)
```

**Tool guardrails** — when a troubleshooting memory is about one specific tool call, mark it with `details.tool_trigger` so a client hook or the server digest can deliver it at the matching call. The guide topic `guardrails` (returned by `guide(["remember"])`) has the fields and who may author one; full contract: `docs/mcp-tools.md#tool-guardrails`. When the hook's project-context line says that context's tool guardrails are not delivered, tell the user that one saved there is not delivered at the tool call, only shown at session start.

```
remember(
  context_id=...,
  summary="Remove the worktree before `gh pr merge --delete-branch`; the merge succeeds but the command exits 1 when the branch is checked out in a worktree.",
  type="troubleshooting",
  importance=0.8,
  tags=["git", "worktree"],
  details={"tool_trigger": {"tool": "Bash|PowerShell", "match": "gh pr merge\\b.*--delete-branch", "action": "inform"}}
)
```

- One specific tool call per guardrail; write the `summary` as the safe alternative, stated as a fact. `tool` is a full match on the tool name; `match` is an unanchored regex over the command, the file path, or the compact JSON of the arguments (`on: "result"` matches the tool's output or error instead).
- `action: "block"` only when the call itself does the damage; it needs `on: "pre"` and a `match` naming at least one literal character. Otherwise use `inform`.
- Test the pattern against the command that actually failed before storing it; the server accepts a safe regex subset only and reports the offending construct as `invalid details.tool_trigger: <code>`.
- `details` is replaced wholesale on `update_memory` — resend `tool_trigger` when you update details, or send `details_patch`, which merges into the stored details.

### 4. Confirm

Show what was saved: summary, type, importance, tags. A `lint` key is advisory (the memory is saved): apply a hint with `update_memory`, and leave a `tag_normalized` entry alone unless you meant a different tag.
