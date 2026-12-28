# Haris Agent Instructions

This directory contains the active XML prompts and on-demand FinOps Hub KQL
reference. Preserve prompt filenames and catalog skill IDs for compatibility.

## Prompt Selection

[core/config.py](../core/config.py) resolves the file with `get_prompt_path()`.
An explicit `PROMPT_PATH` environment value takes precedence. Otherwise, the
model deployment name is lowercased and matched by substring in the order below
(not strictly by prefix):

| First matching substring | Prompt |
| --- | --- |
| `gpt-5` | [haris_agent.xml](haris_agent.xml) |
| `gpt-4.1` | [haris_agent.xml](haris_agent.xml) |
| `gpt-4` | [haris_agent-gpt4.xml](haris_agent-gpt4.xml) |
| `o3` or `o4` | [haris_agent.xml](haris_agent.xml) |
| No match or no model name | [haris_agent.xml](haris_agent.xml) |

The harness passes its model deployment name to
[load_prompt()](../services/harness/prompts.py), which caches the selected prompt
in memory. Restart the backend after editing a prompt or changing its selection
to ensure the new content is loaded. Do not remove the GPT-4 variant merely
because another model is currently deployed.

## Skills And KQL References

The active [skills catalog](../skills_catalog/) supplies domain workflows through
Microsoft Agent Framework `SkillsProvider`. Guidance is loaded progressively
with `load_skill` and `read_skill_resource`; Python tools perform queries and
side effects. Prefer catalog guidance for domain-specific workflows and keep
base prompt changes focused on shared routing, safety, and response contracts.
After catalog changes, restart the backend or use the existing
`reload_skills_provider()` entrypoint to rescan it.

[finops-hub-queries.md](finops-hub-queries.md) is read on demand by
[get_kql_reference()](../user_functions/kql_reference.py). A blank topic returns
an overview; a topic selects relevant reference sections. Its content is cached
after first use, so restart the backend after reference edits as well.

## Live Cost Sources

The built-in Azure MCP Server (`azmcp`, configured through `MCP_SERVER_URL`) is
distinct from remote ARM MCP at `https://mcp.management.azure.com/`. Azure MCP
namespaces include Advisor, Optimization, Pricing, Monitor, quota, health and
inventory, subject to deployment filtering. Its `pricing_get` is retail pricing,
not actual billed spend. Azure MCP's `arm` namespace, if enabled, is not the
remote ARM connection. Haris local functions belong to neither MCP catalog.
See the official [Azure MCP tool catalog](https://learn.microsoft.com/azure/developer/azure-mcp-server/tools/)
and [ARM MCP tool catalog](https://learn.microsoft.com/azure/azure-resource-manager/management/azure-resource-manager-mcp-tools).
Official capabilities, administrator-approved allowlists and actual discovered
schemas are different evidence: only enabled discovered tools are callable, and
approval/authorization still apply. Do not copy local wrapper schemas into a
remote server's documentation or assume optional toolsets are enabled.

Agent-visible live cost queries use remote ARM MCP tools first, with their actual
discovered names and schemas (for example `azure_resource_manager__query_costs`).
When a suitable tool is exposed, call it directly; use Toolbox discovery only
when needed and reuse the result within the turn. Technical failure may fall
back to an available, authorized ADX source while preserving scope, period,
currency, cost basis, and filters. A human rejection never authorizes a fallback
around the declined action.

Local generic, specialized, and AKS cost-query functions are not exposed as agent
fallbacks. They remain available to internal callers for compatibility. If ARM
MCP and suitable ADX data are unavailable, report the blocked sources instead of
repeatedly querying local Cost Management APIs.

For anomalies, request daily ARM MCP costs and pass the successful dated result
directly to `robust_analyze_timeseries_anomalies` through its compatibility
parameter `adx_output`. The detector accepts ARM columns/rows, MCP structured or
text-JSON envelopes, integer `UsageDate`, and grouped daily records. No extra
cost query is needed to reshape the result. Error envelopes, total-only results,
and mixed currencies are not valid single-series inputs.

Restart or redeploy the backend after changing this policy, and verify in a fresh
chat so old loaded skill text does not steer the new request. Offline tests verify
assembly, parsing and instruction consistency, not live ARM/ADX availability or
model tool-selection behavior.

## Editing And Verification

Keep both prompts consistent with available tools, explicit human approval,
actual-data requirements, and blocked/partial-source disclosure. Do not rename
tools or skill IDs as part of documentation or prompt cleanup.

For documentation-only changes, check local links and selection claims against
configuration and loader code without making model or Azure requests. For
behavioral prompt or skill changes, run focused local checks and an authorized
representative request when available; disclose unverified live behavior.
