import env from '../config/env';

/**
 * Proxies a `tools/call` request from an MCP App view to the backend
 * (`POST /api/mcp/tools/call`), which validates the tool name, checks
 * `visibility` includes "app", and forwards it to the MCP server.
 *
 * Auth is attached by the global fetch interceptor (installFetchAuth),
 * the same way `/api/mcp/resources/read` is called from McpAppFrame.
 */
export async function callMcpAppTool(
  name: string,
  args: Record<string, unknown>,
): Promise<unknown> {
  const baseUrl = import.meta.env.DEV ? '' : env.BACKEND_URL;
  const res = await fetch(`${baseUrl}/api/mcp/tools/call`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'X-Requested-With': 'XMLHttpRequest',
    },
    credentials: 'include',
    body: JSON.stringify({ name, arguments: args }),
  });
  if (!res.ok) {
    let detail = `HTTP ${res.status}`;
    try {
      const body = await res.json();
      if (typeof body?.detail === 'string') detail = body.detail;
    } catch { /* non-JSON error body */ }
    throw new Error(`Tool call '${name}' failed: ${detail}`);
  }
  return res.json();
}
