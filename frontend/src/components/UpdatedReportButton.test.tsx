import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, expect, it, vi } from 'vitest';
import UpdatedReportButton from './UpdatedReportButton';

const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock('axios', () => ({
  default: { create: () => ({ post, get, interceptors: { request: { use: vi.fn() } } }) },
}));
vi.mock('../api/harisApi', () => ({ BASE_URL: 'https://example.invalid' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
import { errorMessage, jobsApi, insightsApi, setChatPrefill, consumeChatPrefill } from '../api/harnessApi';

describe('updated report flow', () => {
  it('preserves one-shot string callers and rejects structured handoff from another identity', () => {
    const values = new Map<string, string>();
    vi.stubGlobal('sessionStorage', {
      getItem: (key: string) => values.get(key) ?? null,
      setItem: (key: string, value: string) => values.set(key, value),
      removeItem: (key: string) => values.delete(key),
    });
    try {
      setChatPrefill('Legacy action prompt');
      expect(consumeChatPrefill()).toBe('Legacy action prompt');
      expect(consumeChatPrefill()).toBeNull();
      const prefill = { prompt: 'Discuss report', insightId: 'report', reportVersion: 2 };
      setChatPrefill(prefill, 'alice');
      expect(consumeChatPrefill('bob')).toBeNull();
      setChatPrefill(prefill, 'alice');
      expect(consumeChatPrefill('alice')).toEqual(prefill);
      expect(consumeChatPrefill('alice')).toBeNull();
    } finally { vi.unstubAllGlobals(); }
  });

  it.each([404, 409, 503])('preserves exact report HTTP %s without fallback lookup', async status => {
    const error = { response: { status } };
    get.mockRejectedValueOnce(error);
    await expect(insightsApi.get('report', 2)).rejects.toBe(error);
  });

  it('reads latest persisted digest with cancellation and handles no report', async () => {
    const signal = new AbortController().signal;
    get.mockResolvedValueOnce({ data: { digest: null } });
    expect(await insightsApi.latestWeeklyDigest(signal)).toBeNull();
    expect(get).toHaveBeenCalledWith('/api/insights/latest-weekly-digest', { signal });
  });

  it('fetches exact encoded identity and rejects a different persisted version', async () => {
    const insight = { id: 'report/id', details: { report_version: 2 } };
    get.mockResolvedValueOnce({ data: { insight } });
    expect((await insightsApi.get('report/id', 2)).id).toBe('report/id');
    expect(get).toHaveBeenCalledWith('/api/insights/report%2Fid', { params: { reportVersion: 2 }, signal: undefined });
    get.mockResolvedValueOnce({ data: { insight } });
    await expect(insightsApi.get('report/id', 1)).rejects.toThrow('no longer matches');
  });

  it('renders explicit refresh intent and account/notification semantics', () => {
    const html = renderToStaticMarkup(createElement(UpdatedReportButton, {
      busy: false, active: false, onGenerate: vi.fn(),
    }));
    expect(html).toContain('Generate updated report');
    expect(html).toContain('Original preserved');
    expect(html).toContain('Savings use your signed-in account');
    expect(html).not.toContain('disabled=""');
  });

  it.each([{ busy: true, active: false }, { busy: false, active: true }])(
    'disables duplicate generation while busy or awaiting durable completion',
    (state) => {
      const html = renderToStaticMarkup(createElement(UpdatedReportButton, {
        ...state, onGenerate: vi.fn(),
      }));
      expect(html).toContain('disabled=""');
      expect(html).toContain('Updating report...');
    },
  );

  it('posts only parent identity, no caller-controlled week, revision, or action owner', async () => {
    const dispatch = { run_id: 'new-run', deduplicated: false };
    post.mockResolvedValueOnce({ data: dispatch });
    expect(await jobsApi.refreshReport('weekly-digest-2026-W40')).toEqual(dispatch);
    expect(post).toHaveBeenCalledWith('/api/insights/weekly-digest-2026-W40/refresh', {});
  });

  it('preserves conflict reason without falling back to original cron dispatch', async () => {
    const error = { response: { status: 409, data: { detail: 'Weekly revision limit reached.' } } };
    post.mockRejectedValueOnce(error);
    await expect(jobsApi.refreshReport('report')).rejects.toEqual(error);
    expect(errorMessage(error)).toBe('Weekly revision limit reached.');
  });
});
