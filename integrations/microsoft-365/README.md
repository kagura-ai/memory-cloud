# Microsoft 365 Copilot app package

The source of the app package that connects Microsoft 365 Copilot to the
Remote MCP server's `microsoft` tool profile ([#3167](https://github.com/kagura-ai/memory-cloud/issues/3167);
the server side is [#2778](https://github.com/kagura-ai/memory-cloud/issues/2778)
and [docs/microsoft-365-copilot.md](../../docs/microsoft-365-copilot.md)).
The server URL and the OAuth registration are build inputs: nothing here names
a deployment.

Microsoft's documentation was read on **2026-12-14**; the pages are listed
under [Sources](#sources). Where the pages disagree or say nothing, the choice
made here and the reason are under [Open questions](#open-questions).

## Which package

Microsoft documents two ways for a third party to put a remote MCP server in
front of Microsoft 365 Copilot. Both are app packages (a `manifest.json` plus
icons in a zip); each has its own manifest and its own submission path.

| Variant | Folder | What it is | Use it for |
|---|---|---|---|
| **Federated connector** (default) | `connector/` | The app manifest's `agentConnectors[]` entry with `toolSource.remoteMcpServer`. After a tenant admin approves it, Copilot Chat, Word, Excel, Cowork and Researcher can use the tools. | The listing: Microsoft's "Submit a federated Microsoft 365 Copilot connector" page tells ISVs to package the connector this way and submit it through Partner Center. |
| Declarative agent with an MCP action | `agent/` | `copilotAgents.declarativeAgents` → `declarativeAgent.json` (v1.9) → `ai-plugin.json` (plugin manifest v2.4) with a `RemoteMCPServer` runtime. The tools are reachable only inside that agent. | An agent with its own instructions and conversation starters, or a fallback if the connector route is refused. |

Both use:

- **App manifest 1.30** (`$schema` `…/teams/v1.30/MicrosoftTeams.schema.json`), the newest version Microsoft lists as generally available. 1.31 exists (its schema resolves and the Agents Toolkit MCP template pins it) but is listed only under "What's new"; it adds nothing this package uses.
- **Dynamic tool discovery**: no `mcpToolDescription` / `mcp_tool_description`, so Copilot reads the tools from the server's `tools/list` (supported from manifest 1.29; Cowork always does this). The package carries no copy of the tool list that could drift from the server.
- **OAuth through the Teams Developer Portal**: `authorization.type` `OAuthPluginVault` with `referenceId` (connector) or `auth.type` `OAuthPluginVault` with `reference_id` (agent), both the OAuth client registration ID. The server's client is a deployment-defined static confidential client: the deployment's `OAUTH_DEPLOYMENT_CLIENTS` setting defines it, and it belongs to no user and no workspace. Its configuration and the portal registration are in [docs/microsoft-365-copilot.md](../../docs/microsoft-365-copilot.md).

## Files

| File | What it is |
|---|---|
| `connector/manifest.json` | App manifest template, federated connector |
| `agent/manifest.json`, `agent/declarativeAgent.json`, `agent/ai-plugin.json` | App manifest, declarative agent and plugin templates, agent variant |
| `color.png` | 192×192, full bleed, white background, the mark inside the central 120×120 safe area |
| `outline.png` | 32×32, white on transparent (every pixel white; the alpha channel carries the shape) |
| `source/kagura-logo-512-transparent.png` | The brand mark both icons are made from |
| `make_icons.py` | Regenerates both icons from the source (Pillow) |
| `build.py`, `build.sh` | Substitutes the inputs, checks, validates against the schemas, writes the zip |
| `LISTING.md` | Listing text drafts: name, descriptions, synonyms, sample prompts, tool table, links |
| `listing_tools.py` | Generates the LISTING.md tool table from the code (`--check`, `--write`) |

## Build

The templates carry four placeholders, all required:

| Variable | Value |
|---|---|
| `MCP_SERVER_URL` | The full MCP URL with the view selected: `https://<host>/mcp?profile=microsoft`. Must be https, must carry `profile=microsoft`, must not carry `tools=`. |
| `OAUTH_REGISTRATION_ID` | The Teams Developer Portal OAuth client registration ID (at most 128 characters). |
| `APP_ID` | A GUID for the app. Generate it once (`python -c 'import uuid; print(uuid.uuid4())'`) and keep it for every later version of the same app. |
| `APP_VERSION` | `MAJOR.MINOR.PATCH`; raise it for every package you upload. |

```bash
MCP_SERVER_URL='https://memory.example.com/mcp?profile=microsoft' \
OAUTH_REGISTRATION_ID='<registration ID>' \
APP_ID='<GUID>' \
APP_VERSION='1.0.0' \
  make m365-package                      # federated connector
  # or: integrations/microsoft-365/build.sh --variant agent
```

The build fails, listing every problem, when an input is unset, still a
placeholder (`${…}` or `<…>`) or malformed, when a placeholder is left in a
template, when a manifest names a file the package lacks, or when an icon has
the wrong size or colours. It then downloads each file's `$schema` from
`developer.microsoft.com` and validates the file against it, and writes
`integrations/microsoft-365/build/kagura-memory-m365-<variant>-<version>.zip`
(git-ignored) with every file at the zip root (the manifest's size depends on
the inputs):

```
schema validation: manifest.json: valid against https://developer.microsoft.com/json-schemas/teams/v1.30/MicrosoftTeams.schema.json
wrote …/integrations/microsoft-365/build/kagura-memory-m365-connector-1.0.0.zip
      9383  color.png
      2522  manifest.json
       975  outline.png
```

`--offline` skips the download and the schema validation (and says so); every
other check still runs. The schemas declare draft-04 but use later keywords
(`const`, `if`/`then`, `$defs`), so the build validates with a draft-07
validator, which applies them. Microsoft's own validator is the final word:
upload the zip at <https://dev.teams.microsoft.com/tools/store-validation>
before submitting.

`backend/tests/test_m365_package.py` runs the build offline in CI, checks the
icons and fails when the LISTING.md tool table no longer matches the
`microsoft` profile (`listing_tools.py --write` regenerates it).

## Publisher fields

`developer` (name, website, privacy and terms URLs), the app name and the
descriptions are Kagura AI's, and the links point at the public website. A
self-hosted deployment that publishes its own package changes them, together
with `LISTING.md`, and uses its own `APP_ID`.

## Open questions

What the documentation leaves open on 2026-12-14, and what this package does:

- **Write tools in a federated connector.** The submission page asks for the `readOnlyHint` annotation on every tool and talks of search and fetch tools; the custom connector page mentions tools that create, update or delete data. It does not say that write tools are refused. The connector serves the whole `microsoft` profile: every tool has a `title` and an explicit `readOnlyHint`, and Copilot asks before each tool whose `readOnlyHint` is `false`. If certification refuses the write tools, the agent variant is the documented route that keeps them.
- **Static OAuth registration.** The federated submission asks for the "OAuth reference ID for your Microsoft registration" (Teams Developer Portal, `OAuthPluginVault`), which is what the templates use. The client ID and secret in that registration are the server's deployment-defined client (`OAUTH_DEPLOYMENT_CLIENTS`, [#3262](https://github.com/kagura-ai/memory-cloud/issues/3262)). Microsoft's separate MCP server certification (Partner Center offer type "Apps and Agents for M365 and Copilot") instead stores static OAuth in Azure Key Vault (`AzureKeyVault`). This package does not target that program.
- **PKCE.** The OAuth plugin page has PKCE on by default; the MCP certification FAQ says PKCE is not supported there. The server supports `S256` and does not require PKCE from a confidential client, so either setting works.
- **Manifest 1.31.** Not used; see above. Switching means changing `$schema` and `manifestVersion` together.
- **Synonyms** have no manifest field; they go into the submission form (`LISTING.md`).
- **Host support per auth type.** Microsoft warns that a schema value does not guarantee support in every host; a community report says OAuth tool calls failed in Cowork (not confirmed by Microsoft). Test in each host before submitting.

## Sources

Read on 2026-12-14:

- Submit a federated Microsoft 365 Copilot connector: <https://learn.microsoft.com/en-us/microsoft-365/copilot/connectors/submit-federated-connector>
- Set up custom federated connectors: <https://learn.microsoft.com/en-us/microsoft-365/copilot/connectors/set-up-custom-federated-connectors>
- Configure plugins with MCP servers: <https://learn.microsoft.com/en-us/plugins/configure-plugin-mcp-servers>
- Package a plugin: <https://learn.microsoft.com/en-us/plugins/package-plugin>
- Plugin authentication with OAuth: <https://learn.microsoft.com/en-us/plugins/plugin-authentication-oauth>
- Dynamic tool discovery: <https://learn.microsoft.com/en-us/plugins/plugin-dynamic-tool-discovery>
- App manifest schema, `agentConnectors`, `copilotAgents`, `description`, `icons`: <https://learn.microsoft.com/en-us/microsoft-365/extensibility/schema/>
- Declarative agent manifest 1.9: <https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/declarative-agent-manifest-1.9>
- Plugin manifest 2.4: <https://learn.microsoft.com/en-us/microsoft-365/copilot/extensibility/plugin-manifest-2.4>
- MCP server certification: <https://learn.microsoft.com/en-us/mcp-servers/mcp-certification>
- Cowork plugin development: <https://learn.microsoft.com/en-us/copilot/cowork/cowork-plugin-development>
- Teams app icons: <https://learn.microsoft.com/en-us/microsoftteams/platform/concepts/design/design-teams-app-icon-store-appbar>
- Agents Toolkit MCP template (declarative agent + MCP plugin): <https://github.com/OfficeDev/microsoft-365-agents-toolkit/tree/HEAD/templates/v4/create/da/mcp-server>
- Schemas: <https://developer.microsoft.com/json-schemas/teams/v1.30/MicrosoftTeams.schema.json>, <https://developer.microsoft.com/json-schemas/copilot/declarative-agent/v1.9/schema.json>, <https://developer.microsoft.com/json-schemas/copilot/plugin/v2.4/schema.json>
