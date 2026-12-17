# Microsoft 365 Copilot: the `microsoft` Tool Profile and OAuth Client

This page describes how the Remote MCP server is connected to Microsoft 365 Copilot as a plugin or connector with OAuth 2.0 ([#2778](https://github.com/kagura-ai/memory-cloud/issues/2778), [#3167](https://github.com/kagura-ai/memory-cloud/issues/3167)): the MCP URL to register, the OAuth client to create and who should own it, the Teams developer portal registration, the app package and how to build it, the check with a user of a second workspace, which tools Copilot asks the user to confirm, and the validation targets with how to measure them. It describes the code; it makes no compliance claim. The publisher-side steps (Partner Center enrollment, verification) happen outside this repository.

## 1. MCP URL

```
https://example.com/mcp?profile=microsoft
```

`?profile=microsoft` is an alias of [`?profile=google`](google-connected-apps.md): the same tools, descriptions, annotations, server instructions and replies, from one implementation. Copilot runs only `readOnlyHint: true` tools without asking, asks before every other tool, and its Researcher agent uses read-only tools only; on this view `recall` is read-only (`readOnlyHint: true`, no learning writes), so search works in every Copilot experience. Like the google view, it never carries service notices (#2762). What the view changes compared with the default surface is listed in [Google Connected Apps › What the profile changes](google-connected-apps.md#2-what-the-google-profile-changes) and [MCP Tools › The `google` profile](mcp-tools.md#the-google-profile).

- Use the bare `/mcp` form for a plugin that many users share. Each user's calls run in their own workspace (the one selected in the web UI). The pinned form `/mcp/w/<workspace_id>?profile=microsoft` sends every user to that one workspace, and users who are not members of it get `403`.
- `?context=<context_id>` can be added for a single-tenant deployment whose users share one context. Do not add `?tools=`: an explicit allowlist wins over `profile`, and the URL is then no longer this view.

## 2. The OAuth client

Microsoft's dynamic client registration needs a client secret ("DCR without a client secret isn't supported yet"), and this server's DCR registers public clients only, so the Microsoft client is a **static confidential client**. Create it as a custom OAuth app on the credentials page, or with the API:

```http
POST /api/v1/oauth/clients
Content-Type: application/json

{
  "client_name": "Microsoft 365 Copilot",
  "redirect_uris": ["https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect"]
}
```

The response carries `client_id` and `client_secret`. The secret is shown once (and stays visible for 10 minutes), so copy it into the Teams developer portal (below) straight away.

- **Redirect URI.** Exactly `https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect`, the one URI Microsoft uses for every plugin. Matching is exact: another path, a trailing slash, a query, another host or `http` is refused at `/authorize`.
- **Client authentication.** The client is created for `client_secret_post` (the secret in the token request body). `client_secret_basic` (HTTP Basic) works too when the client is created with `"token_endpoint_auth_method": "client_secret_basic"` (API only). The server accepts only the client's current method, so if the token exchange fails with `invalid_client` although the secret is right, switch the method with `PUT /api/v1/oauth/clients/<client_id>` and `{"token_endpoint_auth_method": "client_secret_basic"}` (or back to `client_secret_post`); the client ID and secret stay the same, so the Teams registration needs no change.
- **Who can sign in.** Any user of any workspace. The authorize and token endpoints check only the client, its secret and the redirect URI; the token is the signing-in user's, and their tool calls run with their own roles in their own workspaces. The client's own account and workspace grant nothing.

### Who should own the client

The client belongs to the account that created it (`owner_id`) and to that account's workspace at the time (`workspace_id`). That account edits it; that workspace's owner (and its admins, when the account is a member or viewer there) can also revoke its secret or delete it from the member's credentials. Revoking issues no new secret and ends every sign-in through the client (its tokens are revoked); only the owning account generates a new secret. Create it from an **operator account** (a shared, role-owned account, not a personal one) that owns the workspace it is created in, so that no other member can revoke or delete it:

- Deleting the owning account, deleting that workspace, or removing the account from that workspace (which deletes its credentials there) deletes the client, and every Copilot user's connection stops working.
- Regenerating the secret stops token refreshes for every user until the new secret is in the Teams registration.
- Changing the redirect URI to anything else breaks sign-in.

### Refresh tokens

Every refresh returns a new refresh token, and the previous one stops working (refresh-token rotation, RFC 6819 §5.2.2.3). Microsoft's token store keeps the newest token; Microsoft's documentation does not forbid rotation. (Google's connected-apps program does, which is why [#2773](https://github.com/kagura-ai/memory-cloud/issues/2773) keeps refresh tokens for Google's client only; see [MCP Client Setup › Google connected apps](mcp-clients.md#google-connected-apps).) A user who signs out of the agent in Copilot clears only Microsoft's stored token. The grant on this server ends when the client calls `/revoke`, when the user's password is reset (which revokes every OAuth/MCP grant) or when the account is erased; the Connected apps list in Settings shows the grant but has no per-app revoke.

## 3. Teams developer portal: OAuth client registration

In the Teams developer portal, **Tools → OAuth client registration → New OAuth client registration** (Microsoft's guide: [Configure OAuth 2.0 authentication](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/plugin-authentication-oauth)):

| Field | Value |
|---|---|
| Registration name | Any name, e.g. `Kagura Memory` |
| Base URL | The MCP URL of the plugin manifest: `https://example.com/mcp?profile=microsoft` |
| Restrict usage by org | **Any Microsoft 365 organization** for a listing; **My organization only** while testing in one tenant |
| Restrict usage by app | **Any Teams app** (Microsoft: a registration bound to one Teams app ID makes every MCP tool call fail with `404`) |
| Client ID | `client_id` from step 2 |
| Client secret | `client_secret` from step 2 |
| Authorization endpoint | `https://example.com/api/v1/oauth/authorize` |
| Token endpoint | `https://example.com/api/v1/oauth/token` |
| Refresh endpoint | `https://example.com/api/v1/oauth/token` (the same endpoint) |
| Scope | `memory:read memory:write memory:delete offline_access` |
| Enable PKCE | On (the server supports `S256` only) |

The endpoints are the ones `/.well-known/oauth-authorization-server` publishes. Saving the registration gives an **OAuth client registration ID** (the auth config ID). It is the build input `OAUTH_REGISTRATION_ID` of the app package (next section), which puts it in the connector's authorization object, `"authorization": {"type": "OAuthPluginVault", "referenceId": "<ID>"}`, or, for the declarative-agent variant, in the plugin runtime's `"auth": {"type": "OAuthPluginVault", "reference_id": "<ID>"}`. The federated connector submission asks for the same ID ("OAuth reference ID for your Microsoft registration").

## 4. The app package

[`integrations/microsoft-365/`](../integrations/microsoft-365/README.md) holds the package source: a federated connector (app manifest 1.30, `agentConnectors[]` with `toolSource.remoteMcpServer`, the form Microsoft's connector submission asks ISVs for) and, as an alternative, a declarative agent with an MCP action. Both discover the tools from `tools/list`, so the package carries no copy of the tool list. The listing text drafts (name, descriptions, synonyms, sample prompts with expected responses, the tool table generated from the code, links) are in [`LISTING.md`](../integrations/microsoft-365/LISTING.md).

The deployment's URL and the registration are build inputs, never part of the repository:

```bash
MCP_SERVER_URL='https://example.com/mcp?profile=microsoft' \
OAUTH_REGISTRATION_ID='<OAuth client registration ID>' \
APP_ID='<GUID, the same for every version>' \
APP_VERSION='1.0.0' \
  make m365-package
```

The build fails when an input is missing, still a placeholder or malformed (the URL must be https with `profile=microsoft` and without `tools=`), validates every file against the JSON schema its `$schema` names (downloaded from `developer.microsoft.com`; `M365_ARGS=--offline` skips only that step), and writes `integrations/microsoft-365/build/kagura-memory-m365-connector-<version>.zip` with the manifest and both icons at the zip root. `M365_ARGS='--variant agent'` builds the declarative-agent package. Upload the zip to Microsoft's validator (<https://dev.teams.microsoft.com/tools/store-validation>) before submitting it.

To try the package in one tenant before the listing, register the OAuth client in the portal for **My organization only**, build with that registration's ID, and upload the zip as a custom app (Teams admin center, or Microsoft 365 Agents Toolkit). For the listing, build again with the **Any Microsoft 365 organization** registration's ID.

## 5. Test with a user of a second workspace

The client belongs to the operator account; everyone else signs in through it. Before submitting, check that path with a test account that is **not** a member of the operator's workspace:

1. Create the test account and let it create its own workspace, with one context and a memory or two.
2. In Microsoft 365 Copilot (the tenant where the package is installed), sign in to the connector with the test account. The consent page names the client; after approval, Copilot holds a token for the test account.
3. Ask for something read-only ("Which memory contexts do I have?"). Copilot runs it without asking, and the answer lists the test account's contexts, not the operator's.
4. Ask Copilot to save a note. Copilot asks first; after approval, the memory appears in the test account's workspace in the web UI.
5. Leave the connection for longer than an access token lives (one hour) and ask again: the call works, because Microsoft's token store refreshed the token. Each refresh issues a new refresh token (rotation).

If the token exchange or a refresh fails with `invalid_client` although the client ID and secret are right, Microsoft sends the secret the other way than the client is registered for: switch `token_endpoint_auth_method` with `PUT /api/v1/oauth/clients/<client_id>` (section 2). `backend/tests/integration/test_oauth_cross_workspace_client_db.py` pins the token part of steps 2, 3 and 5 on PostgreSQL for both authentication methods: the test account gets a token, a read-only call lists only its own contexts, and the refresh token rotates. It does not save a note or look at the consent page, so step 4 and the consent page check stay manual.

## 6. Tools Copilot asks to confirm

Copilot asks before every tool whose `readOnlyHint` is `false`. On this view those are the tools that write:

- `remember`, `remember_batch`, `update_memory`, `forget`, `restore_memory`, `create_edge`, `create_context`, `update_context`, `delete_context`, `feedback`

On this view `update_context` cannot change a context's `store_turns` setting ([#3091](https://github.com/kagura-ai/memory-cloud/issues/3091); `validation_error`), and `get_context_info` / `bootstrap` do not serve its `store_turns` block, as on the [Google view](google-connected-apps.md).

These run without a prompt and are what the Researcher agent can use: `recall`, `reference`, `recall_upcoming`, `load_pinned`, `get_context_info`, `list_contexts`, `list_tags`, `list`, `changes_since`, `bootstrap`.

Every listed tool has a `title` and explicit `readOnlyHint` / `destructiveHint` / `idempotentHint` / `openWorldHint` annotations; `backend/tests/mcp_server/test_microsoft_profile.py` pins this list.

## 7. Validation targets

Microsoft's validation guidelines for agents ask for the following; whether they also apply to connectors is not stated. The repository checks what the code decides; the operator measures the deployment.

| Target | Where it is decided | How to check it |
|---|---|---|
| No redirects | Code | `/mcp`, `/mcp/`, `/mcp/w/<id>` and `/mcp/w/<id>/`, with and without `?profile=microsoft`, answer the request themselves: `200` with a token, `401` with `WWW-Authenticate: Bearer … resource_metadata="…"` without one, never `3xx` (`test_microsoft_profile.py`). The `resource_metadata` URL (`/.well-known/oauth-protected-resource`) answers `200`; only the path-suffixed form `/.well-known/oauth-protected-resource/mcp` answers `301` to it. On the deployment: `curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' -X POST https://example.com/mcp?profile=microsoft` prints `401` and no redirect URL. |
| HTTPS with TLS 1.2 or later, on the publisher's verified domain | The reverse proxy / load balancer | `openssl s_client -connect example.com:443 -tls1_1 </dev/null` must fail; `-tls1_2` and `-tls1_3` must connect. The certificate's name must be the verified domain. |
| Tool calls under 30 s | Mostly the deployment (database, vector store, embedding provider) | The server's own limits per tool are in `backend/src/mcp_server/tools/_constants.py` (`TOOL_TIMEOUTS`): on this view `remember`, `update_memory` and `delete_context` 30 s, `recall` 60 s, `remember_batch` 300 s, `forget`, `reference`, `create_edge`, `get_context_info`, `list_contexts`, `list_tags`, `create_context` and `update_context` 10–15 s, and the tools without an entry (`recall_upcoming`, `load_pinned`, `feedback`, `list`, `changes_since`, `bootstrap`) the 60 s default. Each is overridable with `MCP_TIMEOUT_<TOOL>` (the default with `MCP_TIMEOUT_DEFAULT`). A limit above 30 s only matters when a call is that slow; measure the real distribution below. |
| Latency p50 ≤ 2 s, p75 ≤ 5 s, p99 ≤ 9 s | The deployment | Time `tools/call` for `recall` and `remember` from outside the network, through the same URL, with a test account's OAuth token: a small MCP client script that initializes once and then times a few hundred calls of each, spread over a day, and reports the percentiles. Count the whole round trip (what Copilot sees), not the server's own log timing. Use a test context, since `remember` stores memories. |
| 99.9 % availability | The deployment | An external uptime check against the MCP URL (expecting `401` without a token) and the provider's incident history. |

## 8. Where it lives in the code

- `backend/src/mcp_server/tools/_profiles.py` — `PROFILES["microsoft"]`, `GOOGLE_VIEW_PROFILES`, `is_google_view()` (true for both names).
- `backend/src/mcp_server/tools/_google_profile.py` — the shared prose overrides, `recall` annotations, instructions and reply scrub.
- `backend/tests/mcp_server/test_microsoft_profile.py` — the alias equals the google view on every path (list, both transports, instructions, replies, `recall`'s learning switch), the annotations Copilot checks, and the no-redirect paths.
- `backend/tests/api/test_oauth_microsoft_redirect_uri.py` — the exact Teams redirect URI.
- `backend/tests/integration/test_oauth_cross_workspace_client_db.py` — on PostgreSQL: a client created by one account is authorized by a user of another workspace, whose calls run as that user and whose refresh token rotates, with either client authentication method.
- `integrations/microsoft-365/` — the app package source, icons, listing drafts and build; `backend/tests/test_m365_package.py` runs the build offline and holds the listing's tool table to the `microsoft` profile.

A profile is a view, not an authorization boundary ([Tool Profiles](mcp-tools.md#tool-profiles)), with one exception for the connector policies: On this view a `tools/call` naming `describe_tools` or `guide` is answered `unknown_tool`; every other registered tool stays callable under the usual role checks.
