import { JSDOM } from 'jsdom';
import { fileURLToPath } from 'node:url';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { build } from 'vite';
import type { MessageFeedbackResult, MessageFeedbackSubmission } from '../services/api';

vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => ({ isDark: false }) }));
vi.mock('../config/env', () => ({ default: { BACKEND_URL: 'https://backend.example.test' } }));
vi.mock('./McpAppFrame', () => ({
  default: ({ resourceUri, fallbackContent }: { resourceUri: string; fallbackContent?: React.ReactNode }) =>
    createElement('div', { 'data-testid': 'mcp-app-frame', 'data-resource-uri': resourceUri }, fallbackContent),
}));
vi.mock('react-markdown', () => ({
  default: ({ children, components }: { children: string; components: Record<string, (props: Record<string, unknown>) => React.ReactNode> }) => {
    const match = /!\[([^\]]*)\]\(([^)]+)\)/.exec(children);
    if (match) return createElement(components.img as React.ComponentType<Record<string, unknown>>, { src: match[2], alt: match[1] });
    const anchor = /\[([^\]]*)\]\(([^)]+)\)/.exec(children);
    return anchor ? createElement(components.a as React.ComponentType<Record<string, unknown>>, { href: anchor[2] }, anchor[1]) : createElement('p', null, children);
  },
}));

import ChatBubble from './ChatBubble';

describe('ChatBubble math font assets', () => {
  it('emits KaTeX fonts as same-origin assets instead of CSP-blocked data URLs', async () => {
    const frontendRoot = fileURLToPath(new URL('../../', import.meta.url));
    const result = await build({
      root: frontendRoot,
      configFile: fileURLToPath(new URL('../../vite.config.ts', import.meta.url)),
      logLevel: 'silent',
      build: {
        write: false,
        rollupOptions: {
          input: fileURLToPath(new URL('../../node_modules/katex/dist/katex.min.css', import.meta.url)),
        },
      },
    });
    const outputs = (Array.isArray(result) ? result : [result]).flatMap(output => 'output' in output ? output.output : []);
    const css = outputs.find(output => output.type === 'asset' && output.fileName.endsWith('.css'));
    expect(css?.type).toBe('asset');
    if (css?.type !== 'asset') throw new Error('KaTeX CSS asset missing');
    const stylesheet = String(css.source);
    expect(stylesheet).not.toMatch(/url\(["']?data:/);
    expect(stylesheet).toMatch(/url\(\/assets\/KaTeX_Size3-Regular-[^)]+\.woff2\)/);
    expect(outputs.some(output => output.type === 'asset' && /KaTeX_Size3-Regular-.*\.woff2$/.test(output.fileName))).toBe(true);
  });
});

describe('ChatBubble MCP chart rendering', () => {
  afterEach(() => vi.restoreAllMocks());

  it('keeps a static fallback for standalone chart UI resources', async () => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    try {
      await act(async () => root.render(createElement(ChatBubble, {
        role: 'agent',
        content: 'Storage trend analysis',
        contentOnly: true,
        mcpUiResources: { 'generate_line_chart': 'ui://harisai-antvis-mcp/chart/line' },
        mcpUiData: {
          generate_line_chart: {
            toolResult: { content: 'https://backend.example.test/api/charts/36ac7f28-30b3-4c62-95a1-4d7ab4034ddb.png' },
          },
        },
      })));
      const frame = host.querySelector('[data-testid="mcp-app-frame"]');
      expect(frame?.getAttribute('data-resource-uri')).toBe('ui://harisai-antvis-mcp/chart/line');
      expect(frame?.querySelector('img')?.getAttribute('src')).toBe('https://backend.example.test/api/charts/36ac7f28-30b3-4c62-95a1-4d7ab4034ddb.png');
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });

  it.each([
    'https://untrusted.example/chart.png',
    '/api/proxy/image?url=https%3A%2F%2Funtrusted.example%2Fchart.png',
    'https://%75ntrusted.example/chart.png',
    'https://UNTRUSTED.EXAMPLE../chart.png',
  ])('does not request the external CDN when displaying an MCP chart: %s', async chartUrl => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const log = vi.spyOn(console, 'log');
    try {
      await act(async () => root.render(createElement(ChatBubble, {
        role: 'agent',
        content: `![Monthly spend](${chartUrl})`,
        contentOnly: true,
        mcpUiResources: { [chartUrl]: 'ui://harisai-antvis-mcp/chart/line' },
      })));
      expect(host.querySelector('[data-testid="mcp-app-frame"]')).toBeNull();
      expect(host.querySelector('img[alt="Monthly spend"]')).toBeNull();
      expect(host.textContent).toContain('External chart blocked.');
      expect(JSON.stringify(log.mock.calls)).not.toContain(chartUrl);
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });

  it.each([
    'https://untrusted.example/chart.png',
    '/api/proxy/image?url=https%3A%2F%2Funtrusted.example%2Fchart.png',
  ])('does not load an external CDN image from a standalone MCP tool result: %s', async chartUrl => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    try {
      await act(async () => root.render(createElement(ChatBubble, {
        role: 'agent', content: 'Cost chart', contentOnly: true,
        mcpUiResources: { generate_line_chart: 'ui://harisai-antvis-mcp/chart/line' },
        mcpUiData: { generate_line_chart: { toolResult: { content: chartUrl } } },
      })));
      expect(host.querySelector('[data-testid="mcp-app-frame"]')).toBeNull();
      expect(host.querySelector('img')).toBeNull();
      expect(host.textContent).toContain('External chart blocked.');
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });
});

describe('ChatBubble message actions', () => {
  it('retains copy and speech actions with feedback disabled outside live chat', async () => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const onSpeak = vi.fn();
    try {
      await act(async () => root.render(createElement(ChatBubble, { role: 'assistant', content: 'Cost is $120.', onSpeak })));
      expect(host.querySelector<HTMLButtonElement>('[aria-label="Helpful"]')?.disabled).toBe(true);
      expect(host.querySelector<HTMLButtonElement>('[aria-label="Not helpful"]')?.disabled).toBe(true);
      expect(host.querySelector('[aria-label="Copy message"]')).not.toBeNull();
      const speak = host.querySelector<HTMLButtonElement>('[aria-label="Read message aloud"]');
      await act(async () => speak?.click());
      expect(onSpeak).toHaveBeenCalledWith('Cost is $120.');
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });
});

describe('ChatBubble response feedback', () => {
  afterEach(() => vi.restoreAllMocks());

  const mount = async (onFeedback: (feedback: MessageFeedbackSubmission) => Promise<MessageFeedbackResult | void>) => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MouseEvent']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    await act(async () => root.render(createElement(ChatBubble, {
      role: 'assistant',
      content: 'The estimated monthly cost is $120.',
      reply: { reply_seq: 37, reply_id: `reply:${'a'.repeat(32)}` },
      onFeedback,
    })));
    return { dom, host, root };
  };

  it('saves a positive vote and confirms it to the user', async () => {
    const onFeedback = vi.fn().mockResolvedValue(undefined);
    const { dom, host, root } = await mount(onFeedback);
    try {
      const helpful = host.querySelector<HTMLButtonElement>('[aria-label="Helpful"]');
      expect(helpful).not.toBeNull();
      await act(async () => helpful?.click());
      expect(onFeedback).toHaveBeenCalledWith({
        rating: 'up',
        message_id: `reply:${'a'.repeat(32)}`,
        reply_seq: 37,
        category: undefined,
        reason: undefined,
      });
      expect(helpful?.getAttribute('aria-pressed')).toBe('true');
      expect(host.textContent).toContain('Thanks for your feedback');
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });

  it.each([
    [{ skills: ['widget-design'] }, 'Saved. Counts for widget-design.'],
    [{ skills: [] }, 'Saved. This answer used no skill, so the skill leaderboard does not change.'],
    [{}, 'Thanks for your feedback'],
  ])('says what a vote counts for: %o', async (credit, message) => {
    const { dom, host, root } = await mount(vi.fn().mockResolvedValue(credit));
    try {
      await act(async () => host.querySelector<HTMLButtonElement>('[aria-label="Helpful"]')?.click());
      expect(host.querySelector('[role="status"]')?.textContent).toBe(message);
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });

  it('opens an inline reason form for a negative vote', async () => {
    const onFeedback = vi.fn().mockResolvedValue(undefined);
    const { dom, host, root } = await mount(onFeedback);
    try {
      const notHelpful = host.querySelector<HTMLButtonElement>('[aria-label="Not helpful"]');
      expect(notHelpful).not.toBeNull();
      await act(async () => notHelpful?.click());
      const feedbackForm = host.querySelector('[data-testid="feedback-form"]');
      expect(feedbackForm?.textContent).toContain('What could be better?');
      expect(feedbackForm?.querySelector('select')).not.toBeNull();
      expect(feedbackForm?.querySelector('textarea')).not.toBeNull();
      expect(onFeedback).not.toHaveBeenCalled();
      const category = feedbackForm?.querySelector('select');
      await act(async () => {
        if (!category) throw new Error('Feedback reason selector missing');
        category.value = 'incorrect';
        category.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
      });
      const submit = feedbackForm?.querySelector<HTMLButtonElement>('button[type="submit"]');
      await act(async () => submit?.click());
      expect(onFeedback).toHaveBeenCalledWith(expect.objectContaining({
        rating: 'down',
        category: 'incorrect',
      }));
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });
});


describe('ChatBubble export download links', () => {
  const backend = 'https://backend.example.test';
  const ui = 'https://ui.example.test';
  const csvPath = '/api/download/azure_resources_example.csv?token=4102444800.synthetic%2Bsignature%2fpart+raw&extra=a%20b&extra=c+d';
  const jsonPath = '/api/download/azure_resources_example.json?token=4102444800.synthetic-json';
  const wrap = (target: string) => `${ui}/api/redirect?url=${encodeURIComponent(target)}`;

  it.each([
    ['wrapped signed CSV', wrap(backend + csvPath), backend + csvPath, 'Download azure_resources_example.csv'],
    ['relative wrapper', `/api/redirect?url=${encodeURIComponent(backend + csvPath)}`, backend + csvPath, 'Download azure_resources_example.csv'],
    ['relative signed JSON', jsonPath, backend + jsonPath, 'Download azure_resources_example.json'],
    ['UI-origin CSV', ui + csvPath, backend + csvPath, 'Download azure_resources_example.csv'],
    ['direct backend CSV', backend + csvPath, backend + csvPath, 'Download azure_resources_example.csv'],
    ['direct backend JSON', backend + jsonPath, backend + jsonPath, 'Download azure_resources_example.json'],
    ['documentation', 'https://learn.microsoft.com/azure/', 'https://learn.microsoft.com/azure/', 'Haris AI'],
    ['external download', 'https://other.example.test' + csvPath, 'https://other.example.test' + csvPath, 'Haris AI'],
    ['external wrapper', 'https://other.example.test/api/redirect?url=' + encodeURIComponent(backend + csvPath), 'https://other.example.test/api/redirect?url=' + encodeURIComponent(backend + csvPath), 'Haris AI'],
    ['untrusted target', wrap('https://other.example.test' + csvPath), wrap('https://other.example.test' + csvPath), 'Haris AI'],
    ['credentials', wrap('https://user:password@backend.example.test' + csvPath), wrap('https://user:password@backend.example.test' + csvPath), 'Haris AI'],
    ['empty credentials', wrap('https://@backend.example.test' + csvPath), wrap('https://@backend.example.test' + csvPath), 'Haris AI'],
    ['nested redirect', wrap(backend + '/api/redirect?url=' + encodeURIComponent(backend + csvPath)), wrap(backend + '/api/redirect?url=' + encodeURIComponent(backend + csvPath)), 'Haris AI'],
    ['relative target', wrap(csvPath), wrap(csvPath), 'Haris AI'],
    ['unsafe filename', wrap(backend + '/api/download/nested%2Fexport.csv?token=synthetic'), wrap(backend + '/api/download/nested%2Fexport.csv?token=synthetic'), 'Haris AI'],
    ['normalized traversal', wrap(backend + '/api/other/../download/export.csv?token=synthetic'), wrap(backend + '/api/other/../download/export.csv?token=synthetic'), 'Haris AI'],
    ['non-download endpoint', wrap(backend + '/api/health'), wrap(backend + '/api/health'), 'Haris AI'],
    ['non-export extension', wrap(backend + '/api/download/export.html'), wrap(backend + '/api/download/export.html'), 'Haris AI'],
    ['non-http target', wrap('javascript:alert%281%29'), wrap('javascript:alert%281%29'), 'Haris AI'],
    ['duplicate targets', wrap(backend + csvPath) + '&url=' + encodeURIComponent(backend + jsonPath), wrap(backend + csvPath) + '&url=' + encodeURIComponent(backend + jsonPath), 'Haris AI'],
  ])('%s uses ordinary navigation in both markdown paths', async (_name, href, expectedHref, label) => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: ui });
    for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    const markdown = `[Haris AI](${href})`;
    try {
      for (const segmented of [false, true]) {
        await act(async () => root.render(createElement(ChatBubble, {
          role: 'agent',
          content: markdown,
          contentOnly: true,
          segments: segmented ? [{ kind: 'text', text: markdown }] : [],
        })));
        const anchor = host.querySelector('a');
        expect(anchor?.getAttribute('href')).toBe(expectedHref);
        expect(anchor?.textContent).toBe(label);
        expect(anchor?.getAttribute('rel')).toBe('noopener noreferrer');
        expect(anchor?.getAttribute('target')).toBe('_blank');
        expect(anchor?.hasAttribute('download')).toBe(false);
      }
    } finally {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    }
  });
});
