# Tool Approval Streaming Contract

Tool approval is human-controlled. When the backend emits an approval request,
the frontend displays the tool name and arguments for an explicit Approve or
Reject decision. Receiving a request, closing a stream, or displaying an MCP
app must not be treated as approval. Tool approval requirements are determined
by backend policy, not by frontend visibility.

## Approval Request

The initial `GET /api/ask-stream` emits SSE events. An approval request has
`role: "approval_request"` and a JSON-encoded `content` field. Example payload:

```json
{
  "role": "approval_request",
  "agent": "Haris",
  "content": "{\"function_name\":\"query_adx_database\",\"arguments\":\"{\\\"kql_query\\\":\\\"Costs_v1_0 | take 10\\\"}\",\"request_id\":\"call_abc123\"}",
  "streaming": false
}
```

`function_name` identifies the tool; `arguments` is a JSON-encoded string;
`request_id` is an opaque request identifier. This example illustrates the
payload shape, not a guarantee that this tool always requires approval.
The frontend shows unparseable arguments as raw text rather than silently
replacing them. The pending decision keeps progress visible when the initial
stream closes.

## Decision Endpoint

After an explicit user decision, the frontend sends:

```http
POST /api/approval-response
Content-Type: application/json
X-Requested-With: XMLHttpRequest
```

Approve:

```json
{ "sessionId": "<session-id>", "approved": true, "request_ids": ["call_abc123"] }
```

Reject:

```json
{ "sessionId": "<session-id>", "approved": false, "request_ids": ["call_abc123"] }
```

The request uses `credentials: 'include'` and the host's authenticated fetch
path. Show every action and its inputs before asking for a single decision
on the batch. Send every reviewed request ID exactly once, in stream order.
Do not submit replacement arguments. The backend checks session ownership,
tenant context and the entire pending batch before resuming. Missing or
duplicate IDs fail validation (422); a changed batch returns 409. A session
with no pending approval returns 404. On conflict, fetch the current batch
from `GET /api/approval-pending?sessionId=...` and request a new decision.
Never apply the previous decision to a replacement batch.

## Continuation Stream

A successful decision response is `text/event-stream`, consumed through a
`ReadableStream` and `TextDecoder`, not a JSON response body. Each `data:` line
has a space before its JSON event. Completion is an event whose `content` is
`[DONE]`, not a bare unquoted marker.

- Approval resumes the pending tool; rejection clears pending progress and
  leaves the backend to provide the rejection response. Do not add a duplicate
  local rejection message or represent rejected work as completed execution.
- Accumulate split chunks before parsing. Process the final buffered SSE line
  when the reader ends, even without a trailing newline, unless completion or
  a nested approval has already stopped reading.
- A continuation can emit multiple `approval_request` events. Collect them
  through `[DONE]` and present a new decision. Never auto-approve them.
- A confirmed HTTP 429 before response data may trigger a bounded retry of
  eligible model requests carrying completed local tool results. The backend
  does not rerun the approved tool. If execution is unconfirmed, check the
  action's outcome independently before considering any further action.
- Preserve `mcp_ui` events across both initial and continuation streams,
  including `resourceUri`, `toolInput`, `toolResult`, `meta`, and optional `html`.
  Keep chart-linked resources associated with the current turn's message;
  standalone resources remain available through the separate MCP UI surface.
- Completion and error handling clear typing/streaming indicators. A failed
  request is not evidence that the tool executed successfully.

The initial and continuation handlers are separate implementations. Do not
assume identical chart, citation, or other rendering behavior merely because
both use SSE.

## Identity and Sandbox Controls

Approval and MCP app rendering are separate boundaries. MCP resource reads and
app tool calls go through authenticated host requests to backend endpoints;
an iframe message does not grant authorization or replace tool approval policy.
Do not pass host credentials into app HTML.

The MCP host uses the sandbox proxy and `allow-scripts` iframe sandbox without
`allow-same-origin`. It checks incoming messages against the hosted iframe's
window, validates opened-link URLs, and passes resource CSP/permission metadata
to the proxy. Preserve these controls and the existing JSON-RPC/legacy event
bridge. They are implementation controls, not a production security or SDK
compatibility certification. See [known limitations](../../docs/release/known-limitations.md).

## Code References

- [ChatWindow.tsx](../src/components/ChatWindow.tsx): request handling, explicit
  decisions, continuation reader, final buffer processing, and MCP UI events.
- [ActionConfirmation.tsx](../src/components/ActionConfirmation.tsx): decision UI.
- [routes.py](../../src/backend/api/routes.py): request model, session authorization,
  and SSE response endpoint.
- [sse_contract.py](../../src/backend/models/sse_contract.py): event envelope types.
- [McpAppFrame.tsx](../src/components/McpAppFrame.tsx) and
  [mcpAppsApi.ts](../src/api/mcpAppsApi.ts): sandbox hosting and backend app requests.
