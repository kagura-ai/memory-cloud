# Troubleshooting

Solutions to client-configuration and environment-specific setup problems. If your issue is not listed here, check the [Getting Started](getting-started.md) guide or open an issue.

## A tool I expect is missing from my client

**The default tool list is the core profile (since v0.93.0).** The client lists `remember`, `recall` and the other core tools, but not, say, `list_edges`, `list_files`, `get_sleep_report` or `secret_get`. `describe_tools` names the hidden ones from inside the session; to use one, put `?profile=full` (or `?tools=a,b`) on the URL and reconnect — most clients let the model call listed tools only.

Look at the endpoint URL your client stores — `"url"` in `.mcp.json` / `.gemini/settings.json`, `url` in `~/.codex/config.toml`, or the URL field of the connector form:

| URL ends with | The client lists |
|---|---|
| `/mcp` (or `?profile=core`) | Core tools (default) — the 22 core memory and context tools (see Tool Profiles). `explore`, Sleep, analyses, files, edge edits and listings (only `create_edge` is in core), secrets, resources and the agent control plane are left out; `describe_tools` lists them |
| `?profile=full` | All tools |
| `?tools=…` | Exactly the names in the list |
| `?add_tools=…` | The profile (core by default) plus the names in the list; ignored next to `?tools=` |

The missing tool is still **callable** — a profile filters the list, not access — but most clients only offer what they list. To see it, add its name to `?add_tools=` (or to `?tools=` when the URL has an allowlist), or use `?profile=full`, then restart or reconnect the client so it lists tools again. Background: [Tool Profiles](mcp-tools.md#tool-profiles).

## A Kagura tool fails with `invalid_token` or `insufficient_scope`

An MCP entry that worked now answers `401` with `WWW-Authenticate: Bearer error="invalid_token"` (the token expired, was revoked, or was issued for another server; Claude Code's `/mcp` shows the entry as needing authentication), or a write tool answers `403` with `error="insufficient_scope"` (an OAuth token without `memory:write` — see [OAuth scopes](mcp-tools.md#oauth-scopes)).

**If the entry points at the right server, sign the connection in again** — the server is fine. A wrong URL is a setup problem instead (`/kagura-memory:setup --check`).

- **Claude Code:** run `/kagura-memory:login`. It finds how the entry authenticates (Claude Code OAuth, a `kagura-mcp` CLI profile or a Bearer API key), names the one step that signs it in again, and checks the result with one `list_contexts` call. Claude Code's built-in `/login` is your Anthropic account sign-in and does not touch the Kagura connection.
- **Codex CLI:** `codex mcp login kagura-memory` for an OAuth entry (after `insufficient_scope`, add `--scopes` with the challenge's `scope`, comma-separated), or ask the kagura-memory skill to log in again.

After `insufficient_scope`, re-authorize with exactly the `scope` the challenge names — the token's scopes plus the missing one — never the missing scope alone. Details for every client: [Sign in again](mcp-clients.md#sign-in-again).

## Codex CLI — `bearer_token is not supported for streamable_http`

Codex fails to start, or `codex mcp list` fails, with:

```
bearer_token is not supported for streamable_http
```

**You copied a pre-fix snippet.** Earlier versions of this documentation and of the web UI's Codex tab wrote the API key into `~/.codex/config.toml` as `bearer_token = "…"`, next to a `type = "http"` line. Codex (checked against `rust-v0.155.1`) does not accept an inline token on an HTTP server, and because it validates `mcp_servers` as one map, the **whole `config.toml` fails to load** — every other server in the file is gone too — until the key is removed. `type` is not a Codex key either: it is ignored by default and an "unknown configuration field" error under `codex --strict-config`.

Replace the entry with the two keys Codex reads, and put the key itself in the environment Codex starts from:

```toml
[mcp_servers.kagura-memory]
url = "http://localhost:8080/mcp"
bearer_token_env_var = "KAGURA_API_KEY"
```

```bash
export KAGURA_API_KEY="kagura_{your_api_key}"
```

`codex mcp add kagura-memory --url "…" --bearer-token-env-var KAGURA_API_KEY` writes the same entry; see [Getting Started → Codex CLI](getting-started.md#codex-cli). Keep the key out of `config.toml`: `bearer_token_env_var` (or `env_http_headers`) is how Codex takes it from the environment.

## Codex CLI — kagura-memory hooks never run

The plugin is installed, but no guardrail ever reaches the model and `/hooks` shows no activity. Each item below is one visible symptom; the session-start notice (a UI warning, not model context) names the one that applies.

1. **Not trusted.** Codex skips plugin-bundled hooks until you review them: open `/hooks`, trust the `kagura-memory@kagura-memory-cloud` entries, restart. Codex prints a startup warning while a review is pending, and asks again after a release that changes `hooks/hooks.json` — the trust hash covers the hook definitions, not the script.
2. **Python.** The hooks need `python3` on `PATH` outside the project directory: 3.9+ to match, 3.11+ to read the credentials (`tomllib`). Below 3.11 the notice reads `Codex credentials need Python 3.11+; no fetch at session start or refresh, tool events use the existing cache only` — nothing is fetched, and a cache written earlier by a 3.11+ interpreter is still delivered.
3. **No `config.json`.** Without `${CODEX_HOME:-~/.codex}/plugins/data/kagura-memory-*/config.json` every hook is a silent no-op — ask the skill to "turn on Kagura guardrails". A non-UUID `context_id` prints `config.json context_id is missing or invalid; hooks stay idle`.
4. **Unsupported server entry.** The hooks read the user-level `[mcp_servers.kagura-memory]` only: `url` plus exactly one of `bearer_token_env_var`, `env_http_headers.Authorization`, `http_headers.Authorization`. An OAuth-only entry, an `http_headers_helper`, two Authorization sources, an unset variable or an `http://` URL that is not loopback each print one `mcp_servers.kagura-memory… is missing or invalid; hooks stay idle` notice, and the hooks make no request. A project `.codex/config.toml` is never read.
5. **Legacy marketplace.** If `/hooks` lists idle hooks whose commands mention `${CLAUDE_PLUGIN_ROOT}`, Codex loaded the Claude Code plugin through `.claude-plugin/marketplace.json`; install from `.agents/plugins/marketplace.json` instead.
6. **`server unreachable` at session start.** A cache up to 24 hours old is still used; an older cache is renamed `.stale` and the hooks stay quiet until the server answers again.

## Claude Code — kagura-memory hooks never run

`/kagura-memory:setup --check` answers all of this in one pass: it names the MCP entry in effect, probes the endpoint without credentials, and runs the hook once. By hand:

1. **`server_url` is not the MCP endpoint.** The hook POSTs `tools/call load_guardrails` to `server_url` exactly as given, so it must end in `/mcp` or `/mcp/w/<workspace-id>`; the site root answers `http 405`. The session-start notice then reads `server_url must be the MCP endpoint, e.g. https://<host>/mcp or https://<host>/mcp/w/<workspace-id>, not the site root` — the plugin option is wrong, not the network.
2. **The MCP entry you edited is not the one in effect.** A `local`-scope entry (`~/.claude.json` → `projects[…].mcpServers`) silently shadows a `project` one of the same name. `claude mcp get kagura-memory` prints the winner's scope and URL; `claude mcp list` flags conflicting scopes. `claude mcp get` also prints configured headers and environment variables with their values, so pipe it through `sed -E 's/^(    [A-Za-z0-9_-]+)([:=]).*/\1\2 <redacted>/'` before pasting the output anywhere. An entry whose command is `kagura-mcp` (written by `kagura setup claude --profile <name>`) has no URL of its own: it forwards to its `--server` argument, or else to the CLI profile's server + `/mcp` (`kagura auth list`), and from `kagura-mcp` 0.39.0 its `--guardrails <off|context-id>` and `--tool-profile <name>` arguments set `?guardrails=` and `?profile=` on that URL, replacing any value `--server` carries. So an entry with `--guardrails off` is already in the hooks lane; before 0.39.0 the query can only come from `--server`.
3. **Two plugin installs.** A claude.ai-synced install next to a marketplace install makes Claude Code pick one and warn. `claude plugin details kagura-memory@<marketplace>` shows which one lists `Hooks (5)`; uninstall the other.
4. **Nothing configured.** With none of `server_url`, `api_key`, `context_id` set the hooks are silent by design; a half-finished configuration prints one notice naming the field. The hooks authenticate with a Bearer API key only — an OAuth MCP entry still needs `api_key`.
5. **Not a new session yet.** The fetch happens at `SessionStart`: start a new session, or `/clear`. `ls "$HOME/.claude/plugins/data/"kagura-memory-*/guardrails/` shows `<context_id>.json` once a fetch has succeeded.
6. **`server unreachable` at session start.** A cache up to 24 hours old is still used; an older cache is renamed `.stale` and the hooks stay quiet until the server answers again.

Changing the MCP URL of an entry authenticated with **OAuth** (for example to add `?guardrails=off`) disconnects it: tokens are stored per endpoint, so every Kagura tool disappears until you re-run `/mcp` and sign in again.

## WSL2 + Claude Code — MCP OAuth callback fails (default NAT networking)

**This is a WSL networking issue, not a Kagura Memory Cloud server bug.** The server-side OAuth path is healthy — the resolved server-side cousin of this report was [#689 / PR #692](https://github.com/kagura-ai/memory-cloud/pull/692) (DCR no longer issues a `client_secret` for public `auth_method="none"` clients), deployed 2026-05-17. The remaining problem is purely the WSL2 NAT network isolation between the WSL listener and the Windows browser.

### Symptom

When you run Claude Code **inside WSL2** and start the MCP OAuth flow against a remote MCP endpoint (e.g. `https://your-domain.com/mcp`):

1. `wslview` (or `cmd.exe /c start`) launches the authorize URL in a **Windows** browser.
2. After consent, the browser redirects to `http://localhost:<port>/callback?code=...` — which hits **Windows'** loopback.
3. Claude Code's callback listener is bound on the **WSL side** `127.0.0.1:<port>` — so it never receives the redirect.
4. The browser shows "connection refused" / "site can't be reached" after you press **Continue to *app name*** on the page described below.
5. Dynamic Client Registration (DCR) may run twice (two different `client_id` values and ephemeral ports), because the first attempt's listener never receives the callback and the SDK re-registers.

### Quick recovery — paste the callback URL

After you approve a client whose redirect URI is a loopback address (`localhost`, `127.0.0.1`, `[::1]`), Kagura Memory Cloud shows a **Return to *app name*** page instead of redirecting straight away. It holds the full callback URL (with `code` and `state`) in a read-only field and a **Continue to *app name*** button that performs the redirect. When the callback does not reach the client:

1. Copy the whole URL from that page — or from the address bar of the browser's error page.
2. Paste it where the client asks for it. In Claude Code, the `/mcp` sign-in screen shows *"If the redirect page shows a connection error, paste the URL from your browser's address bar"* while it waits; paste the full URL there (a bare code is not accepted).

The URL works once and only for a few minutes, and it must come from the sign-in that is waiting — start `/mcp` again if it expired. The fixes below remove the need to paste.

### Diagnosis

WSL2's **default `nat` networking mode** gives Windows and WSL2 each their **own** `127.0.0.1` loopback — packets do not cross between them. The OAuth auto-callback design (the RFC 8252 native-app loopback pattern) assumes a single `localhost` namespace, which `nat` mode violates.

You are affected if:

- `[wsl2] networkingMode` is unset or set to `nat` (the default), **and**
- Claude Code runs inside WSL with the browser launched via `wslview` / `cmd.exe /c start`.

Confirmed on WSL 2.6.1 + kernel `6.6.87.2-microsoft-standard-WSL2`.

### Fix 1 — Enable mirrored networking (recommended)

`mirrored` mode shares the Windows network stack with WSL, so `localhost:<port>` from the Windows browser reaches the WSL listener directly. Requires **WSL 2.0.0+ on Windows 11 22H2+**.

Edit `C:\Users\<YourName>\.wslconfig`:

```ini
[wsl2]
networkingMode=mirrored
```

Then, in PowerShell:

```powershell
wsl --shutdown
```

Restart WSL and retry the OAuth flow. See Microsoft's docs on [mirrored mode networking](https://learn.microsoft.com/en-us/windows/wsl/networking#mirrored-mode-networking) for prerequisites and known limitations.

### Fix 2 — Use the Device Authorization Grant (RFC 8628)

If your client supports the device-flow profile, it can avoid the localhost callback entirely. Kagura's `/device` endpoint is wired into the OAuth path ([#635 / PR #636](https://github.com/kagura-ai/memory-cloud/pull/636), [#639 / PR #642](https://github.com/kagura-ai/memory-cloud/pull/642), shipped 2026-05-13), and `kagura-cli` already uses this path. The device flow displays a user code to enter in any browser — there is no loopback redirect to be isolated by NAT.

### Fix 3 — Use API key (Bearer) auth instead of OAuth

OAuth is optional. You can skip the callback entirely by configuring a Bearer API key:

1. Open the web UI → **Workspace → Integrations → API Keys** and create a key (it looks like `kagura_...`).
2. Configure the `kagura-memory` MCP server in `~/.claude.json` (global) or your project's `.mcp.json`:

   ```json
   {
     "mcpServers": {
      "kagura-memory": {
        "type": "http",
        "url": "https://your-domain.com/mcp",
        "headers": {
          "Authorization": "Bearer kagura_{your_api_key}"
        }
      }
     }
   }
   ```

3. Restart Claude Code. No browser callback is involved, so NAT isolation no longer matters.

> `.mcp.json` is in `.gitignore` — never commit it (it contains API keys).

### Related

- [#689 / PR #692](https://github.com/kagura-ai/memory-cloud/pull/692) — DCR `client_secret` for `auth_method="none"` (the prior visible-error twin of this issue; independently fixed and deployed).
- [#635 / PR #636](https://github.com/kagura-ai/memory-cloud/pull/636) + [#639 / PR #642](https://github.com/kagura-ai/memory-cloud/pull/642) — Device Authorization Grant (RFC 8628) wired into the OAuth path.
