import { readFileSync } from 'node:fs';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';
import { withWidgetThemeHint } from './widgetTheme';

const proxyHtml = readFileSync(new URL('../../public/sandbox-proxy.html', import.meta.url), 'utf8');

describe('AntV sandbox image proxy CSP', () => {
  it('allows backend chart images without allowing backend scripts or connections', () => {
    const dom = new JSDOM(proxyHtml, { url: 'https://ui.example/sandbox-proxy.html', runScripts: 'dangerously' });
    try {
      const event = new dom.window.MessageEvent('message', {
        data: {
          jsonrpc: '2.0',
          method: 'ui/notifications/sandbox-resource-ready',
          params: {
            html: '<html><head></head><body><img src="https://api.example/api/charts/chart.png"></body></html>',
            csp: { resourceDomains: ['https://fonts.googleapis.com'], connectDomains: [] },
            imageProxyOrigin: 'https://api.example',
            sandbox: 'allow-scripts',
          },
        },
      });
      Object.defineProperty(event, 'source', { value: dom.window });
      dom.window.dispatchEvent(event);
      const frame = dom.window.document.querySelector('iframe');
      expect(frame?.getAttribute('sandbox')).toBe('allow-scripts');
      const view = new JSDOM(frame?.srcdoc);
      try {
        const csp = view.window.document.querySelector('meta[http-equiv="Content-Security-Policy"]')?.getAttribute('content');
        const directives = csp?.split(';').map(value => value.trim());
        expect(directives).toContain("img-src 'self' data: https://fonts.googleapis.com https://api.example");
        expect(directives).toContain("script-src 'self' 'unsafe-inline' https://fonts.googleapis.com");
        expect(directives).toContain("connect-src 'self'");
      } finally {
        view.window.close();
      }
    } finally {
      dom.window.close();
    }
  });
});


const renderWidgetSource = readFileSync(new URL('../../../src/backend/user_functions/render_widget_tool.py', import.meta.url), 'utf8');
const widgetBridge = renderWidgetSource.match(/WIDGET_BRIDGE = r?"""([\s\S]*?)"""/)?.[1];
if (!widgetBridge) throw new Error('Production widget bridge was not found');

describe('Haris widget theme bridge', () => {
  function mountWidget() {
    const host = new JSDOM('', { url: 'https://ui.example/' });
    const dom = new JSDOM(`<html><head>${widgetBridge}</head><body><svg><rect id="chart" /></svg>
      <script>document.addEventListener('haris:theme', function() {
        document.getElementById('chart').setAttribute('fill', getComputedStyle(document.documentElement).getPropertyValue('--color-background-secondary').trim());
      });</script></body></html>`, {
      url: 'https://widget.example/', runScripts: 'dangerously',
      beforeParse(window) { Object.defineProperty(window, 'parent', { value: host.window }); },
    });
    const send = (data: unknown, source = host.window) => {
      const event = new dom.window.MessageEvent('message', { data });
      Object.defineProperty(event, 'source', { value: source });
      dom.window.dispatchEvent(event);
    };
    const initialize = async (theme: 'light' | 'dark') => {
      send({ jsonrpc: '2.0', id: 1, result: { hostContext: {
        theme, styles: { variables: {
          '--color-background-secondary': theme === 'dark' ? '#303134' : '#f8f9fa',
          '--color-text-primary': theme === 'dark' ? '#e8eaed' : '#3c4043',
        } },
      } } });
      await new Promise(resolve => setTimeout(resolve, 0));
    };
    return { dom, send, initialize, cleanup: () => { dom.window.close(); host.window.close(); } };
  }

  it('repaints existing widgets on full host palette updates in both directions', async () => {
    const { dom, send, initialize, cleanup } = mountWidget();
    try {
      await initialize('dark');
      expect(dom.window.document.getElementById('chart')?.getAttribute('fill')).toBe('#303134');
      for (const theme of ['light', 'dark', 'light'] as const) {
        const color = theme === 'dark' ? '#303134' : '#f8f9fa';
        send({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: {
          theme, styles: { variables: { '--color-background-secondary': color } },
        } });
        expect(dom.window.document.documentElement.getAttribute('data-theme')).toBe(theme);
        expect(dom.window.document.getElementById('chart')?.getAttribute('fill')).toBe(color);
        expect(dom.window.document.documentElement.style.colorScheme).toBe(theme);
      }
    } finally { cleanup(); }
  });

  it('does not pin startup colors when theme-only or legacy notifications arrive', async () => {
    const { dom, send, initialize, cleanup } = mountWidget();
    try {
      await initialize('dark');
      send({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: { theme: 'light' } });
      expect(dom.window.document.getElementById('chart')?.getAttribute('fill')).toBe('#f8f9fa');
      send({ type: 'finelle-theme-change', theme: 'dark' });
      expect(dom.window.document.getElementById('chart')?.getAttribute('fill')).toBe('#303134');
      send({ jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: { theme: 'light' } }, dom.window);
      expect(dom.window.document.documentElement.getAttribute('data-theme')).toBe('dark');
    } finally { cleanup(); }
  });
});

describe('Haris widget bridge sizing', () => {
  it('reports body overflow height so widgets with height:100% bodies do not scroll inside', async () => {
    const host = new JSDOM('', { url: 'https://ui.example/' });
    const dom = new JSDOM(`<html><head>${widgetBridge}</head><body><div>content</div></body></html>`, {
      url: 'https://widget.example/', runScripts: 'dangerously',
      beforeParse(window) { Object.defineProperty(window, 'parent', { value: host.window }); },
    });
    const heights: number[] = [];
    host.window.addEventListener('message', e => {
      if (e.data?.method === 'ui/notifications/size-changed') heights.push(e.data.params.height);
    });
    try {
      Object.defineProperty(dom.window.document.documentElement, 'scrollHeight', { value: 400 });
      Object.defineProperty(dom.window.document.body, 'scrollHeight', { value: 912.4 });
      dom.window.dispatchEvent(new dom.window.Event('load'));
      dom.window.dispatchEvent(new dom.window.Event('load'));
      await new Promise(resolve => setTimeout(resolve, 0));
      expect(heights).toEqual([913]);
    } finally { dom.window.close(); host.window.close(); }
  });
});

describe('Haris widget prefers-color-scheme mapping', () => {
  // Simulates an OS in dark mode while Haris itself is set to light.
  function mount(theme: 'light' | 'dark', body: string, head = '') {
    const host = new JSDOM('', { url: 'https://ui.example/' });
    const html = withWidgetThemeHint(`<html><head>${widgetBridge}${head}</head><body>${body}</body></html>`, theme);
    const dom = new JSDOM(html, {
      url: 'https://widget.example/', runScripts: 'dangerously',
      beforeParse(window) {
        Object.defineProperty(window, 'parent', { value: host.window });
        window.matchMedia = ((query: string) => ({
          media: query,
          matches: /prefers-color-scheme:\s*dark|min-width:0px/.test(query),
        })) as unknown as typeof window.matchMedia;
      },
    });
    return { dom, cleanup: () => { dom.window.close(); host.window.close(); } };
  }

  it('gives widget scripts the Haris theme at load, not the OS preference', () => {
    const { dom, cleanup } = mount('light', `<div id="out"></div><script>
      document.getElementById('out').textContent = [
        document.documentElement.getAttribute('data-theme'),
        window.matchMedia('(prefers-color-scheme: dark)').matches,
        window.matchMedia('(prefers-color-scheme: light)').matches,
      ].join(',');
    </script>`);
    try {
      expect(dom.window.document.getElementById('out')?.textContent).toBe('light,false,true');
    } finally { cleanup(); }
  });

  it('remaps prefers-color-scheme CSS rules and media attributes on theme changes', async () => {
    const { dom, cleanup } = mount('light', '',
      '<style>@media (prefers-color-scheme: dark){.card{background:#222}}</style><style media="(prefers-color-scheme: dark)">.x{color:#fff}</style>');
    try {
      const doc = dom.window.document;
      await new Promise(resolve => setTimeout(resolve, 0));
      const rule = () => (doc.styleSheets[1].cssRules[0] as CSSMediaRule).media.mediaText;
      const attr = () => doc.querySelectorAll('style')[2].getAttribute('media');
      expect(rule()).toContain('max-width:-1px');
      expect(attr()).toBe('(max-width:-1px)');
      const event = new dom.window.MessageEvent('message', { data: {
        jsonrpc: '2.0', method: 'ui/notifications/host-context-changed', params: { theme: 'dark' },
      } });
      Object.defineProperty(event, 'source', { value: dom.window.parent });
      dom.window.dispatchEvent(event);
      expect(rule()).toContain('min-width:0px');
      expect(attr()).toBe('(min-width:0px)');
    } finally { cleanup(); }
  });

  it('leaves non-widget MCP app HTML untouched', () => {
    expect(withWidgetThemeHint('<html><head></head></html>', 'dark')).toBe('<html><head></head></html>');
    expect(withWidgetThemeHint(widgetBridge, 'auto')).toBe(widgetBridge);
  });
});
