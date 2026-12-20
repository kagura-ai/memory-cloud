# Microsoft 365 Copilot: the `microsoft` Tool Profile and OAuth Client

This page describes how the Remote MCP server is connected to Microsoft 365 Copilot as a plugin or connector with OAuth 2.0 ([#2778](https://github.com/kagura-ai/memory-cloud/issues/2778), [#3167](https://github.com/kagura-ai/memory-cloud/issues/3167)): the MCP URL to register, the deployment-defined OAuth client and how it is configured, the Teams developer portal registration, the app package and how to build it, the check with a user of a second workspace, which tools Copilot asks the user to confirm, and the validation targets with how to measure them. It describes the code; it makes no compliance claim. The publisher-side steps (Partner Center enrollment, verification) happen outside this repository.

## 1. MCP URL

```
https://example.com/mcp?profile=microsoft
```

`?profile=microsoft` is an alias of [`?profile=google`](google-connected-apps.md): the same tools, descriptions, annotations, server instructions and replies, from one implementation. Copilot runs only `readOnlyHint: true` tools without asking, asks before every other tool, and its Researcher agent uses read-only tools only; on this view `recall` is read-only (`readOnlyHint: true`, no learning writes), so search works in every Copilot experience. Like the google view, it never carries service notices (#2762). What the view changes compared with the default surface is listed in [Google Connected Apps › What the profile changes](google-connected-apps.md#2-what-the-google-profile-changes) and [MCP Tools › The `google` profile](mcp-tools.md#the-google-profile).

- Use the bare `/mcp` form for a plugin that many users share. Each user's calls run in their own workspace (the one selected in the web UI). The pinned form `/mcp/w/<workspace_id>?profile=microsoft` sends every user to that one workspace, and users who are not members of it get `403`.
- `?context=<context_id>` can be added for a single-tenant deployment whose users share one context. Do not add `?tools=`: an explicit allowlist wins over `profile`, and the URL is then no longer this view.

## 2. The OAuth client

Microsoft's dynamic client registration needs a client secret ("DCR without a client secret isn't supported yet"), and this server's DCR registers public clients only, so the Microsoft client is a **static confidential client**. It is a **deployment-defined client** ([#3262](https://github.com/kagura-ai/memory-cloud/issues/3262)): the server's configuration defines it, and it belongs to no user and no workspace. The setting is described in [Deployment › Deployment-defined OAuth clients](deployment.md#deployment-defined-oauth-clients-issue-3262).

1. Generate the client secret and its SHA-256 digest:

   ```bash
   python3 -c 'import hashlib,secrets; s=secrets.token_urlsafe(32); print(s); print(hashlib.sha256(s.encode()).hexdigest())'
   ```

   The first line is the client secret: it goes into the Teams developer portal (section 3) and nowhere else. The second line, the digest, goes into the setting. The server is given only the digest and stores neither.

2. Add the client to `OAUTH_DEPLOYMENT_CLIENTS` (one JSON array; the client ID is your choice, 3 to 48 letters, digits, `.`, `_` or `-`, not starting with `oauth_`):

   ```bash
   OAUTH_DEPLOYMENT_CLIENTS='[{"client_id":"example-copilot-connector","client_name":"Microsoft 365 Copilot","redirect_uris":["https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect"],"token_endpoint_auth_method":"client_secret_post","client_secret_sha256":"<the digest from step 1>"}]'
   ```

3. Restart the API. At startup it writes the client into `oauth_clients` as a system row with no owner and no workspace; a malformed value, or a client ID that another stored client already has, stops the start with a message naming the entry.

- **Redirect URI.** Exactly `https://teams.microsoft.com/api/platform/v1.0/oAuthRedirect`, the one URI Microsoft uses for every plugin. Matching is exact: another path, a trailing slash, a query, another host or `http` is refused at `/authorize`.
- **Client authentication.** `client_secret_post` (the secret in the token request body) or `client_secret_basic` (HTTP Basic), as set in `token_endpoint_auth_method` (default `client_secret_post`). The token endpoint accepts only the configured method, so if the token exchange fails with `invalid_client` although the secret is right, set the other method in the setting and restart; the client ID and secret stay the same, so the Teams registration needs no change.
- **Scope.** Without a `scope` key the client gets `openid memory:read memory:write memory:delete offline_access`; the portal's scope (section 3) asks for a part of it.
- **Who can sign in.** Any user of any workspace. The authorize and token endpoints check only the client, its secret and the redirect URI; the token is the signing-in user's, and their tool calls run with their own roles in their own workspaces.

### The client belongs to the deployment

No account and no workspace own the client. It appears in no credentials list or OAuth apps list, and no API edits it, rotates or revokes its secret, or deletes it; deleting an account or a workspace, or removing a member from a workspace, leaves it and every other user's connection as they are. Each user's own grant is listed under **Connected apps** in that user's settings, where the user can disconnect it.

Changes are operator steps, made in the setting and applied at the next restart:

- **Rotating the secret.** Generate a new secret and digest (step 1), put the digest in the setting, restart, and enter the new secret in the Teams registration. Until the registration has the new secret, token exchanges and refreshes fail with `invalid_client`. A rotation changes nothing in the database.
- **Changing the name, redirect URIs, scope or method.** Edit the entry and restart. The server updates the stored client, and each user who consents again afterwards receives the new-authorization email once. A narrower scope applies at each user's next code exchange or refresh: the new token keeps only the scopes the entry still lists, and a user whose grant has no `memory:` scope left signs in again. Access tokens issued before the restart keep their scope until they expire, within the hour. A wider scope reaches a user at their next sign-in, not at a refresh.
- **Removing the client.** Delete the entry and restart. Sign-ins, code exchanges, refreshes, revocation and introspection through the client stop at once; access tokens already issued run out within their hour. The stored client, the users' Connected apps entries and their refresh tokens stay: removing the client revokes no grant, and configuring the same `client_id` again makes those refresh tokens usable again without the users consenting again. To start without the earlier grants, use a new `client_id`.

### A client created from an account

Before #3262 this guide created the Microsoft client as a custom OAuth app of an operator account (`POST /api/v1/oauth/clients`). Such a client keeps working as it is. To move to the deployment-defined client: define it with a new client ID and secret (an `oauth_...` ID cannot be configured), create a new OAuth client registration with them in the Teams developer portal, build the app package with the new registration ID (section 4) and publish it. Once users have signed in through the new client, the owning account deletes the old one, which ends its tokens.

### Refresh tokens

Every refresh returns a new refresh token, and the previous one stops working (refresh-token rotation, RFC 6819 §5.2.2.3). Microsoft's token store keeps the newest token; Microsoft's documentation does not forbid rotation. (Google's connected-apps program does, which is why [#2773](https://github.com/kagura-ai/memory-cloud/issues/2773) keeps refresh tokens for Google's client only; see [MCP Client Setup › Google connected apps](mcp-clients.md#google-connected-apps).) A user who signs out of the agent in Copilot clears only Microsoft's stored token. The grant on this server ends when the user disconnects the app under **Connected apps** in Settings (their tokens and pending codes for the client are deleted; connecting again sends the new-authorization email again), when the client calls `/revoke`, when the user's password is reset (which revokes every OAuth/MCP grant) or when the account is erased.

## 3. Teams developer portal: OAuth client registration

In the Teams developer portal, **Tools → OAuth client registration → New OAuth client registration** (Microsoft's guide: [Configure OAuth 2.0 authentication](https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/plugin-authentication-oauth)):

| Field | Value |
|---|---|
| Registration name | Any name, e.g. `Kagura Memory` |
| Base URL | The MCP URL of the plugin manifest: `https://example.com/mcp?profile=microsoft` |
| Restrict usage by org | **Any Microsoft 365 organization** for a listing; **My organization only** while testing in one tenant |
| Restrict usage by app | **Any Teams app** (Microsoft: a registration bound to one Teams app ID makes every MCP tool call fail with `404`) |
| Client ID | The `client_id` of the setting (section 2) |
| Client secret | The secret generated in section 2 (not its digest) |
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

The client belongs to the deployment, and every user signs in through it. Before submitting, check that path with a test account that is **not** a member of the operator's workspace:

1. Create the test account and let it create its own workspace, with one context and a memory or two.
2. In Microsoft 365 Copilot (the tenant where the package is installed), sign in to the connector with the test account. The consent page names the client; after approval, Copilot holds a token for the test account.
3. Ask for something read-only ("Which memory contexts do I have?"). Copilot runs it without asking, and the answer lists the test account's contexts, not the operator's.
4. Ask Copilot to save a note. Copilot asks first; after approval, the memory appears in the test account's workspace in the web UI.
5. Leave the connection for longer than an access token lives (one hour) and ask again: the call works, because Microsoft's token store refreshed the token. Each refresh issues a new refresh token (rotation).

If the token exchange or a refresh fails with `invalid_client` although the client ID and secret are right, Microsoft sends the secret the other way than the client is configured for: set the other `token_endpoint_auth_method` in the setting and restart (section 2). `backend/tests/integration/test_oauth_deployment_client_flow_db.py` pins steps 2, 3 and 5 on PostgreSQL for users of two workspaces and both authentication methods: the consent page names the client, each user gets their own token, a read-only call lists only that user's contexts, and the refresh token rotates. It does not save a note, so step 4 stays manual.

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
- `backend/src/config/oauth_deployment_clients.py`, `backend/src/auth/deployment_clients.py`, `backend/src/services/oauth_deployment_clients.py` — the `OAUTH_DEPLOYMENT_CLIENTS` setting, the checks of a deployment-defined client against it, and the startup step that writes its system row.
- `backend/tests/config/test_oauth_deployment_clients_settings.py` — what the setting accepts and refuses; refusals never repeat a value.
- `backend/tests/auth/test_deployment_client_gate.py` — the secret, exact redirect URIs, method, grant types and scope of a deployment-defined client come from the setting; a stored client never answers for a configured ID.
- `backend/tests/integration/test_oauth_deployment_client_sync_db.py` — on PostgreSQL: the system row, restarts that write nothing, collisions that stop the start.
- `backend/tests/integration/test_oauth_deployment_client_flow_db.py` — on PostgreSQL: users of two workspaces authorize the client, call tools as themselves and refresh with rotation, with either client authentication method; exact redirect URIs, wrong secrets, rotation, removal and re-addition in the setting, the device authorization endpoint's refusal, the client's survival of a member's removal, a workspace's deletion and an account's erasure or deletion, disconnecting a grant, and the secret in no log line or response.
- `backend/tests/api/test_oauth_deployment_client_immutable.py` — the client is in no list and every route that changes OAuth clients refuses it.
- `backend/tests/integration/test_oauth_cross_workspace_client_db.py` — on PostgreSQL: a client created by one account is authorized by a user of another workspace, whose calls run as that user and whose refresh token rotates, with either client authentication method.
- `integrations/microsoft-365/` — the app package source, icons, listing drafts and build; `backend/tests/test_m365_package.py` runs the build offline and holds the listing's tool table to the `microsoft` profile.

A profile is a view, not an authorization boundary ([Tool Profiles](mcp-tools.md#tool-profiles)), with one exception for the connector policies: On this view a `tools/call` naming `describe_tools` or `guide` is answered `unknown_tool`; every other registered tool stays callable under the usual role checks.
