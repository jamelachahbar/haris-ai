import { afterEach, describe, expect, it, vi } from 'vitest';
import { callMcpAppTool } from './mcpAppsApi';

// config/env reads window at import time; this test runs without a DOM.
vi.mock('../config/env', () => ({ default: { BACKEND_URL: 'https://backend.example' } }));

describe('callMcpAppTool', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('posts the tool name and arguments to the backend proxy', async () => {
    const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => ({ content: [] }) });
    vi.stubGlobal('fetch', fetchMock);
    await expect(callMcpAppTool('get_costs', { period: '6m' })).resolves.toEqual({ content: [] });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toMatch(/\/api\/mcp\/tools\/call$/);
    expect(init.method).toBe('POST');
    expect(JSON.parse(init.body)).toEqual({ name: 'get_costs', arguments: { period: '6m' } });
  });

  it('surfaces the backend error detail', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: false, status: 403, json: async () => ({ detail: "Tool 'x' is not available to apps" }),
    }));
    await expect(callMcpAppTool('x', {})).rejects.toThrow("Tool 'x' is not available to apps");
  });
});
