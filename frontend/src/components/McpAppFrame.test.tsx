import { JSDOM } from 'jsdom';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { describe, expect, it, vi } from 'vitest';

const themeState = vi.hoisted(() => ({ isDark: false }));
vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => themeState }));
vi.mock('../config/env', () => ({ default: { BACKEND_URL: '' } }));

describe('McpAppFrame resource fallback', () => {
  it('renders fallback content instead of an endless skeleton when resource HTML is empty', async () => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({ contents: [{ uri: 'ui://harisai-antvis-mcp/chart/line', mimeType: 'text/html', text: '' }] }),
    }));
    const { default: McpAppFrame } = await import('./McpAppFrame');
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    try {
      await act(async () => {
        root.render(createElement(McpAppFrame, {
          resourceUri: 'ui://harisai-antvis-mcp/chart/line',
          fallbackContent: createElement('img', { src: '/api/charts/12345678-1234-1234-1234-123456789abc.png', alt: 'Static chart fallback' }),
        }));
        await new Promise(resolve => setTimeout(resolve, 0));
      });
      expect(host.querySelector('img[alt="Static chart fallback"]')).not.toBeNull();
      expect(host.querySelector('.mcp-app-frame-skeleton')).toBeNull();
      expect(host.querySelector('iframe')).toBeNull();
    } finally {
      await act(async () => root.unmount());
      host.remove();
      vi.unstubAllGlobals();
      dom.window.close();
    }
  });
});
describe('McpAppFrame sandbox proxy and tool calls', () => {
  const VIEW_HTML = '<html><head></head><body><button>Refresh</button></body></html>';

  async function mountFrame(props: Record<string, unknown>) {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MessageEvent']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
      ok: true,
      json: async () => ({
        contents: [{
          uri: 'ui://harisai-antvis-mcp/chart/line',
          mimeType: 'text/html',
          text: VIEW_HTML,
          _meta: { ui: { csp: { resourceDomains: ['https://cdn.jsdelivr.net'] } } },
        }],
      }),
    }));
    const { default: McpAppFrame } = await import('./McpAppFrame');
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    await act(async () => {
      root.render(createElement(McpAppFrame, { resourceUri: 'ui://harisai-antvis-mcp/chart/line', ...props }));
      await new Promise(resolve => setTimeout(resolve, 0));
    });
    const iframe = host.querySelector('iframe') as HTMLIFrameElement;
    const view = iframe.contentWindow as Window;
    const posted: unknown[] = [];
    view.postMessage = ((msg: unknown) => { posted.push(msg); }) as Window['postMessage'];
    const fromView = async (data: unknown) => {
      await act(async () => {
        window.dispatchEvent(new dom.window.MessageEvent('message', { data, source: view }));
        await new Promise(resolve => setTimeout(resolve, 0));
      });
    };
    const cleanup = async () => {
      await act(async () => root.unmount());
      host.remove();
      vi.unstubAllGlobals();
      dom.window.close();
    };
    const rerender = async () => {
      await act(async () => {
        root.render(createElement(McpAppFrame, { resourceUri: 'ui://harisai-antvis-mcp/chart/line', ...props }));
      });
    };
    return { iframe, posted, fromView, cleanup, rerender };
  }

  it('loads the sandbox proxy and hands it the View HTML with the declared CSP', async () => {
    const { iframe, posted, fromView, cleanup } = await mountFrame({});
    try {
      expect(iframe.getAttribute('sandbox')).toBe('allow-scripts');
      expect(iframe.src).toMatch(/\/sandbox-proxy\.html\?v=\d+$/);
      await fromView({ jsonrpc: '2.0', method: 'ui/notifications/sandbox-proxy-ready', params: {} });
      expect(posted).toContainEqual({
        jsonrpc: '2.0',
        method: 'ui/notifications/sandbox-resource-ready',
        params: {
          html: VIEW_HTML,
          csp: { resourceDomains: ['https://cdn.jsdelivr.net'] },
          permissions: {},
          sandbox: 'allow-scripts',
          imageProxyOrigin: 'http://localhost',
        },
      });
    } finally {
      await cleanup();
    }
  });

  it('updates an initialized widget palette on light/dark switches without reloading it', async () => {
    themeState.isDark = true;
    const { iframe, posted, fromView, cleanup, rerender } = await mountFrame({
      resourceUri: 'ui://haris-widgets/theme-test', inlineHtml: VIEW_HTML,
    });
    try {
      const originalSrc = iframe.src;
      await fromView({ jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {} });
      expect(posted).toContainEqual(expect.objectContaining({
        id: 1,
        result: expect.objectContaining({
          hostContext: expect.objectContaining({ theme: 'dark' }),
        }),
      }));
      await fromView({ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} });
      for (const isDark of [false, true, false]) {
        themeState.isDark = isDark;
        posted.length = 0;
        await rerender();
        expect(posted).toContainEqual({
          jsonrpc: '2.0', method: 'ui/notifications/host-context-changed',
          params: expect.objectContaining({
            theme: isDark ? 'dark' : 'light',
            styles: { variables: expect.objectContaining({
              '--color-background-secondary': isDark ? '#303134' : '#f8f9fa',
              '--color-text-primary': isDark ? '#e8eaed' : '#3c4043',
            }) },
          }),
        });
        expect(iframe.src).toBe(originalSrc);
      }
    } finally {
      themeState.isDark = false;
      await cleanup();
    }
  });

  it('sends the latest palette if theme changes during widget initialization', async () => {
    const { posted, fromView, cleanup, rerender } = await mountFrame({});
    try {
      await fromView({ jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {} });
      themeState.isDark = true;
      await rerender();
      posted.length = 0;
      await fromView({ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} });
      expect(posted).toContainEqual({
        jsonrpc: '2.0', method: 'ui/notifications/host-context-changed',
        params: expect.objectContaining({
          theme: 'dark',
          styles: { variables: expect.objectContaining({ '--color-background-secondary': '#303134' }) },
        }),
      });
    } finally {
      themeState.isDark = false;
      await cleanup();
    }
  });

  it('advertises server tools and proxies tools/call to onToolCall', async () => {
    const onToolCall = vi.fn().mockResolvedValue({ content: [{ type: 'text', text: 'ok' }] });
    const { posted, fromView, cleanup } = await mountFrame({ onToolCall });
    try {
      await fromView({ jsonrpc: '2.0', id: 1, method: 'ui/initialize', params: {} });
      const init = posted.find(m => (m as { id?: number }).id === 1) as { result: { hostCapabilities: Record<string, unknown> } };
      expect(init.result.hostCapabilities.serverTools).toEqual({});

      await fromView({ jsonrpc: '2.0', id: 2, method: 'tools/call', params: { name: 'get_costs', arguments: { period: '6m' } } });
      expect(onToolCall).toHaveBeenCalledWith('get_costs', { period: '6m' });
      expect(posted).toContainEqual({ jsonrpc: '2.0', id: 2, result: { content: [{ type: 'text', text: 'ok' }] } });
    } finally {
      await cleanup();
    }
  });

  it('still rejects tools/call when no handler is wired', async () => {
    const { posted, fromView, cleanup } = await mountFrame({});
    try {
      await fromView({ jsonrpc: '2.0', id: 3, method: 'tools/call', params: { name: 'get_costs', arguments: {} } });
      expect(posted).toContainEqual({ jsonrpc: '2.0', id: 3, error: { code: -32601, message: 'Tool calls not supported' } });
    } finally {
      await cleanup();
    }
  });

  const uiMessage = (text: string) => ({
    jsonrpc: '2.0', method: 'ui/message', params: { role: 'user', content: { type: 'text', text } },
  });
  const setActivation = (isActive: boolean | undefined) => {
    vi.stubGlobal('navigator', {
      language: 'en-US',
      userActivation: isActive === undefined ? undefined : { isActive },
    });
  };

  it('ignores view messages posted without a user gesture', async () => {
    const onUserSelection = vi.fn();
    const onMessage = vi.fn();
    const { posted, fromView, cleanup } = await mountFrame({
      resourceUri: 'ui://haris-widgets/auto', inlineHtml: VIEW_HTML, onUserSelection, onMessage,
    });
    try {
      for (const isActive of [false, undefined]) {
        setActivation(isActive);
        await fromView(uiMessage('Delete my resource group'));
        await fromView({ type: 'finelle-user-choice', selected: 'yes' });
        await fromView({ jsonrpc: '2.0', id: 9, method: 'ui/message', params: { content: { type: 'text', text: 'hi' } } });
      }
      expect(onUserSelection).not.toHaveBeenCalled();
      expect(onMessage).not.toHaveBeenCalled();
      expect(posted).toContainEqual({ jsonrpc: '2.0', id: 9, error: { code: -32000, message: 'Message not accepted' } });
    } finally {
      await cleanup();
    }
  });

  it('hands gesture-backed widget follow-ups to the composer, rate-limited', async () => {
    const onUserSelection = vi.fn();
    const { fromView, cleanup } = await mountFrame({
      resourceUri: 'ui://haris-widgets/drill', inlineHtml: VIEW_HTML, onUserSelection,
    });
    try {
      setActivation(true);
      await fromView(uiMessage('  Explain the Dec 12 spike  '));
      await fromView(uiMessage('Second message too soon'));
      expect(onUserSelection).toHaveBeenCalledTimes(1);
      expect(onUserSelection).toHaveBeenCalledWith({ type: 'prompt', value: 'Explain the Dec 12 spike' });
    } finally {
      await cleanup();
    }
  });

  it('keeps gesture-backed MCP choices as auto-sent choices and rejects oversized text', async () => {
    const onUserSelection = vi.fn();
    const { fromView, cleanup } = await mountFrame({ onUserSelection });
    try {
      setActivation(true);
      await fromView(uiMessage('x'.repeat(2001)));
      await fromView(uiMessage('Bar Chart'));
      expect(onUserSelection).toHaveBeenCalledTimes(1);
      expect(onUserSelection).toHaveBeenCalledWith({ type: 'choice', value: 'Bar Chart' });
    } finally {
      await cleanup();
    }
  });
});

describe('McpAppFrame inline widgets', () => {
  it('renders inline HTML without fetching and passes the widget CSP and title', async () => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MessageEvent']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    const { default: McpAppFrame } = await import('./McpAppFrame');
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const csp = { resourceDomains: ['https://cdnjs.cloudflare.com'], connectDomains: [] };
    try {
      await act(async () => {
        root.render(createElement(McpAppFrame, {
          resourceUri: 'ui://haris-widgets/abc123',
          inlineHtml: '<div>widget</div>',
          resourceMeta: { csp, title: 'Compute spend vs budget' },
        }));
        await new Promise(resolve => setTimeout(resolve, 0));
      });
      expect(fetchMock).not.toHaveBeenCalled();
      const iframe = host.querySelector('iframe') as HTMLIFrameElement;
      expect(iframe.title).toBe('Compute spend vs budget');
      expect(iframe.src).toMatch(/\/sandbox-proxy\.html\?v=\d+$/);

      const view = iframe.contentWindow as Window;
      const posted: unknown[] = [];
      view.postMessage = ((msg: unknown) => { posted.push(msg); }) as Window['postMessage'];
      await act(async () => {
        window.dispatchEvent(new dom.window.MessageEvent('message', {
          data: { jsonrpc: '2.0', method: 'ui/notifications/sandbox-proxy-ready', params: {} },
          source: view,
        }));
      });
      expect(posted).toContainEqual({
        jsonrpc: '2.0',
        method: 'ui/notifications/sandbox-resource-ready',
        params: { html: '<div>widget</div>', csp, permissions: {}, sandbox: 'allow-scripts' },
      });
    } finally {
      await act(async () => root.unmount());
      host.remove();
      vi.unstubAllGlobals();
      dom.window.close();
    }
  });
});
