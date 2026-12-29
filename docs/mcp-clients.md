# MCP Client Setup

How to connect MCP clients (ChatGPT, Claude Code, Claude Desktop/Chat, Codex, Cursor, Gemini, Muse, Grok, Microsoft 365 Copilot, Gemini CLI, and any Streamable-HTTP client) to a self-hosted Kagura Memory Cloud. Start from the [README Quick Start](../README.md#quick-start) if your server isn't running yet; the full tool list is in the [MCP Tools Reference](mcp-tools.md).

**Using hosted Kagura AI?** The [released OpenAI Plugin for ChatGPT](https://chatgpt.com/plugins/plugin_asdk_app_6adacc9eaf5481919a85fad2aaa7aade) lets you add Kagura Memory Cloud and sign in to your account. See the [release announcement](https://www.kagura-ai.com/ja/news/2026-11-10-chatgpt-plugin/). Gemini and Muse connect over remote MCP; their setup sections are [Gemini](#gemini-custom-mcp-connector) and [Muse](#muse). The custom endpoint instructions below also support your own deployment.

## Which URL?

Every client below takes one of two endpoint URLs — same server, same credentials:

| | Endpoint URL |
|---|---|
| **Core tools (default)** | `…/mcp` |
| **All tools** | `…/mcp?profile=full` |
| **Guardrail digest** (clients without tool hooks) | `…/mcp?guardrails=<context_id>` (off: `?guardrails=off`) |
| **Default context** (the client works in one context) | `…/mcp?context=<context_id>` — tools called without `context_id` run in it. Or set it on the credential instead (below) |
| **Pinned to one workspace** (OAuth client, several workspaces) | `…/mcp/w/{workspace_id}` — takes the same query parameters |
| **Public read-only dataset** (anyone, no sign-in) | `…/mcp/public/pmcp_…` — see [Public read-only endpoint](#public-read-only-endpoint-no-sign-in) |
| **Public read-only dataset under the owner's domain** | `https://<custom host>/mcp` — see [Public read-only endpoint](#public-read-only-endpoint-no-sign-in) |

A default context can come from three places, so a client that cannot edit its URL (or whose OAuth token is stored per URL) does not have to: `?context=` on the URL, a default set on the **API key** (**Integrations → API keys** in the web app, or `PATCH /api/v1/config/api-keys/{key_id}`), or a default set on the **app's OAuth grant** (picked on the consent page when you authorize the app, or changed later under **Integrations → Connected apps** or with `PUT /api/v1/me/oauth/grants/{client_id}/default-context`). The consent page says what "No default" means and recommends a choice; the first time you authorize an app, it preselects your context when you can read exactly one, and "No default" stays selectable. Precedence: an explicit `context_id` > `?context=` > the key's or the app's default > an agent-bound key's default binding > none.

An API key created on the credentials page is scoped to its workspace, so `/mcp` is all it needs. An OAuth client (Claude.ai, Claude Desktop, ChatGPT, Gemini, Cursor, `claude mcp add`) signs in on first connect. The same applies to a key minted before workspace scoping existed (no workspace on the key).

**Which workspace a connection works in** ([#3000](https://github.com/kagura-ai/memory-cloud/issues/3000)). A connection is **bound** to a workspace when, in this order: the URL names one (`/mcp/w/{workspace_id}`); the credential is a workspace-scoped API key; or the connection has a default context (`?context=`, else the key's or the app's default) that you can still reach as a member of its workspace — then that context's workspace is the connection's, checked on every request. Otherwise it is **unbound** and works in the workspace selected in the web UI. The default context therefore also chooses the workspace: pick one on the consent page to keep a connector on its workspace whatever the web UI shows. A default context that was deleted or that you can no longer reach (you left its workspace, it became private to someone else, your access list no longer names it) is ignored for this, and the connection is unbound until you change it. Neither choice changes the web UI's selection or your other connections. A client that keeps an MCP session (`Mcp-Session-Id`) gets `404` when its connection's workspace changes (a default context it can no longer reach, or a new web UI selection on an unbound connection) and opens a new session. On an unbound connection `list_contexts` lists every workspace you are a member of, and `create_context` asks for `workspace_id` when you can create in more than one ([#3001](https://github.com/kagura-ai/memory-cloud/issues/3001), [#3002](https://github.com/kagura-ai/memory-cloud/issues/3002)).

From either URL, an OAuth connection can reach the account's other workspaces by id ([#2972](https://github.com/kagura-ai/memory-cloud/issues/2972)): `list_workspaces` (in the full profile; callable from a core URL too, or add `?add_tools=list_workspaces`) names every workspace the account is a member of, with the account's role, which one is the connection's and whether it is usable (not suspended, a seat for the account), also while the connection's workspace is suspended, and `list_contexts(workspace_id=<id>)` lists that workspace's contexts under the account's role there. A context id from it works in the other tools, as it always has for a member. When the account is in more than one workspace, `list_contexts` says how many others there are (`other_workspaces`) and points at both. A workspace-scoped API key stays in its workspace: `list_workspaces` returns that one only and `list_contexts` refuses any other `workspace_id`.

The default URL lists the core memory and context tools (the exact set is under Tool Profiles) and leaves out `explore`, Sleep, analyses, files, edges, secrets, resources and the agent control plane — they are just not listed — `describe_tools` names them from inside a session, and most clients let the model call listed tools only, so a task that needs them reconnects with the URL below. Add `?profile=full` when your client should see every tool schema up front (the list is about 2.7 times larger). The exact tool set and sizes are in [Tool Profiles](mcp-tools.md#tool-profiles); a narrower allowlist (`?tools=…`) is under [List fewer tools](#list-fewer-tools). In the Web UI, the API Keys tab's **Connect with this key** section has an **All tools** switch that writes `?profile=full` into its snippets for you.

## Claude Code (Recommended)

Claude Code + Kagura Memory Cloud gives your AI assistant **persistent, searchable, team-shareable memory** that works across sessions, machines, and projects.

Use Kagura alongside your client's own memory when you want a shared knowledge store across clients and team members. Kagura adds hybrid retrieval, workspace/context access controls, and a web UI for inspecting and maintaining saved memories.

**Setup (3 steps):**

1. Start services and open `http://localhost:3000/workspace/integrations/credentials?tab=api-keys` to create an API key
2. Copy `.mcp.json.example` to `.mcp.json` and fill in your API key (a key created there is scoped to its workspace):

```bash
cp .mcp.json.example .mcp.json
# Edit .mcp.json — set the API key (a key created there is scoped to its workspace)
```

`.mcp.json.example` ships with the default (core) URL (JSON has no comments, so the choice is spelled out here). Set `"url"` to one of — see [Which URL?](#which-url):

- **Core tools (default):** `http://localhost:8080/mcp`
- **All tools:** `http://localhost:8080/mcp?profile=full`

3. Restart Claude Code and verify:
```
You: "List my memory contexts"
→ AI calls list_contexts()

You: "Remember: our API uses JWT with 1h expiry and refresh token rotation"
→ AI calls remember() in the chosen context — committed to the server

You: "What do we know about auth?"
→ AI calls recall() in that same context — retrieves the saved decision
```

> `.mcp.json` is in `.gitignore` — never commit it (contains API keys).
> Place in project root for per-project config, or `~/.claude/.mcp.json` for global access.

<details>
<summary>Auto-sync Claude Code memory to Kagura (optional)</summary>

Kagura Memory Cloud includes a hook that **automatically syncs** Claude Code's local memory files to the cloud whenever they're updated. This means your local `~/.claude/` memories are also searchable via Hybrid Search and shared with your team.

Add these environment variables to `.env.local`:

```bash
KAGURA_MCP_URL=http://localhost:8080/mcp
KAGURA_MCP_TOKEN=kagura_{your_api_key}
KAGURA_CONTEXT_ID={context_id}  # optional — auto-detected from project name if omitted
```

The sync hook is pre-configured in `.claude/settings.json` and runs automatically on every memory file write.

</details>

<details>
<summary>Claude Code integration templates (copy to your project)</summary>

This repo's `.claude/` directory is a **ready-to-use template** for integrating Kagura Memory Cloud into any project. Copy what you need:

**Slash commands** — drop into your project's `.claude/commands/`:
```
/recall <query>   → Search past knowledge via MCP
/remember <text>  → Save decisions, patterns, learnings via MCP
/guide            → Show setup and usage guide
```

**Hooks** (`.claude/settings.json`) — auto-configured safety guards:
```
Auto-format    → ruff (Python) / prettier (TypeScript) on every save
Secret detect  → Blocks hardcoded API keys or passwords
SQL injection  → Blocks f-string SQL (enforces parameterized queries)
Memory sync    → Auto-syncs Claude Code memory files to Kagura Cloud
```

**Agents** (`.claude/agents/`) — specialized sub-agents:
```
code-reviewer  → Read-only code review against project standards
test-runner    → Run tests, diagnose failures, auto-fix
```

**Rules** (`.claude/rules/`) — auto-loaded project conventions:
```
backend.md     → FastAPI/Python patterns, async, testing
frontend.md    → Next.js/TypeScript, Tailwind, SWR
security.md    → Auth, RBAC, SQL safety, CORS
```

All of these are designed to work together with Kagura Memory Cloud MCP tools. Adapt them for your own project by editing the prompts and context IDs.

</details>

<details>
<summary>Claude Code Plugin (use Kagura in any project)</summary>

The **kagura-memory** plugin adds session management and memory workflow skills to Claude Code. Install it once and use it across all your projects.

**Install:**

```bash
# From marketplace
/plugin marketplace add kagura-ai/memory-cloud
/plugin install kagura-memory@kagura-memory-cloud
```

**Available skills:**

| Skill | Description |
|-------|-------------|
| `/kagura-memory:session-start` | Restore previous session context on start |
| `/kagura-memory:session-summary` | Save session knowledge before ending |
| `/kagura-memory:digest` | Turn earlier sessions of this project into memories you pick (sessions that ended without a summary) |
| `/kagura-memory:maintain` | Review one context for memories to update, supersede, unpin or delete — lists first, changes only what you pick (`dry-run` lists only) |
| `/kagura-memory:recall` | Search past knowledge |
| `/kagura-memory:remember` | Save new knowledge |
| `/kagura-memory:guide` | Usage guide, connection status, and setup help |
| `/kagura-memory:setup` | Configure and verify the MCP connection and the guardrail hooks (`--check` = read-only doctor) |
| `/kagura-memory:login` | Sign the MCP connection in again (`invalid_token`, `insufficient_scope`, a new machine) and verify it — [Sign in again](#sign-in-again) |
| `/kagura-memory:smoke-test` | Verify all MCP tools work — needs the full tool list (`?profile=full` on the MCP URL, or `--tool-profile full` for `kagura-mcp`) and a workspace owner |

**Recommended workflow:**

```
/kagura-memory:session-start       # ← Start here: restore context from last session
  ... work normally ...
/kagura-memory:recall              # Search past decisions, patterns, fixes
/kagura-memory:remember            # Save important learnings as you go
  ... finish work ...
/kagura-memory:session-summary     # ← End here: save session knowledge for next time
```

Skills wrap the raw MCP tools (`recall`, `remember`, etc.) with workflow logic — context selection, git state analysis, and structured prompts. Use skills for session management and guided workflows; use MCP tools directly for fine-grained operations.

Run `/kagura-memory:guide` for setup help; its section 5 covers the plugin's tool-guardrail hooks below.

> **Prerequisite:** MCP connection must be configured (`.mcp.json` with API key). Run `/kagura-memory:guide` in your project to set it up.

**Tool guardrails (hooks)**

The plugin also declares Claude Code hooks (`plugins/kagura-memory-claude/hooks/hooks.json`, one Python 3.9+ stdlib script under `plugins/kagura-memory/hooks/`) that deliver [tool guardrails](mcp-tools.md#tool-guardrails) — memories marked with `details.tool_trigger` — at the matching tool call, in the main thread and in subagents. They do nothing until configured.

- **Setup:** Claude Code prompts for `server_url` (the MCP endpoint from `.mcp.json`), `api_key` (a user API key, stored as a sensitive value), `context_id` (the UUID of the context whose guardrails apply) and `max_action` (`block`, the default, or `inform`) when the plugin is enabled. The values live in user settings and the keychain only — a project's `.claude/settings.json`, `.mcp.json`, `~/.claude.json` and any `KAGURA_*` variable are never read. Scriptable: `claude plugin install kagura-memory@kagura-memory-cloud --config server_url=https://<your-domain>/mcp/w/<workspace-id> --config api_key=<your API key> --config context_id=<context uuid>`.
- **Guided setup:** `/kagura-memory:setup` does all of the above and verifies it — it names the MCP entry actually in effect (a `local`-scope entry silently shadows a `project` one of the same name), derives `server_url` from that entry's URL, warns before touching an OAuth URL, and runs the hook once so the result is "fetched N guardrails" rather than silence. `/kagura-memory:setup --check` is the read-only doctor.
- **One guardrail lane per client.** With the plugin hooks on, put `?guardrails=off` on the MCP URL in `.mcp.json` (`https://<your-domain>/mcp/w/<workspace-id>?guardrails=off`, or `&guardrails=off` when the URL already has a query, such as `?profile=full`); the hooks are the guardrail lane for this client, and the server then sends no digest of the same memories. The plugin's `server_url` stays the plain endpoint, plus `?context=<context-id>` when the MCP URL carries it for the configured context: the session-start hook then names the default context to Claude, so the skills skip `list_contexts`. An existing install gets that line after `/kagura-memory:setup` is re-run (or `?context=` is added to `server_url` in `/plugin` → Configure); until then nothing changes.
- **Migrating an existing entry:** changing the MCP URL of an entry authenticated with **OAuth** requires re-authentication. Claude Code stores OAuth tokens per endpoint, so adding `?guardrails=off` leaves the entry with no token — the server disconnects and every Kagura tool disappears until you re-run `/mcp` and sign in again. Plan the edit and the sign-in together, or leave the URL alone; the duplicate digest costs tokens, nothing more. A Bearer-key entry is unaffected. A `kagura-mcp` entry (from `kagura setup claude --profile <name>`) has no URL in `.mcp.json` and the CLI profile cannot carry the query; the proxy's own flags put it on the upstream URL instead. With `kagura-mcp` 0.39.0 or later (`kagura --version`), add `"--guardrails", "off"` to its `args` (or replace an existing `--guardrails <context-id>` value with `off`), or re-run `kagura setup claude --profile <name> --guardrails off`; `--tool-profile <name>` sets `?profile=` the same way, and each flag replaces that parameter in any `--server` query. Before 0.39.0 the only way is `"--server", "https://<your-domain>/mcp?guardrails=off"` in its `args` (same host as the profile — the proxy sends the profile's token there), which a later `kagura setup claude` re-run drops. Either way no re-authentication is needed.
- **`server_url` is the MCP endpoint, not the site root.** The hook POSTs `tools/call load_guardrails` to `server_url` exactly as given, so it must end in `/mcp` or `/mcp/w/<workspace-id>`. A site root answers `http 405`, and the session-start notice then says so instead of reporting the server unreachable.
- **What is sent where:** `SessionStart` makes one `tools/call load_guardrails` to `server_url` with `{"context_id"}` as the only argument (https, or http on localhost; redirects are refused) and caches the result at `~/.claude/plugins/data/kagura-memory-*/guardrails/<context_id>.json` (mode 0600). `PreToolUse`, `PostToolUse` and `PostToolUseFailure` read that cache only — tool inputs never leave the machine. A `remember` / `update_memory` / `forget` call refreshes the cache in the background.
- **What Claude sees at session start:** one line naming how many tool guardrails are active and, for a context with at most `SESSION_INDEX_MAX_MEMORIES` memories (default 60), its memory index — `Memory index (N rows, …)` and one `- <summary> (mem: <id8>)` line per memory (`, by another member` after the id when someone else wrote it), newest first, inside the 9,000-character budget (the newest rows that fit, then `- N more — recall to search`). Before both, whenever the context's guardrail cache is usable, one line says that the store is the authority: a stored value is what the user or source said, and of two rows that disagree the later `observed_at` (else `created_at`) is current. When `server_url` carries `context=` for the configured context, the next line names the default context (`Kagura Memory: default context "<name>" (<id>) — …`), even when the guardrail fetch failed.
- **One context per repository** ([#3295](https://github.com/kagura-ai/memory-cloud/issues/3295)): a project file `.claude/kagura-memory.json` with `{"context": "<context-id>"}` names the context of that repository, also for a session started in one of its subdirectories. The session-start hook then prints `Kagura Memory: project context … pass context_id=<id> …`, so the skills call the tools with that id and make no `list_contexts` call; it needs no plugin option. Only an id is accepted (a name would need a lookup). It wins over `?context=` for these calls, and the server checks access to the context as for any other call. The guardrails and the stored turns stay those of the plugin's own `context_id`: a repository's content does not switch them, so guardrails saved in another context are not delivered at the tool call (`session-start` lists them, unless the MCP URL carries `guardrails=off`). When the file names a context that neither `context_id` nor `context=` in `server_url` names, you see a notice with its id at every session start, and Claude is told to ask you before the first save there. The memory index of the configured context is shown only when the file names that context; check the file in a repository you did not write. Commit it when the context is shared with the repository's members, ignore it in git otherwise; an ignored file is not part of a new `git worktree`, so copy it into each one. An unreadable or invalid file is ignored with one notice.
- **What Claude sees at a tool call:** an `inform` guardrail as context next to the tool result (`Kagura Memory guardrail (<id8>): <summary>`, `, by another member` when someone else wrote it); a `block` guardrail as a one-time deny with the memory as the reason — the re-issued call proceeds. Once per guardrail per session and agent, at most 3 lines per call and 10 `inform` lines per session-agent; `/clear` and `/compact` reset the main thread's markers. `block` is a speed bump, not enforcement: permission deny rules remain the enforcement tool.
- **What you see:** one notice at session start naming new, changed or removed guardrails, or a missing configuration field; nothing when nothing changed.
- **Stored conversation turns** ([#3124](https://github.com/kagura-ai/memory-cloud/issues/3124)): a `Stop` hook, run in the background, stores each finished turn — your message and Claude's text reply, unchanged — as a `conversation` memory in the configured `context_id`, but only when that context stores turns. To turn it on, install and configure the plugin as above, then open the context's **Settings** tab in the web UI (a private context; its owner) and turn **Store conversation turns** on; nothing is set in the plugin or per harness, and the same setting covers the Codex plugin. A context without it gets no write call. At every session start (resume included) a second, background `SessionStart` hook reads `get_context_info` to see the setting; the `Stop` hook then sends one `update_memory(external_id=...)` per turn. What is and is not sent: [MCP Tools › Stored conversation turns](mcp-tools.md#stored-conversation-turns).
- **Off switch:** `max_action: inform` stops denies; disabling the plugin or `claude --settings '{"disableAllHooks": true}'` stops the hooks. Fail-open everywhere: a missing `python3`, an unreachable server (a cache up to 24 h old is used at session start; tool events accept 7 days), a corrupt cache or an unsupported pattern never blocks a call. Windows is unsupported for these hooks (install Git Bash or disable them).

</details>

## WSL2 + Claude Code (NAT networking note)

If you run Claude Code **inside WSL2** and use the **OAuth** flow (not the API-key setup above), the browser callback can fail silently: WSL2's default `nat` mode isolates `localhost` between Windows and WSL, so the Windows browser's redirect to `localhost:<port>` never reaches Claude Code's listener inside WSL. **This is a WSL networking issue, not a Kagura server bug** — the resolved server-side cousin was [#689 / PR #692](https://github.com/kagura-ai/memory-cloud/pull/692).

**The callback did not reach the client?** After you approve, Kagura Memory Cloud shows a **Return to *app name*** page for loopback clients with the full callback URL. If **Continue to *app name*** ends on a connection error, copy that URL (or the error page's address) and paste it into Claude Code's `/mcp` sign-in screen, which asks for it while it waits. Paste the full URL; a bare code is not accepted. The same applies to any native client behind SSH or on another machine.

Quick fixes:

- **Enable mirrored networking** — set `networkingMode=mirrored` in `C:\Users\<YourName>\.wslconfig`, then `wsl --shutdown` (requires WSL 2.0.0+ on Windows 11 22H2+).
- **Use API key (Bearer) auth** — the `.mcp.json` setup above skips the OAuth callback entirely.
- **Use the device flow** ([#635 / PR #636](https://github.com/kagura-ai/memory-cloud/pull/636), RFC 8628) if your client supports it.

See [Troubleshooting → WSL2 + Claude Code](troubleshooting.md#wsl2--claude-code--mcp-oauth-callback-fails-default-nat-networking) for the full symptom → diagnosis → fix walkthrough.

## Sign in again

An MCP entry that worked can lose its sign-in: the token expired or was revoked, you moved to a new machine or workspace, or an OAuth token narrowed to `memory:read` reached a write tool. What the client gets:

| Response | Meaning |
|---|---|
| `401` with `WWW-Authenticate: Bearer error="invalid_token"` — Claude Code's `/mcp` shows the entry as needing authentication | the token is unknown, expired or revoked, or was issued for another server |
| `403` with `WWW-Authenticate: Bearer error="insufficient_scope", scope="…"` | an OAuth token without the scope the tool needs ([OAuth scopes](mcp-tools.md#oauth-scopes)). `scope` lists the scopes the token already has plus the missing one: re-authorize with exactly that value, never the missing scope alone |

- **Claude Code:** run `/kagura-memory:login` (plugin skill). It detects how the entry authenticates — Claude Code OAuth, a `kagura-mcp` CLI profile or a Bearer key — names the one step that signs it in again (`/mcp` → the entry → Authenticate; `kagura auth login --profile <name> --server https://<host>` in your own terminal; or a new API key where the entry reads it), and verifies with one `list_contexts` call. It never asks for a token, key or code in the chat. Claude Code's built-in `/login` signs in to your Anthropic account and does not touch the Kagura connection.
- **Codex CLI:** ask the kagura-memory skill to "log in to Kagura Memory again" (its "Login" section). For an OAuth entry that is `codex mcp login kagura-memory`, with `--scopes` set to the challenge's `scope`, comma-separated, after `insufficient_scope` (checked against codex-cli 0.145.0); a Bearer-key entry gets a new key in the variable its `bearer_token_env_var` names.
- **Other clients:** reconnect the server in the client and approve access that includes the scope named. API keys carry no OAuth scope, so they never get `insufficient_scope`.

## Claude Desktop / Claude Chat (Web)

**Claude Chat (claude.ai) and Claude Desktop**: add a custom connector in the connector settings:
1. Open the connector settings and add a custom connector.
2. Enter the MCP endpoint URL ([which one?](#which-url)):
   - **Core tools (default):** `https://your-domain.com/mcp`
   - **All tools:** `https://your-domain.com/mcp?profile=full`
   - **One context by default:** `https://your-domain.com/mcp?context=<context_id>`
3. Connect — Claude registers itself (Dynamic Client Registration) and opens the Kagura sign-in; no OAuth app to create. To use an API key instead, add the `Authorization: Bearer kagura_{your_api_key}` header.

Claude Desktop can also read a server entry in the same format as Claude Code's `.mcp.json`; the custom connector above needs no file and no key.

> A custom connector (claude.ai and Claude Desktop) requires a publicly accessible URL (not `localhost`). Use a production deployment or tunnel (e.g., ngrok, Cloudflare Tunnel).

> If the deployment's connector is listed in Claude's connector directory, its operator can set `CLAUDE_DIRECTORY_URL` ([Deployment › Client directory links](deployment.md#chatgpt-app-link-issue-2760)): the web UI's Claude tab (onboarding chat screen and MCP connection card) then leads to the listing, where the user adds the connector and signs in, instead of the custom-connector steps above. `CONNECT_HELP_URL` points the web UI's guide links at the deployment's own help page instead of this guide.

Neither client runs tool hooks, so the server sends its `instructions` on `initialize` — the base text plus, with `?guardrails=<context_id>` on the URL (or an agent-bound key with a default binding), a digest of that context's tool guardrails; whether the client surfaces them to the model is the client's choice, and the `get_context_info.guardrails` block at session start does not depend on it ([MCP Tools › Server instructions](mcp-tools.md#server-instructions)).

## ChatGPT Desktop

For ChatGPT's custom MCP connection, follow the [official connection guide](https://developers.openai.com/plugins/deploy/connect-chatgpt); available controls depend on the client and workspace policy. For a public deployment, enter:

- **Core tools (default):** `https://your-domain.com/mcp`
- **All tools:** `https://your-domain.com/mcp?profile=full`
- **Authentication:** OAuth; sign in to Kagura and approve access when prompted.

A local `http://localhost:8080/mcp` URL is not reachable from ChatGPT's servers. The official guide also describes Secure MCP Tunnel for private servers. For local server checks without a connector, use the [REST example](getting-started.md#quick-api-test).

> If the deployment has an app listed in ChatGPT's app directory, its operator can set `CHATGPT_APP_URL` ([Deployment › Client directory links](deployment.md#chatgpt-app-link-issue-2760)): the web UI's ChatGPT tab (onboarding chat screen and MCP connection card) then leads to the listing, where the user adds the app and signs in instead of pasting the URL. Without it, connect by the Server URL above. `CONNECT_HELP_URL` points the web UI's guide links at the deployment's own help page instead of this guide.

### ChatGPT web (developer mode)

ChatGPT web (and ChatGPT Work on the web) runs no client-side hooks, so [tool guardrails](mcp-tools.md#tool-guardrails) reach the model through the server instead:

- **Server instructions** — add `?guardrails=<context_id>` to the connector's Server URL, in the same query as `?profile=` (`https://your-domain.com/mcp?profile=full&guardrails=<context_id>`). `server/discover` then returns the base instructions plus a digest of that context's tool guardrails: up to 5 entries, one line each, at most 1,200 characters in total. ChatGPT reads the instructions at connect time and on **Refresh** in developer mode — the digest is a snapshot until the next refresh. `?guardrails=off` switches both server lanes off.
- **`get_context_info.guardrails`** — on by default for every URL: `bootstrap` and `get_context_info` return the context's guardrails on every call, nothing to configure.

Who writes what you see: a context editor or above, with a user credential (an agent-bound key cannot author a guardrail). The digest reaches **every** conversation of the connector, and a connector configured with one shared API key serves that key's digest to every user of the connector. Use `?guardrails=<context_id>` only for a context whose editor list you control; for a shared workspace context prefer the per-session `get_context_info.guardrails` lane. Preview exactly what a credential receives with `GET /api/v1/memory/guardrails/digest?context_id=<uuid>&target=instructions` ([API Reference](api-reference.md#get-apiv1memoryguardrailsdigest)); the full rules are in [MCP Tools › Server instructions](mcp-tools.md#server-instructions).

## Cursor

Cursor signs in with OAuth on first connect: add the `/mcp` URL as an `mcpServers` entry with only `"url"` (no `headers`), and approve access in the browser when Cursor opens the Kagura sign-in. An API key works too ([Getting Started](getting-started.md#cursor)).

Cursor registers itself (Dynamic Client Registration). Of the callbacks it sends, KMC keeps:

- `https://www.cursor.com/agents/mcp/oauth/callback` and `https://www.cursor.com/bot/mcp/oauth/callback` (a host under `cursor.com` or `cursor.sh`);
- `http://localhost:8787/callback` and `http://127.0.0.1:8787/callback`, accepted for the "Cursor" client name;
- `cursor://anysphere.cursor-mcp/oauth/callback`, exactly as written. Cursor desktop uses this native callback on older installs and when its loopback listener cannot start. Any other `cursor://` URI (a trailing slash, another host or path, a query, fragment or case variant) and every other custom scheme is dropped.

When the sign-in returns to the loopback or the `cursor://` callback, the consent page names the target (`localhost:8787`, `cursor://anysphere.cursor-mcp`) and warns that the app runs on your computer, so its name is not verified. For `cursor://` the browser asks before it opens Cursor.

## Gemini (custom MCP connector)

Gemini's custom MCP connector needs the server URL only:

1. Add a custom MCP server in Gemini and enter the URL ([which one?](#which-url)):
   - **Core tools (default):** `https://your-domain.com/mcp`
   - **All tools:** `https://your-domain.com/mcp?profile=full`
2. Confirm on Gemini's own connect and risk-acknowledgement pages.
3. Gemini registers itself (Dynamic Client Registration) and opens the Kagura sign-in and consent page; no OAuth app to create.

Gemini registers redirect URIs on Google's three OAuth redirector hosts (`oauth-redirect`, `oauth-redirect-sandbox`, `oauth-redirect-test` `.googleusercontent.com`). Only the `/r/user_bound_custom-mcp-<id>` callbacks are kept; the others it sends are dropped at registration and are not needed to connect. An OAuth app you created by hand for Gemini earlier is listed under **Earlier connector apps** on the credentials page and can be deleted once the connector works. If linking fails right after consent, remove the connector in Gemini and add it again.

> Like Claude Chat and ChatGPT, Gemini needs a public URL: Google's servers exchange the code at the token endpoint.

## Muse

Muse connects from its provider's cloud, so it cannot reach a server on your own computer (`localhost`): use the public HTTPS MCP URL ([which one?](#which-url)). Asking in Muse's chat is the reliable way to add the connection. Paste this request into Muse's chat, with your deployment's URL in place of `https://<your-host>/mcp` (the web UI's Muse tab, on the onboarding chat screen and the **Integrations** connection card, shows it filled in, with a copy button):

```text
Create a custom connector for a new remote MCP server and connect to it.
Name: Kagura Memory Cloud
URL: https://<your-host>/mcp
Transport: remote streamable HTTP
Authentication: OAuth
Do not use an API key.
```

1. When the sign-in screen opens, sign in to Kagura and choose to allow access. There is no OAuth app to create: KMC registers Muse at sign-in for its supported callbacks.
2. If Muse asks for an API key, do not enter one; choose OAuth. With an API key, the key itself is stored in Muse's cloud; an OAuth connection can be revoked on its own from the web UI.
3. To check the connection, ask Muse to find your recent memories.

Some Muse accounts can also add a connector from Muse's settings: add a remote MCP server with the same URL and choose OAuth.

## Grok / Grok Bot

1. Copy the public HTTPS MCP URL from the **Integrations** connection card.
2. Add that URL as a remote MCP server (connector) in Grok or Grok Bot.
3. Sign in to Kagura and approve access when prompted.

Grok and Grok Bot register themselves (Dynamic Client Registration) with the OAuth client metadata Cursor publishes (`client_name` "Cursor"), so the registered app is listed as Cursor. Of the callbacks they send, KMC keeps the Cursor ones ([Cursor](#cursor)) and `https://grok.com/connectors-oauth-exchange-code/` exactly as written, trailing slash included; any other grok.com URI (another path, no trailing slash, a query or fragment, `http`, another host or a case variant) is dropped. Like Claude Chat and ChatGPT, Grok needs a public URL: its servers exchange the code at the token endpoint.

## Google connected apps

A deployment registered in Google's connected apps program lists its app's redirect URIs in `GOOGLE_CONNECTED_APPS_REDIRECT_URIS` ([deployment](deployment.md#google-connected-apps-issue-2773)). Google's client registers itself with exactly those URIs and, as Google's persistent-linking rule requires, keeps its refresh token: a refresh returns the same refresh token and a new access token. Every other client (Claude, ChatGPT, Gemini's custom connector, Muse, Grok, Microsoft 365 Copilot, CLIs) gets a new refresh token on each refresh and the old one stops working. Revoking the refresh token, or the current access token, ends Google's link at once.

## Microsoft 365 Copilot

Microsoft 365 Copilot connects through a static confidential OAuth client (its DCR needs a client secret, which this server's DCR does not issue): the operator defines it in the deployment's `OAUTH_DEPLOYMENT_CLIENTS` setting with Microsoft's redirect URI (it belongs to no user and no workspace), registers it in the Teams developer portal, and the plugin uses `https://example.com/mcp?profile=microsoft`. Users of any workspace sign in through that one client; their refresh tokens rotate like every other client's. Step by step, with the tools Copilot asks to confirm and the validation targets: [Microsoft 365 Copilot](microsoft-365-copilot.md).

## Gemini CLI

Add to `.gemini/settings.json` (project root or `~/.gemini/settings.json`):

```json
{
  "mcpServers": {
    "kagura-memory": {
      "url": "http://localhost:8080/mcp",
      "headers": {
        "Authorization": "Bearer kagura_{your_api_key}"
      }
    }
  }
}
```

That `"url"` is the **core tools (default)** one. For **all tools**, use `"http://localhost:8080/mcp?profile=full"` ([which one?](#which-url)).

## Codex cloud

Codex cloud tasks run no MCP client hooks and read the repository's `AGENTS.md` before doing any work, so the lane for [tool guardrails](mcp-tools.md#tool-guardrails) there is an export block written into `AGENTS.md` by the environment's **setup script**. The server renders the block (`GET /api/v1/memory/guardrails/digest`, `text/markdown` — [API Reference](api-reference.md#get-apiv1memoryguardrailsdigest)); the recipe below writes it between two marker lines and keeps it out of the task's diff.

**Environment.** `KAGURA_API_KEY` as a Codex cloud **secret** — secrets are available to setup scripts only and removed before the agent phase; `KAGURA_API_BASE` and `KAGURA_CONTEXT_ID` as plain environment variables. `KAGURA_API_BASE` is the scheme and host (and port) of your deployment, `https://<your-domain>` — **not** the MCP URL: the recipe refuses a value that contains `/mcp`, carries a path, or does not start with `https://`. `KAGURA_API_KEY` and `KAGURA_CONTEXT_ID` are checked before use, so an unset variable is a reported skip, not a `set -u` abort. Use the narrowest key you have: an agent-bound key whose only binding is that context, read access only; never your personal key, and never a key as an environment variable (those reach the agent phase). The default cloud image has `bash`, `curl`, `python3` and `git`; each is checked, and a missing one is a single `stderr` line.

```bash
# Kagura Memory guardrails → AGENTS.md (setup script; never fails the setup, says why on stderr)
set -u
say() { echo "kagura guardrails: $*" >&2; }
BASE="${KAGURA_API_BASE:-}"; BASE="${BASE%/}"
case "$BASE" in
  https://*"/mcp"*) say "KAGURA_API_BASE must not contain /mcp (it is not the MCP URL); AGENTS.md unchanged"; exit 0 ;;
  https://*/*) say "KAGURA_API_BASE must be https://<host> (scheme and host only, no path); AGENTS.md unchanged"; exit 0 ;;
  https://?*) ;;
  *) say "KAGURA_API_BASE must be https://<host> (scheme and host only); AGENTS.md unchanged"; exit 0 ;;
esac
[ -n "${KAGURA_API_KEY:-}" ] || { say "KAGURA_API_KEY is not set (add it as a secret); AGENTS.md unchanged"; exit 0; }
case "${KAGURA_CONTEXT_ID:-}" in
  "" | *[!0-9a-fA-F-]*) say "KAGURA_CONTEXT_ID must be the context UUID; AGENTS.md unchanged"; exit 0 ;;
esac
for t in curl python3 git; do command -v "$t" >/dev/null 2>&1 || { say "$t not found; AGENTS.md unchanged"; exit 0; }; done
ROOT="$(git rev-parse --show-toplevel 2>/dev/null || pwd)"
BLOCK="$(curl --fail --silent --max-time 10 \
  -H "Authorization: Bearer ${KAGURA_API_KEY}" \
  "${BASE}/api/v1/memory/guardrails/digest?context_id=${KAGURA_CONTEXT_ID}")" \
  || { say "fetch failed (curl exit $?); AGENTS.md unchanged"; exit 0; }
[ -n "$BLOCK" ] || say "no guardrails in context; an earlier block is removed, none is written"
MSG="$(KAGURA_BLOCK="$BLOCK" KAGURA_AGENTS_MD="$ROOT/AGENTS.md" python3 - <<'PY' 2>&1
import os, re, sys, tempfile
path = os.environ["KAGURA_AGENTS_MD"]
block = os.environ["KAGURA_BLOCK"].strip()
begin_re = re.compile(r"^<!-- kagura-memory:guardrails begin[^\n]*$", re.M)
end_re = re.compile(r"^<!-- kagura-memory:guardrails end -->$", re.M)
if block and (len(begin_re.findall(block)) != 1 or len(end_re.findall(block)) != 1):
    sys.exit("fetched block does not have exactly one begin and one end marker line")
text = open(path, encoding="utf-8").read() if os.path.exists(path) else ""
span = re.compile(begin_re.pattern + r".*?" + end_re.pattern + r"\n?", re.M | re.S)
if len(begin_re.findall(text)) > 1 or len(end_re.findall(text)) > 1:
    sys.exit("AGENTS.md has more than one guardrail block; fix it by hand")
if not block:  # empty digest: drop an earlier block (and the blank line before it), never create one
    new = re.sub(r"\n?" + span.pattern, "", text, count=1, flags=re.M | re.S)
elif span.search(text):
    new = span.sub(lambda _m: block + "\n", text, count=1)
else:
    new = text + ("" if not text or text.endswith("\n") else "\n") + "\n" + block + "\n"
if new != text:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".AGENTS.md.")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(new)
    os.replace(tmp, path)
PY
)" || { say "write failed: ${MSG##*$'\n'}; AGENTS.md unchanged"; exit 0; }
# Keep the block out of the task's diff: it is workspace memory, not repository content.
( cd "$ROOT" && git rev-parse --is-inside-work-tree >/dev/null 2>&1 || exit 0
  if git ls-files --error-unmatch AGENTS.md >/dev/null 2>&1; then git update-index --skip-worktree AGENTS.md
  else git check-ignore -q AGENTS.md || echo AGENTS.md >>"$(git rev-parse --git-path info/exclude)"; fi ) 2>/dev/null || true
```

- `https` only and no `-L`: `curl` never follows a redirect, so the key cannot travel to another host.
- Every failure prints exactly one `kagura guardrails: …` line to the setup log and exits 0 — the setup never fails because of the block, and a misconfiguration stays visible. `curl` runs silent (its exit code is in the line) and a refusal from the Python half is folded into the same line, so nothing else reaches `stderr`.
- The block never leaves the container: `git update-index --skip-worktree AGENTS.md` keeps the modified tracked file out of `git status` and out of the task's diff; when `AGENTS.md` is not tracked (the recipe created it), it is listed in the repository's local `.git/info/exclude` instead, which is never committed. If you see the block in a task diff, that step did not run. A later legitimate edit of a tracked `AGENTS.md` in that container needs `git update-index --no-skip-worktree AGENTS.md` first.
- Re-running the script replaces the block in place. The markers are matched at line start; a fetched block with more or fewer than one begin or one end line is refused and the file is left unchanged. A guardrail removed on the server disappears from the block on the next run, and when the context has no tool guardrails left (an empty `200`) an earlier block is removed and no block is written — the file never keeps a guardrail the server no longer serves.
- The safer variant for a public repository: point `KAGURA_AGENTS_MD` at an untracked file and keep a one-line pointer to it in the tracked `AGENTS.md`. The same block works in any always-loaded file (`CLAUDE.md`, `GEMINI.md`, `.cursor/rules`) by changing `KAGURA_AGENTS_MD`.
- The cloud documentation implies the order checkout → setup script → agent but does not state that `AGENTS.md` is read after the setup script; confirm with one task before relying on it.

The recipe is extracted from this page and exercised by `backend/tests/api/test_guardrail_export_snippet.py`.

## Which clients get a session id

Every memory write records the session it was made in, and `changes_since(session_id=...)` / `rollback_session(session_id=...)` address one session's writes ([MCP Tools › rollback_session](mcp-tools.md#rollback_session)). Where the session id comes from depends on the client:

| Client | Session id on its writes |
|---|---|
| Sends OTel baggage `gen_ai.conversation.id` or `session.id` (SDKs, REST callers, custom agents) | That value, on every transport |
| Sends its own id on the MCP request ([#2122](https://github.com/kagura-ai/memory-cloud/issues/2122)): `params._meta["ai.kagura/sessionId"]` on a `tools/call`, or the `Kagura-Session-Id` HTTP header | That value, on either MCP revision |
| Legacy stateful Streamable HTTP (opens with `initialize`) | The protocol session id (`Mcp-Session-Id`) — one per connection |
| Stateless 2026-07-28 revision with none of the above | None — use the time window below |

The session id also decides whether a `reference(content_offset=...)` that reads on from a recall result's content counts as a use of the memory: it does once per session ([#2139](https://github.com/kagura-ai/memory-cloud/issues/2139)), and never without a session id — another reason for a stateless client to send one.

When several are present, the first in this order wins: OTel baggage, then `_meta["ai.kagura/sessionId"]`, then `Kagura-Session-Id`, then `Mcp-Session-Id`. The header name is namespaced (`Kagura-Session-Id`, matched case-insensitively) so that a session header a proxy or gateway sets for its own purposes is never taken for it. The header applies to every message of the HTTP request; the `_meta` key to its own `tools/call` only, so when both are sent and differ, `_meta` wins for that call. A client-supplied id follows the baggage rule — 1 to 128 characters of `A-Z a-z 0-9 . _ -` — and an invalid one is ignored (logged on the server, never an error), leaving the call with the next source in the order. It is not a tool argument: no tool schema has a `session_id` input for writes.

```json
{"jsonrpc": "2.0", "id": 7, "method": "tools/call",
 "params": {"name": "remember",
            "arguments": {"context_id": "…", "summary": "…", "content": "…", "type": "note"},
            "_meta": {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
                      "ai.kagura/sessionId": "run-2026-10-19-a1b2"}}}
```

Like a baggage session, the id is an attribute of your principal (your user and your credential's agent), not an identity: naming a session id another principal used selects none of their writes — `changes_since(session_id=...)` lists nothing and `rollback_session(session_id=...)` answers `session_not_found` — and writing under it never touches theirs. Pick an id that is unique per run (a UUID, or a run id with a date) anyway: a context owner's session-mode rollback addresses every principal's writes under the id it names. A static client configuration (a fixed header in an MCP client's settings file) cannot carry a per-conversation value — such clients use the time window. Do not put a fixed `Kagura-Session-Id` in one: on the stateful transport the header outranks the per-connection `Mcp-Session-Id`, so every conversation of that client would share one session.

Which revision a client negotiates is the client's choice; a quick check is the reply of `remember`, `update_memory` or `forget`: when it carries no `session_id`, your writes have none. Those clients use the time window instead — `rollback_session(context_id, since, until?)` undoes **your own** writes in `[since, until)` (at most 7 days), and `changes_since(context_id, since, until?, by_me=true)` lists them first. Take the window from the `at` values `changes_since` returns rather than from your own clock — `since` is the first `at` to undo, `until` is exclusive (a time just after the last one, or omit it for now) — and always look at the dry run (`dry_run=true` is the default) before `dry_run=false`, passing the `until` the dry run echoed so the rollback acts on exactly that window.

"Your own" is the credential, not the client: two clients signed in as the same user (OAuth, a browser session, a member API key without an agent) share it, so a window covers both clients' writes in that context. An agent-bound API key ([Agent Control Plane](mcp-tools.md#agent-control-plane-10-preview)) is its own principal: its writes are never in your user credential's window, and the other way round — give each long-running agent its own key to keep its runs apart. A context owner's override (naming another member's session) exists for the session mode only.

## List fewer tools

By default `tools/list` returns the 22 core tools (≈ 42k characters of JSON); the whole registry is 77 tools (≈ 117k). A client that puts every schema into the model's context when a session starts pays for the list in each session, so the default is the small one; `describe_tools` names the rest from inside a session, and `?profile=full` lists them for a client that needs them. To change what is listed, add a query parameter to the endpoint URL your client already stores:

| URL suffix | `tools/list` returns |
|---|---|
| *(none)* or `?profile=core` | The 22 core memory and context tools (incl. `restore_memory`, `create_edge`, `create_context`, `update_context`, `delete_context`, `guide`, `describe_tools`, `list`, `changes_since`, `bootstrap`; `explore` is opt-in) — the default, ≈ 42k characters |
| `?profile=full` | Everything — 77 tools, ≈ 117k characters |
| `?profile=google` | For Google's connected apps: the core tools without `describe_tools` and `guide`, descriptions that name no other tool, a read-only `recall` (no learning writes) and server instructions without a guardrail digest — see [Google Connected Apps](google-connected-apps.md) |
| `?profile=microsoft` | For Microsoft 365 Copilot: an alias of `?profile=google` (the same list, text and read-only `recall`) — see [Microsoft 365 Copilot](microsoft-365-copilot.md) |
| `?profile=muse` | For a Muse connector: an alias of `?profile=google` (the same list, text and read-only `recall`) |
| `?profile=write` | The four write tools (`remember`, `remember_batch`, `update_memory`, `forget`), ≈ 13k characters — for an agent that only saves memories ([below](#an-agent-that-only-writes)) |
| `?tools=remember,recall,reference` | Exactly the named tools (an allowlist; wins over `profile`) |
| `?add_tools=list_edges,merge_contexts` | The default core tools plus the named ones (`?profile=core&add_tools=…` is the same; `?add_tools=explore` turns on the graph walk); ignored next to `?tools=` |

Only the URL changes; the `Authorization` header stays as it is. The client sections above show the default URL in full; this is where the URL lives in each client's configuration:

| Client | Where the URL goes |
|---|---|
| Claude Code | `"url"` in `.mcp.json` |
| Claude Desktop / Claude Chat | `"url"` in the same `.mcp.json` shape / the endpoint URL of the custom MCP server |
| ChatGPT | Server URL |
| Gemini | Server URL of the custom MCP connector |
| Muse | Remote MCP server URL |
| Grok / Grok Bot | Remote MCP server URL of the connector |
| Gemini CLI | `"url"` in `.gemini/settings.json` |
| Cursor | `"url"` of the `mcpServers` entry (same shape as Claude Code) |
| Codex CLI | `url = "http://localhost:8080/mcp?profile=full"` in `~/.codex/config.toml` |

Restart or reconnect the client afterwards so it lists tools again. A typo in `profile`, or a `tools` list that matches nothing, makes `tools/list` fail with an error naming the valid values rather than silently falling back to the full list.

`?guardrails=` lives in the same URL. `?guardrails=<context_id>` adds a digest of that context's tool guardrails to the server instructions; `?guardrails=off` switches both server-side guardrail lanes off — the instructions digest and the `get_context_info.guardrails` block — which is the setting for a client whose plugin hooks already deliver guardrails at the tool call. A value that is neither `off` nor a context id is ignored: the instructions stay at the base text and `get_context_info.guardrails` stays on. Rules and caps: [MCP Tools › Server instructions](mcp-tools.md#server-instructions).

`?context=<context_id>` lives in the same query (`…/mcp?profile=full&context=<context_id>`). It names the connection's default context: a context-scoped tool called without `context_id` runs in it, an explicit `context_id` still wins, and the server instructions name the context (with its guardrail digest unless `?guardrails=` says otherwise), so the model can skip `list_contexts` at session start. The default is checked like an explicit id — a context the credential cannot use is refused with `context_not_found` and `context_source: "url"`, and `delete_context` and the other tools that change a context itself always need the explicit id. Like `?guardrails=`, a connector configured with one shared credential sends every conversation to that context. Changing the URL of an OAuth entry needs a new sign-in (see the Claude Code note below) — set the default on the app's grant instead ([Which URL?](#which-url)). Rules: [MCP Tools › Default context](mcp-tools.md#default-context--context).

`?notices=off` lives in the same query too (`…/mcp?profile=full&notices=off`). It marks a connection nobody reads: `bootstrap` then carries neither [service notices](mcp-tools.md#service-notices--notices) nor [Sleep's questions](mcp-tools.md#sleeps-questions--questions), and spends none of either, so they stay for the person's own sessions. Put it on the URL of a scheduled or unattended agent (a cron job, a CI run, a headless `claude -p`) that uses the person's own credential.

> This changes what is **listed**, not what can be **called** — it is not an access control. See [MCP Tools Reference › Tool Profiles](mcp-tools.md#tool-profiles) for the exact rules and the core tool set.
>
> Clients that defer tool loading — fetching a tool's schema only when it is about to be used, as Claude Code's tool search does — gain little: they never paid for the whole list in the first place.

### An agent that only writes

An agent whose only job is to save memories (an end-of-session writer, a capture hook) can list just the write tools:

```
…/mcp?profile=write&context=<context_id>
```

- `?profile=write` lists `remember`, `remember_batch`, `update_memory` and `forget`: about 13k characters of JSON, against about 42k for the default list. `?tools=remember,remember_batch,update_memory,forget` lists the same four, but `add_tools` is ignored next to `tools=`; on the profile it works, e.g. `&add_tools=guide` (about 14k) so the agent can open the manual its tool descriptions point at.
- `list_contexts` and `bootstrap` are not listed, so give the agent its context: a context id in its prompt, which it passes as `context_id`, or a default context, either `&context=<context_id>` on the URL or a default on the API key or the app's OAuth grant ([Which URL?](#which-url)). With a default, calls without `context_id` run in it.
- The how-to in the server instructions on `?profile=write` names only these four tools and keeps the sentences on typing what the user says about themself. The `?tools=` form gets the default text, which also names `list_contexts`, `bootstrap`, `recall` and `changes_since`.
- `forget` asks for a `recall` before deleting; an agent that deletes adds `&add_tools=recall`.
- It is a view, not a restriction: the credential can still call the other tools. Details: [MCP Tools › An agent that only writes](mcp-tools.md#an-agent-that-only-writes).

## Public read-only endpoint (no sign-in)

A workspace owner can publish one resource's data (a website, product catalog or FAQ) as an anonymous, read-only MCP endpoint ([how to publish](resource-tokens-guide.md#publishing-a-resource-as-a-public-mcp-endpoint); the operator enables it with `MCP_PUBLIC_ENDPOINTS_ENABLED`). Visitors connect **without signing in and without a key**:

```
https://your-domain.com/mcp/public/pmcp_<22 characters>
```

- **Claude (claude.ai / Desktop):** add a custom connector with that URL and no authentication.
- **ChatGPT (developer mode):** add a connector with that Server URL and authentication "No authentication".
- **Claude Code:** `claude mcp add --transport http acme-catalog https://your-domain.com/mcp/public/pmcp_…`
- **Codex CLI:** add the endpoint to `~/.codex/config.toml` with a fixed, meaningless `Authorization` value. The endpoint ignores it (never put a real key there), and Codex then does not look for a sign-in:

  ```toml
  [mcp_servers.acme-catalog]
  url = "https://your-domain.com/mcp/public/pmcp_…"
  http_headers = { Authorization = "Bearer public" }
  ```

  `codex mcp add acme-catalog --url https://your-domain.com/mcp/public/pmcp_…` also works, but opens the sign-in of the main `/mcp` server ([#3330](https://github.com/kagura-ai/memory-cloud/issues/3330)): Codex looks for OAuth metadata at the root of the host and finds the one of `/mcp`. No sign-in is needed: close the page and stop the command with Ctrl+C. The entry is already saved and its tools work, although `codex mcp list` shows "Not logged in". An endpoint under the owner's own domain (below) is added without a sign-in. Checked against codex-cli 0.145.0 and 0.180.0.
- **Under the owner's own domain** ([#2809](https://github.com/kagura-ai/memory-cloud/issues/2809)): when the operator allows custom domains and the owner has verified one, the same endpoint also answers at `https://<custom host>/mcp`, for example `https://mcp.example.org/mcp` (also with `?tools=`). It is the same endpoint — the same tools, sessions, limits and budget — so either URL works; use the host name exactly as the owner gives it (lower case). Only `/mcp` is served under that host: every other path answers `404`. When the owner removes the domain, or it stops being verified, it answers `404` like an unpublished endpoint ([Public MCP custom domains](public-mcp-domains.md)).
- Any Streamable HTTP client works: both the `initialize` handshake and stateless MCP 2026-07-28 requests are served, and the server never answers with an authentication challenge.

The endpoint lists exactly five read-only tools, all bound to the one published dataset, so no `context_id` is needed: `get_context_info` (the dataset's public name, description and usage guide — call it first), `recall` (search), `reference` (an entry's full text, paged with `content_offset`), `explore` (related entries) and `list_tags` (categories for `recall`'s `tags` filter). Response fields: [MCP Tools › Public endpoint tools](mcp-tools.md#public-endpoint-tools).

- `?tools=recall,reference` on the URL lists and allows fewer of the five; nothing on the URL adds a tool (`profile=`, `add_tools=` are ignored). Any other tool name answers `unknown_tool`.
- A credential sent to this URL is ignored — the answers are the same public ones.
- Limits are per endpoint and per session (a client connection, not a person): by default 120 tool calls a minute for all visitors together and 30 per session; over the limit a call returns `rate_limit_exceeded` with `retry_after_seconds`. The limits use no IP address, and the application stores none in its usage events; the application server's access log records the client address it sees ([item 13](public-mcp-usage-events.md#what-a-public-call-leaves-on-the-server)).
- The operator can also bound all public endpoints of a workspace together over seven days ([Public usage budget](public-usage-budget.md)). When that allowance is used, tool calls return `usage_budget_exhausted` with `retry_after_seconds` (at most 3600; retry then) until the period ends; `initialize`, `tools/list`, `ping` and `server/discover` keep answering, and the data and the URL stay.
- A call is counted without its query text; a search's embedding is cached for 24 hours. Everything a call leaves on the server: [What a public call leaves on the server](public-mcp-usage-events.md#what-a-public-call-leaves-on-the-server).
- When the owner unpublishes, or the data stops being public, the URL answers `404` from the next request on, also for clients that are already connected. A client may show a cached tool list for up to 5 minutes (`ttlMs`), but every call is refused.

## Other MCP Clients / REST API

Any MCP-compatible client can connect via Streamable HTTP. For clients without MCP support, use the REST API directly:

```bash
# Search memories
curl -X POST -H "Authorization: Bearer kagura_{your_key}" \
  -H "Content-Type: application/json" \
  -d '{"query": "your search", "context_id": "..."}' \
  http://localhost:8080/api/v1/memories/search
```
