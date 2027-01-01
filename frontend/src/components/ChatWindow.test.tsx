// @vitest-environment jsdom

import { act, createElement, StrictMode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const state = vi.hoisted(() => ({ realBubble: false, streams: [] as Array<{ onmessage?: (event: { data: string }) => void; onerror?: (event: object) => void; close: () => void }> }));
vi.mock('event-source-polyfill', () => ({
  EventSourcePolyfill: class {
    static CLOSED = 2;
    readyState = 1;
    close = vi.fn();
    constructor() { state.streams.push(this); }
  },
}));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => ({ user: { user_id: 'test' }, sessionExpired: false }) }));
vi.mock('../contexts/FeatureContext', () => ({ useFeatures: () => ({ features: {}, loading: false }) }));
vi.mock('../utils/sessionManager', () => ({ checkSession: async () => 'valid', broadcastSessionExpired: vi.fn() }));
vi.mock('../auth/tokenProvider', () => ({ eventSourceHeaders: async () => ({}), attachAuthHeader: (config: unknown) => config }));
vi.mock('../services/speechService', () => ({ speechService: { stopSpeech: vi.fn(), getAvailableVoices: () => [] } }));
vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => ({ isDark: false }) }));
vi.mock('./ChatBubble', async importOriginal => {
  const { default: Bubble } = await importOriginal<typeof import('./ChatBubble')>();
  return { default: (props: React.ComponentProps<typeof Bubble>) => state.realBubble
    ? createElement(Bubble, props)
    : createElement('article', { 'data-role': props.role }, props.content,
      props.chartData ? createElement('img', { alt: 'Anomaly chart', src: `data:image/png;base64,${props.chartData}` }) : null,
      ...Object.values(props.mcpUiResources || {}).map(uri => createElement('div', { key: uri, 'data-resource-uri': uri })),
      props.anomalySummary ? createElement('span', null, 'Confidence summary') : null) };
});

import ChatWindow from './ChatWindow';
import { mcpServersApi } from '../api/platformApi';
import { messageFeedbackAPI } from '../services/api';

let host: HTMLDivElement;
let root: Root;

beforeEach(() => {
  (globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;
  state.streams.length = 0;
  state.realBubble = false;
  localStorage.clear();
  sessionStorage.clear();
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, json: async () => ({ requests: [] }) })));
  HTMLElement.prototype.scrollIntoView = vi.fn();
  HTMLElement.prototype.scrollTo = vi.fn();
  vi.spyOn(console, 'log').mockImplementation(() => {});
  host = document.createElement('div');
  document.body.append(host);
  root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount());
  host.remove();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

async function send(prompt: string) {
  const input = host.querySelector('textarea')!;
  await act(async () => {
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value')!.set!.call(input, prompt);
    input.dispatchEvent(new Event('input', { bubbles: true }));
  });
  await act(async () => input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
}

function emit(event: Record<string, unknown>, index = state.streams.length - 1) {
  state.streams[index].onmessage?.({ data: JSON.stringify(event) });
}

function button(label: string) {
  return [...document.querySelectorAll('button')].find(item => item.textContent === label)!;
}

function action(id: string) {
  return { function_name: `lookup_${id}`, request_id: id, arguments: { resource: `resource-${id}` } };
}

function approval(id: string) {
  return { role: 'approval_request', content: JSON.stringify(action(id)) };
}

const done = { content: '[DONE]' };

function continuation(...events: Record<string, unknown>[]) {
  const body = events.map(event => `data: ${JSON.stringify(event)}`).join('\n\n');
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream' } });
}

function decisions() {
  return vi.mocked(fetch).mock.calls.filter(([url]) => String(url).endsWith('/api/approval-response'))
    .map(([, options]) => JSON.parse(String(options?.body)));
}

describe('ChatWindow durable feedback', () => {
  const final = { ...done, event_type: 'done', reply_seq: 43, reply_id: `reply:${'a'.repeat(32)}` };
  const text = { role: 'agent', streaming: true, content: 'Answer' };
  const thumbs = () => host.querySelectorAll<HTMLButtonElement>('[aria-label="Helpful"]');

  beforeEach(() => {
    state.realBubble = true;
    vi.spyOn(messageFeedbackAPI, 'submit').mockImplementation(async (session_id, { message_id }) =>
      ({ status: 'recorded', session_id, message_id }));
  });

  it('consumes a one-shot prompt once and rates only the new confirmed answer after remount', async () => {
    sessionStorage.setItem('pendingChatPrompt', 'Analyze once');
    const render = () => act(async () => root.render(createElement(StrictMode, null,
      createElement(MemoryRouter, null, createElement(ChatWindow)))));
    await render();
    expect(state.streams).toHaveLength(1);
    const session = localStorage.getItem('sessionId');
    act(() => { emit(text); emit({ ...final, reply_seq: 7, reply_id: `reply:${'b'.repeat(32)}` }); });
    expect(thumbs()).toHaveLength(1);
    act(() => root.render(null));
    await render();
    expect(localStorage.getItem('sessionId')).toBe(session);
    expect(state.streams).toHaveLength(1);
    await send('Try again');
    act(() => { emit(text); emit({ role: 'system', event_type: 'error', content: 'Interrupted' }); emit(done); });
    expect(thumbs()).toHaveLength(0);
    await send('Continue');
    act(() => {
      emit({ role: 'system', event_type: 'error', content: 'Continuing in a fresh conversation.' });
      emit(text);
      emit(final, 0);
    });
    expect(thumbs()).toHaveLength(0);
    act(() => emit(final));
    expect(thumbs()).toHaveLength(1);
    await act(async () => thumbs()[0].click());
    expect(messageFeedbackAPI.submit).toHaveBeenCalledWith(session, {
      message_id: final.reply_id, reply_seq: 43, rating: 'up',
    });
  });

  it('offers one live vote only after the last approval segment has confirmed text', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Review');
    act(() => { emit(text); emit(approval('first')); emit(done); });
    expect(thumbs()).toHaveLength(0);
    vi.mocked(fetch).mockResolvedValueOnce(continuation(text, approval('second'), done));
    await act(async () => button('Approve').click());
    expect(thumbs()).toHaveLength(0);
    vi.mocked(fetch).mockResolvedValueOnce(continuation(text, final));
    await act(async () => button('Approve').click());
    expect(thumbs()).toHaveLength(1);
    await act(async () => thumbs()[0].click());
    expect(messageFeedbackAPI.submit).toHaveBeenCalledWith(localStorage.getItem('sessionId'), {
      message_id: final.reply_id, reply_seq: 43, rating: 'up',
    });
  });

  it('does not offer ratings for partial, failed, or unconfirmed replies', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    for (const terminal of [done, { ...final, reply_seq: 0 }, { ...final, reply_id: 'client' }]) {
      await send('Question');
      act(() => { emit(text); emit(terminal); });
    }
    await send('Interrupted');
    act(() => { emit(text); state.streams.at(-1)?.onerror?.({}); });
    await send('Approval');
    act(() => { emit(text); emit(approval('first')); emit(done); });
    vi.mocked(fetch).mockResolvedValueOnce(continuation(final));
    await act(async () => button('Approve').click());
    expect(thumbs()).toHaveLength(0);
    expect(host.querySelector('[aria-label="Not helpful"]')).toBeNull();
    expect(messageFeedbackAPI.submit).not.toHaveBeenCalled();
  });
});

describe('ChatWindow approval recovery', () => {
  it.each([409, 422, 'stream'])('refreshes a conflict (%s) without deciding the replacement', async status => {
    vi.mocked(fetch).mockResolvedValueOnce(Response.json({ requests: [action('one'), action('two')] }));
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
    expect(dialog()).toMatch(/lookup_one.*resource-one.*lookup_two.*resource-two/s);
    vi.mocked(fetch)
      .mockResolvedValueOnce(typeof status === 'number' ? new Response(null, { status })
        : continuation({ event_type: 'error', role: 'system', content: 'Approval changed.' }, done))
      .mockResolvedValueOnce(Response.json({ requests: [action('new'), action('last')] }));
    await act(async () => button('Approve all').click());
    expect(decisions()).toEqual([{ sessionId: localStorage.getItem('sessionId'), approved: true, request_ids: ['one', 'two'] }]);
    expect(dialog()).toMatch(/lookup_new.*resource-new.*lookup_last.*resource-last/s);
    expect(host.querySelector('textarea')?.disabled).toBe(true);
    vi.mocked(fetch).mockResolvedValueOnce(continuation(done));
    await act(async () => button('Reject all').click());
    expect(decisions()[1]).toMatchObject({ approved: false, request_ids: ['new', 'last'] });
    expect(host.querySelector('textarea')?.disabled).toBe(false);
  });

  it.each([403, 404])('retires unavailable approvals on HTTP %s', async status => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Review');
    act(() => { emit(approval('old')); emit(done); });
    vi.mocked(fetch).mockResolvedValueOnce(new Response(null, { status }));
    await act(async () => button('Approve').click());
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(host.textContent).toContain(status === 403 ? 'Permission denied' : 'no longer available');
    expect(host.querySelector('textarea')?.disabled).toBe(false);
    expect(decisions()).toHaveLength(1);
  });

  it('never offers a partial decision for a malformed or duplicate request', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    for (const invalid of [approval('first'), { role: 'approval_request', content: '{"function_name":"missing"}' }]) {
      await send('Review');
      act(() => { emit(approval('first')); emit(invalid); emit(done); });
      expect(document.querySelector('[role="dialog"]')).toBeNull();
      expect(host.querySelector('textarea')?.disabled).toBe(false);
    }
    expect(decisions()).toEqual([]);
  });

  it('ignores stale restoration after a new turn and aborts a decision on teardown', async () => {
    let resolve!: (response: Response) => void;
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>(finish => { resolve = finish; }));
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Review');
    await act(async () => resolve(Response.json({ requests: [action('stale')] })));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    act(() => { emit(approval('current')); emit(done); });
    vi.mocked(fetch).mockImplementationOnce(() => new Promise<Response>(finish => { resolve = finish; }));
    await act(async () => button('Approve').click());
    const options = vi.mocked(fetch).mock.calls.at(-1)?.[1];
    expect(options?.credentials).toBe('include');
    expect(options?.headers).toMatchObject({ 'X-Requested-With': 'XMLHttpRequest' });
    expect(host.querySelector('textarea')?.disabled).toBe(true);
    act(() => root.render(null));
    expect(options?.signal?.aborted).toBe(true);
    await act(async () => resolve(continuation(approval('late'), done)));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    expect(decisions()).toHaveLength(1);
  });

  it.skipIf(!process.env.HARIS_TEST_UI_URL || !process.env.HARIS_TEST_BROWSER_MODULE)(
    'reviews all actions in Edge and never reuses consent after a conflict', async () => {
      const { chromium } = await import(/* @vite-ignore */ process.env.HARIS_TEST_BROWSER_MODULE!);
      const browser = await chromium.launch({ channel: 'msedge', headless: true });
      try {
        const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
        const posts: unknown[] = [];
        await page.addInitScript(() => localStorage.setItem('haris_tour_seen', 'true'));
        await page.route('**/env-config.js', (route: { fulfill: (options: object) => Promise<void> }) =>
          route.fulfill({ contentType: 'application/javascript', body: 'window._env_ = {};' }));
        await page.route('**/health', (route: { fulfill: (options: object) => Promise<void> }) => route.fulfill({ json: {} }));
        await page.route('**/api/**', async (route: {
          request: () => { url: () => string; postDataJSON: () => unknown };
          continue: () => Promise<void>; fulfill: (options: object) => Promise<void>;
        }) => {
          const path = new URL(route.request().url()).pathname;
          if (!path.startsWith('/api/')) return route.continue();
          if (path === '/api/approval-response') {
            posts.push(route.request().postDataJSON());
            if (posts.length === 1) return route.fulfill({ status: 409, json: {} });
            return route.fulfill({ contentType: 'text/event-stream', body: await continuation(done).text() });
          }
          if (path === '/api/ask-stream') {
            const body = await continuation(approval('one'), approval('two'), done).text();
            return route.fulfill({ contentType: 'text/event-stream', body: ':'.repeat(2048) + '\n\n' + body + '\n\n' });
          }
          await route.fulfill({ json: path === '/api/auth/check' ? { authenticated: true, user: { username: 'review' } }
            : path === '/api/approval-pending' ? { requests: posts.length ? [action('new')] : [] } : {} });
        });
        await page.goto(process.env.HARIS_TEST_UI_URL!, { waitUntil: 'domcontentloaded' });
        await page.getByRole('textbox').fill('Show updates');
        await page.getByRole('button', { name: 'Send message', exact: true }).click();
        const dialog = page.getByRole('dialog');
        await dialog.getByText('resource-one').waitFor();
        await dialog.getByText('resource-two').waitFor();
        await page.keyboard.press('Escape');
        await page.getByRole('button', { name: 'Review', exact: true }).click();
        expect(posts).toHaveLength(0);
        await dialog.getByRole('button', { name: 'Approve all' }).click();
        await dialog.getByText('resource-new').waitFor();
        expect(posts).toMatchObject([{ approved: true, request_ids: ['one', 'two'] }]);
        await dialog.getByRole('button', { name: 'Reject', exact: true }).click();
        await page.locator('textarea:enabled').waitFor();
        expect(posts).toHaveLength(2);
        expect(posts[1]).toMatchObject({ approved: false, request_ids: ['new'] });
      } finally {
        await browser.close();
      }
    }, 90000,
  );
});

const summary = { role: 'anomaly_summary', content: JSON.stringify({ summary: { available: true, windows_evaluated: 2 }, detection_confidence: 'low' }) };
const chart = { role: 'agent', content: '', chart_included: true, chart_data: 'aW1hZ2U=', chart_format: 'png' };

describe('ChatWindow visualization delivery', () => {
  it('identifies the MCP server in streamed and completed tool activity', async () => {
    const key = `native_${'a'.repeat(64)}`;
    const tool = `${key}___query_costs`;
    vi.spyOn(mcpServersApi, 'list').mockResolvedValue({ builtin: [], custom: [{
      key, name: 'Azure Resource Manager MCP', url: 'https://mcp.management.azure.com/',
      transport: 'streamable-http', auth_mode: 'none', approval_mode: 'always', enabled: true, builtin: false, has_token: false,
    }], transports: [], approval_modes: [] });
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Show costs');
    act(() => emit({ role: 'system', event_type: 'tool_call_start', content: 'Running tool', activity: {
      call_id: 'cost-call', tool_name: tool, source: 'Tool', phase: 'running', inputs: {},
    } }));
    expect(host.querySelector('.ts-activity-name')?.textContent).toBe('Azure Resource Manager MCP · query_costs');
    act(() => {
      emit({ role: 'system', event_type: 'tool_result', content: 'Tool completed', activity: {
        call_id: 'cost-call', tool_name: tool, source: 'Tool', phase: 'completed', inputs: {},
      } });
      emit({ role: 'agent', content: 'Costs found', streaming: true });
      emit({ content: '[DONE]' });
    });
    expect(host.querySelector('.ts-activity-name')?.textContent).toBe('Azure Resource Manager MCP · query_costs');
  });

  it.skipIf(!process.env.HARIS_TEST_UI_URL || !process.env.HARIS_TEST_BROWSER_MODULE)(
    'keeps chart-first responses visible and turn-scoped in Edge across viewports and themes', async () => {
      const { chromium } = await import(/* @vite-ignore */ process.env.HARIS_TEST_BROWSER_MODULE!);
      const browser = await chromium.launch({ channel: 'msedge', headless: true });
      try {
        for (const width of [1440, 390]) {
          for (const theme of ['light', 'dark']) {
            const page = await browser.newPage({ viewport: { width, height: 1000 } });
            const imageData = await page.evaluate(() => {
              const canvas = document.createElement('canvas');
              canvas.width = 700;
              canvas.height = 260;
              const context = canvas.getContext('2d')!;
              context.fillStyle = '#ffffff';
              context.fillRect(0, 0, 700, 260);
              context.strokeStyle = '#168b68';
              context.lineWidth = 3;
              context.beginPath();
              for (let index = 0; index < 30; index++) {
                const horizontal = 20 + index * 22;
                const vertical = index === 12 ? 30 : 140 + Math.sin(index) * 20;
                if (index) context.lineTo(horizontal, vertical);
                else context.moveTo(horizontal, vertical);
              }
              context.stroke();
              context.fillStyle = '#c13b45';
              context.beginPath();
              context.arc(284, 30, 6, 0, Math.PI * 2);
              context.fill();
              return canvas.toDataURL('image/png').split(',')[1];
            });
            await page.addInitScript((mode: string) => {
              localStorage.setItem('haris_tour_seen', 'true');
              localStorage.setItem('finelle-theme-mode', mode);
            }, theme);
            await page.route('**/env-config.js', (route: { fulfill: (options: object) => Promise<void> }) => route.fulfill({ contentType: 'application/javascript', body: 'window._env_ = {};' }));
            await page.route('**/api/**', async (route: { request: () => { url: () => string }; continue: () => Promise<void>; fulfill: (options: object) => Promise<void> }) => {
              const url = new URL(route.request().url());
              if (!url.pathname.startsWith('/api/')) return route.continue();
              if (url.pathname === '/api/ask-stream') {
                const events: Record<string, unknown>[] = url.searchParams.get('prompt') === 'Detect anomalies and chart'
                  ? [summary, { ...chart, chart_data: imageData }]
                  : [{ role: 'agent', content: 'Conceptual answer', streaming: true }];
                await route.fulfill({ contentType: 'text/event-stream', body: ':'.repeat(2048) + '\n\n' + [...events, { content: '[DONE]' }].map(event => `data: ${JSON.stringify(event)}\n\n`).join('') });
              } else {
                await route.fulfill({ json: url.pathname === '/api/auth/check'
                  ? { authenticated: true, user: { username: 'visual-test' } }
                  : url.pathname === '/api/approval-pending' ? { requests: [] } : {} });
              }
            });
            await page.goto(process.env.HARIS_TEST_UI_URL!, { waitUntil: 'domcontentloaded' });
            await page.getByRole('textbox').fill('Detect anomalies and chart');
            await page.getByRole('button', { name: 'Send message', exact: true }).click();
            await page.getByRole('status', { name: 'Anomaly cost impact summary' }).waitFor();
            await page.locator('img[src^="data:image"]').waitFor();
            const chartImage = page.locator('img[src^="data:image"]').first();
            expect(await chartImage.evaluate(async (image: HTMLImageElement) => {
              await image.decode();
              return image.naturalWidth;
            })).toBe(700);
            expect(await page.locator('.jzy-chat-content').count()).toBe(2);
            await page.getByRole('textbox').fill('Explain isolation forest');
            await page.getByRole('button', { name: 'Send message', exact: true }).click();
            await page.getByText('Conceptual answer', { exact: true }).waitFor();
            const latest = page.locator('.jzy-chat-content').last();
            expect(await latest.locator('.jzy-anomaly-summary-banner, img[src^="data:image"]').count()).toBe(0);
            expect(await page.locator('.jzy-anomaly-summary-banner').count()).toBe(1);
            const bounds = await page.locator('.jzy-anomaly-summary-banner').boundingBox();
            expect(bounds.x + bounds.width).toBeLessThanOrEqual(width);
            await page.screenshot({ path: `../.azure/chart-delivery-${width}-${theme}.png`, fullPage: true });
            await page.close();
          }
        }
      } finally {
        await browser.close();
      }
    }, 120000,
  );

  it('renders MCP charts immediately without waiting for model text', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Chart costs');
    act(() => emit({ role: 'mcp_ui', content: JSON.stringify({ chartUrl: '/charts/current', resourceUri: 'ui://chart/current' }) }));
    expect(host.querySelector('article[data-role="agent"] [data-resource-uri="ui://chart/current"]')).not.toBeNull();
    act(() => emit({ content: '[DONE]' }));
    await send('Explain the concept');
    act(() => emit({ role: 'agent', content: 'Explanation', streaming: true }));
    expect(host.querySelectorAll('article[data-role="agent"]')[1].querySelector('[data-resource-uri]')).toBeNull();
  });

  it('renders summary immediately and keeps batched charts on their own turn', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Explain costs');
    act(() => { emit({ role: 'agent', content: 'First answer', streaming: true }); emit({ content: '[DONE]' }); });
    await send('Detect anomalies and chart');
    act(() => emit(summary));
    expect(host.querySelectorAll('article[data-role="agent"]')).toHaveLength(2);
    act(() => { emit(chart); emit({ role: 'agent', content: 'Two anomalies', streaming: true }); emit({ content: '[DONE]' }); });
    const answers = host.querySelectorAll('article[data-role="agent"]');
    expect(answers[0].querySelector('img')).toBeNull();
    expect(answers[0].textContent).not.toContain('Confidence');
    expect(answers[1].querySelector('img')).not.toBeNull();
    expect(answers[1].textContent).toContain('Confidence summary');
    await send('Explain isolation forest');
    act(() => { emit({ role: 'agent', content: 'Stale chart' }, 1); emit({ role: 'agent', content: 'Conceptual answer', streaming: true }); });
    const latest = host.querySelectorAll('article[data-role="agent"]')[2];
    expect(latest.textContent).toBe('Conceptual answer');
    expect(latest.querySelector('img')).toBeNull();
  });

  it('renders charts from approval continuation before any final model text', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Detect anomalies');
    act(() => emit({ role: 'approval_request', content: JSON.stringify({ function_name: 'query_adx_database', request_id: 'approval-1' }) }));
    act(() => emit(done));
    vi.mocked(fetch).mockResolvedValueOnce(continuation(summary, chart, done));
    await act(async () => button('Approve').click());
    expect(decisions()).toEqual([{ sessionId: localStorage.getItem('sessionId'), approved: true, request_ids: ['approval-1'] }]);
    const answer = host.querySelector('article[data-role="agent"]');
    expect(answer?.querySelector('img')).not.toBeNull();
    expect(answer?.textContent).toContain('Confidence summary');
  });

  it('reviews all initial and follow-up inputs and submits only the explicitly decided batch', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Show updates');
    act(() => emit(approval('one')));
    expect(document.querySelector('[role="dialog"]')).toBeNull();
    act(() => { emit(approval('two')); emit(done); state.streams[0].onerror?.({}); });
    const dialog = () => document.querySelector('[role="dialog"]')?.textContent;
    expect(dialog()).toMatch(/lookup_one.*resource-one.*lookup_two.*resource-two/s);
    expect(host.textContent).not.toContain('interrupted');
    act(() => button('Decide later').click());
    expect(host.querySelector('textarea')?.disabled).toBe(true);
    expect(decisions()).toEqual([]);
    act(() => button('Review').click());
    vi.mocked(fetch).mockResolvedValueOnce(continuation(approval('three'), approval('four'), done));
    const approve = button('Approve all');
    await act(async () => { approve.click(); approve.click(); });
    expect(decisions()).toEqual([{ sessionId: localStorage.getItem('sessionId'), approved: true, request_ids: ['one', 'two'] }]);
    expect(dialog()).toMatch(/lookup_three.*resource-three.*lookup_four.*resource-four/s);
    expect(host.querySelector<HTMLButtonElement>('[aria-label="Start voice input"]')?.disabled).toBe(true);
    vi.mocked(fetch).mockResolvedValueOnce(continuation({ role: 'agent', content: 'Rejected' }, done));
    await act(async () => button('Reject all').click());
    expect(decisions()[1]).toEqual({ sessionId: localStorage.getItem('sessionId'), approved: false, request_ids: ['three', 'four'] });
    expect(dialog()).toBeUndefined();
    expect(host.querySelector('textarea')?.disabled).toBe(false);
  });

  it('keeps the recovery notice distinct from the following answer', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Continue');
    act(() => {
      emit({ role: 'system', event_type: 'error', content: 'Continuing in a fresh conversation.' });
      emit({ role: 'agent', streaming: true, content: 'New ' });
      emit({ role: 'agent', streaming: true, content: 'answer' });
      emit(done);
      state.streams[0].onerror?.({});
    });
    expect([...host.querySelectorAll('article[data-role="agent"]')].map(item => item.textContent))
      .toEqual(['Continuing in a fresh conversation.', 'New answer']);
  });

  it('does not leave an unavailable approval awaiting a decision after an error', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Show updates');
    act(() => {
      emit({ role: 'system', event_type: 'tool_call_start', content: 'Awaiting approval', activity: {
        call_id: 'pending', tool_name: 'lookup', source: 'Tool', phase: 'awaiting_approval', inputs: {},
      } });
      emit({ role: 'agent', event_type: 'error', content: 'Haris is temporarily rate limited.' });
      emit({ content: '[DONE]' });
    });

    expect(host.textContent).not.toContain('Awaiting approval');
    expect(host.textContent).toContain('temporarily rate limited');
  });

  it('unblocks chat and warns when an approval stream ends unexpectedly', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Show updates');
    act(() => emit({ role: 'approval_request', content: JSON.stringify({ function_name: 'lookup', request_id: 'approval-1' }) }));
    act(() => emit(done));
    vi.mocked(fetch).mockResolvedValueOnce(continuation(approval('partial')));
    await act(async () => button('Reject').click());
    expect(document.querySelector('[role="dialog"]')).toBeNull();

    expect(host.querySelector<HTMLButtonElement>('[aria-label="Start voice input"]')?.disabled).toBe(false);
    expect(host.textContent).toContain('outcome is unconfirmed');
    expect(vi.mocked(fetch).mock.calls.filter(([url]) => String(url).includes('/api/approval-response'))).toHaveLength(1);
  });

  it('warns when the main stream disconnects after tool activity', async () => {
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    await send('Show updates');
    act(() => {
      emit({ role: 'system', event_type: 'tool_call_start', content: 'Running tool', activity: {
        call_id: 'lookup', tool_name: 'lookup', source: 'Tool', phase: 'running', inputs: {},
      } });
      state.streams.at(-1)?.onerror?.({});
    });
    expect(host.textContent).toContain('outcome is unconfirmed');
    expect(host.textContent).toContain('final answer');
  });
});