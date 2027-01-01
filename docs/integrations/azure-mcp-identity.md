# Azure MCP Identity and Access

Haris gets Azure data through MCP servers. This page explains **whose permissions they use** and how to connect
the cost tools.

## Who can see what

> [!IMPORTANT]
> These servers read Azure with a **shared identity**, not with each user's own Azure permissions. Everyone who can
> use a tool in Haris can see everything that identity can read.

| Integration | Runs as | Permissions it needs |
| --- | --- | --- |
| Azure MCP server | Its own service identity | Read access to the subscriptions Haris may inspect |
| Azure Resource Manager (ARM) cost tools | The Foundry project's system-assigned managed identity | **Cost Management Reader** on every subscription Haris may query |
| Connecting or publishing a server | You, the signed-in administrator | Read and write access to connections in the Foundry project |
| [Action Center](../operations/action-execution-obo.md) (experimental) | The signed-in user | The user's own Azure roles |

Give each identity as little access as possible. Signing in to Haris, a read-only tool list or an approval click
doesn't limit what the shared identity can see.

The [Azure MCP module](../../infra/modules/azure-mcp.bicep) defines how Haris signs in to the Azure MCP server.
Don't change its audience, issuer or permissions on one side only.

## Connect ARM MCP from the Haris UI

You need Entra sign-in, access to the Foundry project's connections, and consent for the Haris API to call Azure on
your behalf. If the wizard can't verify the project identity, see the
[consent check](../operations/deployment-settings.md#arm-connector-consent-check).

1. Open **MCP Servers** → **Available connectors** and select **Connect** on **Azure Resource Manager**.
2. **Configure:** choose the project's managed identity, enter a name, and create a connection or pick an existing one.
3. **Test:** Haris checks the project and its identity. This does **not** test the connection, the tools or cost access.
4. **Select tools:** choose only the read-only tools you need.
5. **Connect:** confirm that cost access isn't tested yet. **Added to Haris** means the setup is saved, not that a
   query works.
6. Give the project identity **Cost Management Reader** on each subscription. The deployment does this only for its
   own subscription; see [ARM MCP access](../operations/deployment-settings.md#arm-mcp-access).
7. Ask Haris a cost question to check that everything works.

Remove tenant, principal, connection and operation IDs before you share screenshots or logs.

## Where MCP tools run

Some MCP servers run in Microsoft Foundry ("native"), the others in the Haris backend ("local").

| Setting (backend) | Effect |
| --- | --- |
| Nothing set | Only the public Microsoft Learn server runs in Foundry |
| `HARIS_FOUNDRY_MCP_SERVERS` | JSON that chooses which built-in servers run in Foundry. `{}` means none |
| `HARIS_MCP_EXECUTION=local` | Everything runs locally. This always wins, so use it to roll back |

Example for one built-in server. The connection must already exist in the same Foundry project:

```powershell
$env:HARIS_FOUNDRY_MCP_SERVERS = '{"microsoft_learn":{"connection_id":"<connection-name>","allowed_tools":["microsoft_docs_search"]}}'
```

Restart the backend and start a new chat after a change. In Azure,
[add these settings to the template](../operations/deployment-settings.md#settings-the-template-doesnt-pass).

Servers that run in Foundry follow stricter rules:

- **Reviewed read-only tools run without approval; every other tool asks.** The reviewed list is
  `src/backend/core/mcp_catalog.py`. A change to the server, connection or tool list cancels a waiting approval.
- Set `HARIS_REVIEWED_READS=ask` and run `azd provision` to require approval for reviewed reads too.
  Legacy ARM tool names are not in the reviewed list and ask.
- They need an HTTPS address that Foundry can reach, `streamable-http`, and a list of exact tool names.
- Haris shortens long server labels sent to Foundry without changing the saved connection or MCP tool names.
  If model router rejects a tool name already stored in an older conversation, start a new chat. Haris does
  not reset the old chat. If a configured tool name cannot fit the model's function-name limit, remove it
  from the selected tools or use a shorter name on the MCP server.
- Credentials belong in the Foundry connection. Haris never forwards its own.
- MCP prompts and embedded app screens don't work. Keep servers that need them local.
- If the policy, connection or storage can't be verified, Haris blocks the tool instead of guessing.

Servers you add yourself run locally unless an administrator published a connection for them. Only the reviewed
read-only tools of ARM Cost Management and Microsoft Learn can be published; write tools such as `create_budget` are
refused. Endpoints, limits and error codes: [MCP servers API](mcp-servers-api.md).

## Action Center uses a different identity

Action Center can change Azure as the signed-in user. It is experimental and off by default. The
[federated credential template](entra-haris-obo-federated-credential.json) contains placeholders: fill in your tenant
ID and the **object ID** (not the client ID) of the backend's managed identity. The credential alone grants no consent
and no Azure access. See [action execution](../operations/action-execution-obo.md).

## More information

- [On-behalf-of flow](https://learn.microsoft.com/entra/identity-platform/v2-oauth2-on-behalf-of-flow)
- [Workload identity federation](https://learn.microsoft.com/entra/workload-id/workload-identity-federation)
- [Azure MCP on-behalf-of template](https://github.com/Azure-Samples/azmcp-obo-template)
