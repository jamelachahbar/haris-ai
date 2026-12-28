# AntV Chart Integration

Haris can discover visualization tools from the third-party
[AntV chart MCP server](https://github.com/antvis/mcp-server-chart). Available
tools and transport options depend on the server version you select.

## Local Setup

Use a supported Node.js version compatible with the selected AntV release.
Review the package and pin an approved version for repeatable deployments.
For a local trial, the server supports an SSE startup command:

```powershell
npx -y @antv/mcp-server-chart --transport sse --port 1122
```

Configure the backend to reach its SSE endpoint:

```powershell
$env:ANTVIS_CHART_SERVER_URL = "http://localhost:1122/sse"
```

Apply the setting to the backend process before starting it. In containers,
`localhost` refers to that container, not the developer workstation. Configure
network reachability and access controls appropriate to the deployment.

## Verify the Integration

Start or restart the backend after configuring the endpoint. Confirm tool
discovery in sanitized backend logs, then request a simple chart using synthetic
data. Haris exposes discovered chart tools with the `antvis_chart_` prefix.

If discovery fails, check the selected server version's transport, endpoint,
port, and network access. If rendering fails, check data shape and the tool's
schema rather than assuming every listed chart type exists in every version.

## Data Handling

Chart requests can contain resource labels, costs, and operational data.
Review the chart server and its rendering dependencies before sending customer
data. A locally started MCP process does not guarantee that all rendering or
image hosting stays local.

Haris restricts image sources in its proxy and known chat image paths. This is
not a network egress policy: independently hosted chart servers and MCP views
can make their own outbound requests. Enforce egress restrictions for those
components when third-party access must be prevented.

Keep access restricted and exclude tokens or credentials from chart inputs and
logs. Use [cost chart examples](../prompts/examples.md#charts-and-anomalies) as starting points,
not guarantees of data availability or output correctness.
