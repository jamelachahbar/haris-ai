import { act, createElement } from 'react';
import { JSDOM } from 'jsdom';
import { createRoot, type Root } from 'react-dom/client';
import { renderToStaticMarkup } from 'react-dom/server';
import { Link, MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom';
import { afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { Insight, JobRunStatus } from '../api/harnessApi';
import InsightsList from '../components/InsightsList';
import DigestStatusBar from '../components/DigestStatusBar';
import { applyInsightFilters, DEFAULT_INSIGHT_FILTERS, hasActiveFilters, latestVersions } from '../utils/insightFilters';
import { digestFailure } from '../utils/weeklyDigest';

vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => ({ isDark: false }) }));
vi.mock('../contexts/TourContext', () => ({ useTour: () => ({ startTour: vi.fn() }) }));
vi.mock('../contexts/FeatureContext', async importOriginal => ({
  ...await importOriginal<typeof import('../contexts/FeatureContext')>(),
  useFeatures: () => ({ features: { action_center: true, weekly_insights: true, savings_ledger: true }, loading: false, failed: false }),
}));
const fixture = vi.hoisted(() => ({
  user: { username: 'fixture-user' } as { username: string; user_id?: string; tenant_id?: string } | null,
  latest: vi.fn().mockResolvedValue(null), get: vi.fn(), list: vi.fn().mockResolvedValue([]), streams: vi.fn(),
  checkSession: vi.fn().mockResolvedValue('valid'),
  run: vi.fn(), status: vi.fn(), prefill: vi.fn(),
  entra: false, expired: false,
}));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => ({ user: fixture.user, signedInWithEntra: fixture.entra, sessionExpired: fixture.expired }) }));
vi.mock('../config/env', () => ({ default: { BACKEND_URL: '' }, loadRuntimeConfig: vi.fn() }));
vi.mock('../api/harisApi', () => ({ BASE_URL: '' }));
vi.mock('../components/SettingsModal', () => ({ default: () => null }));
vi.mock('../api/harnessApi', async importOriginal => {
  const actual = await importOriginal<typeof import('../api/harnessApi')>();
  fixture.prefill.mockImplementation(actual.setChatPrefill);
  return {
  ...actual,
  insightsApi: { list: fixture.list, get: fixture.get, latestWeeklyDigest: fixture.latest },
  jobsApi: { run: fixture.run, getStatus: fixture.status, retry: vi.fn(), refreshReport: vi.fn() },
  fetchDemoMode: vi.fn().mockResolvedValue(false),
  errorMessage: (err: unknown) => String(err),
  isUnavailable: () => false,
  setChatPrefill: fixture.prefill,
  consumeChatPrefill: actual.consumeChatPrefill,
};
});
vi.mock('../services/speechService', () => ({ speechService: {} }));
vi.mock('../utils/sessionManager', () => ({ checkSession: fixture.checkSession, broadcastSessionExpired: vi.fn() }));
vi.mock('../auth/tokenProvider', () => ({ eventSourceHeaders: vi.fn().mockResolvedValue({}), attachAuthHeader: vi.fn(config => config) }));
vi.mock('event-source-polyfill', () => ({ EventSourcePolyfill: class {
  constructor(url: string) { fixture.streams(url); }
  close() {}
} }));
import InsightsPanel from './InsightsPanel';
import ChatWindow from '../components/ChatWindow';
import NavBar from '../components/NavBar';
import WeeklyDigestReady from '../components/WeeklyDigestReady';

function digest(id: string, period: string, version: number, summary: string, createdAt: string, content?: string): Insight {
  const details: Record<string, unknown> = { report_period: period, report_version: version };
  if (content) details.agent_response = { content };
  return {
    id, title: `Weekly FinOps digest: ${period}`, summary, job_name: 'weekly-digest',
    created_at: createdAt, details, raw: {},
  };
}

const items: Insight[] = [
  digest('w40-v2', '2026-W40', 2, 'New W40 summary.', '2026-10-04T12:00:00Z'),
  digest('w40-v1', '2026-W40', 1, 'Old W40 summary.', '2026-10-03T12:00:00Z'),
  digest('w39-v1', '2026-W39', 1, 'W39 summary.', '2026-09-27T12:00:00Z',
    '## Executive summary\nW39 summary.\n## Rightsizing\nResize vm-alpha-unique to a smaller SKU.'),
  {
    id: 'anomaly-1', title: 'Storage spend spike', summary: 'Storage cost doubled.', job_name: 'daily-anomaly-scan',
    severity: 'High', created_at: '2026-10-02T08:00:00Z', details: {}, raw: {},
  },
];

const render = (initialFilters = DEFAULT_INSIGHT_FILTERS) =>
  renderToStaticMarkup(createElement(InsightsList, { items, renderActions: () => null, initialFilters }));

describe('insights list filtering', () => {
  it('keeps an exact older pinned report in one list with one set of controls', () => {
    const html = renderToStaticMarkup(createElement(InsightsList, {
      items: [items[1], items[0], items[2]], pinnedInsight: items[1], renderActions: () => null,
    }));
    expect((html.match(/aria-label="Filter insights"/g) ?? []).length).toBe(1);
    const document = new JSDOM(html).window.document;
    expect(document.querySelectorAll('details.insight-card')).toHaveLength(3);
    expect([...document.querySelectorAll('.insight-card__summary')].filter(summary => summary.textContent?.includes('Version 1') && summary.textContent?.includes('2026-W40'))).toHaveLength(1);
    expect(html).toContain('New W40 summary.');
  });
  it('shows only the newest version per report by default with a hidden-versions hint', () => {
    expect(latestVersions(items).map(item => item.id)).toEqual(['w40-v2', 'w39-v1', 'anomaly-1']);
    const html = render();
    expect(html).toContain('Showing 3 of 4');
    expect(html).toContain('1 older version hidden.');
    expect(html).toContain('Show all versions');
    expect(html).toContain('New W40 summary.');
    expect(html).not.toContain('Old W40 summary.');
    expect(html).toMatch(/<button[^>]*aria-pressed="true"[^>]*>Latest only<\/button>/);
    expect(html).not.toContain('Clear filters');
  });

  it('shows all versions when latest-only is off and offers to clear filters', () => {
    const html = render({ ...DEFAULT_INSIGHT_FILTERS, latestOnly: false });
    expect(html).toContain('Showing 4 of 4');
    expect(html).toContain('Old W40 summary.');
    expect(html).not.toContain('older version hidden');
    expect(html).toContain('Clear filters');
  });

  it('narrows the list with pressed job and severity chips', () => {
    const html = render({ ...DEFAULT_INSIGHT_FILTERS, jobs: ['daily-anomaly-scan'] });
    expect(html).toContain('Showing 1 of 4');
    expect(html).toContain('Storage spend spike');
    expect(html).not.toContain('Weekly FinOps digest');
    expect(html).toMatch(/<button[^>]*aria-pressed="true"[^>]*>daily-anomaly-scan<\/button>/);
    expect(html).toMatch(/<button[^>]*aria-pressed="false"[^>]*>weekly-digest<\/button>/);
    expect(html).toContain('aria-label="Filter by job type"');
    expect(html).toContain('aria-label="Filter by severity"');
    expect(applyInsightFilters(items, { ...DEFAULT_INSIGHT_FILTERS, severities: ['high'] }).shown.map(item => item.id))
      .toEqual(['anomaly-1']);
  });

  it('matches report section text, not only title and summary', () => {
    const html = render({ ...DEFAULT_INSIGHT_FILTERS, text: 'VM-ALPHA-UNIQUE' });
    expect(html).toContain('Showing 1 of 4');
    expect(html).toContain('Weekly FinOps digest: 2026-W39');
    expect(html).not.toContain('Storage spend spike');
  });

  it('clear filters restores the default view and shows an empty state when nothing matches', () => {
    const filters = { ...DEFAULT_INSIGHT_FILTERS, text: 'no-such-term', jobs: ['weekly-digest'], latestOnly: false };
    expect(hasActiveFilters(filters)).toBe(true);
    const html = render(filters);
    expect(html).toContain('Showing 0 of 4');
    expect(html).toContain('No insights match these filters.');
    expect(html).toContain('Clear filters');
    expect(hasActiveFilters(DEFAULT_INSIGHT_FILTERS)).toBe(false);
    expect(applyInsightFilters(items, DEFAULT_INSIGHT_FILTERS).shown).toHaveLength(3);
  });

  it('renders collapsible cards with only the first open and expand/collapse controls', () => {
    const html = render();
    expect(html.match(/<details class="panel-list__row insight-card"/g)).toHaveLength(3);
    expect(new JSDOM(html).window.document.querySelectorAll('details.insight-card[open]')).toHaveLength(1);
    expect(html).toContain('Version 2 (updated)');
    expect(html).toContain('Expand all');
    expect(html).toContain('Collapse all');
  });

  it('keeps the Insights search input compact and controls grouped for responsive layout', () => {
    const html = render();
    expect(html).toMatch(/class="[^"]*insights-filter[^"]*"/);
    expect(html).toContain('max-width:28rem');
    expect(html).toContain('height:2.5rem');
    expect(html).toContain('class="panel-card insights-list__controls"');
    expect(html).toContain('class="insights-list__summary"');
  });
});

describe('digest status bar', () => {
  const run: JobRunStatus = {
    run_id: 'run-123', job_name: 'weekly-digest', period: '2026-W40', executor: 'aca', status: 'failed',
    stage: 'synthesis', attempt: 3, max_attempts: 3, created_at: '2026-10-04T10:00:00Z',
    updated_at: '2026-10-04T10:05:00Z', correlation_id: 'corr-456',
    error: { code: 'invalid_synthesis_output', message: 'Synthesis output failed schema validation.' },
  };

  it('shows one concise sentence, Retry and dismiss, with technical details collapsed', () => {
    const html = renderToStaticMarkup(createElement(DigestStatusBar, {
      notice: { kind: 'error', text: digestFailure('invalid_synthesis_output') },
      run, previousReportShown: true, canRetry: true, retryDisabled: false,
      onRetry: vi.fn(), onDismiss: vi.fn(),
    }));
    expect(html).toContain('Haris produced a report that failed validation.');
    expect(html).toContain('The previous successful report is still shown.');
    expect(html).toContain('>Retry<');
    expect(html).toContain('aria-label="Dismiss status"');
    expect(html).toMatch(/<details class="digest-status__details"><summary>Details<\/summary>/);
    expect(html).not.toMatch(/<details[^>]*\sopen(?:[=\s>])/);
    const document = new JSDOM(html).window.document;
    const status = document.querySelector('.digest-status');
    const details = document.querySelector('.digest-status__details');
    expect(status).toBeTruthy();
    expect(details).toBeTruthy();
    expect(status?.contains(details)).toBe(false);
    expect(details?.parentElement).toBe(status?.parentElement);
    const beforeDetails = html.slice(0, html.indexOf('<details'));
    expect(beforeDetails).not.toContain('run-123');
    expect(beforeDetails).not.toContain('invalid_synthesis_output');
    const inDetails = html.slice(html.indexOf('<details'));
    expect(inDetails).toContain('Run ID');
    expect(inDetails).toContain('corr-456');
    expect(inDetails).toContain('invalid_synthesis_output');
  });

  it('omits the previous-report line and Retry when not relevant', () => {
    const html = renderToStaticMarkup(createElement(DigestStatusBar, {
      notice: { kind: 'info', text: 'Weekly digest is queued.' },
      run: { ...run, status: 'queued', error: null }, previousReportShown: false, canRetry: false,
      retryDisabled: false, onRetry: vi.fn(), onDismiss: vi.fn(),
    }));
    expect(html).not.toContain('previous successful report');
    expect(html).not.toContain('>Retry<');
  });
});

describe('insights panel shell', () => {
  it('renders toolbar actions without the stacked technical details block', () => {
    const html = renderToStaticMarkup(createElement(MemoryRouter, null, createElement(InsightsPanel)));
    expect(html).toContain('Run weekly digest');
    expect(html).toContain('Refresh');
    expect(html).not.toContain('Current run technical details');
  });
});

describe('mounted digest handoff components', () => {
  let root: Root;
  let host: HTMLDivElement;
  beforeAll(async () => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'HTMLInputElement', 'Event', 'MouseEvent', 'localStorage', 'sessionStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] });
    }
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true, getComputedStyle: dom.window.getComputedStyle.bind(dom.window), requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout });
    window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false, media: '', onchange: null });
    HTMLElement.prototype.scrollIntoView = vi.fn();
    HTMLElement.prototype.scrollTo = vi.fn();
    Object.assign(HTMLElement.prototype, { attachEvent: vi.fn(), detachEvent: vi.fn() });
  });
  afterEach(async () => {
    if (root) await act(async () => root.unmount());
    host?.remove();
    localStorage.clear();
    sessionStorage.clear();
    fixture.user = { username: 'fixture-user' };
    fixture.streams.mockClear();
    fixture.checkSession.mockResolvedValue('valid');
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.latest.mockReset().mockResolvedValue(null);
    fixture.get.mockReset();
    fixture.run.mockReset();
    fixture.status.mockReset();
    fixture.prefill.mockClear();
    fixture.entra = false;
    fixture.expired = false;
    vi.restoreAllMocks();
  });
  async function mount(element: ReturnType<typeof createElement>, path = '/chat') {
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    await act(async () => root.render(createElement(MemoryRouter, { initialEntries: [path] }, element)));
  }
  async function click(label: string) {
    const button = [...host.querySelectorAll<HTMLButtonElement | HTMLAnchorElement>('button, a')].find(item => item.textContent === label || item.getAttribute('aria-label') === label);
    expect(button).toBeTruthy();
    await act(async () => button!.click());
  }
  function Location() { return createElement('output', null, useLocation().search); }
  function ChatNavigation() {
    const navigate = useNavigate();
    return createElement('div', null,
      createElement(NavBar),
      createElement(Link, { to: '/insights' }, 'Ordinary Insights'),
      createElement(Link, { to: '/chat' }, 'Ordinary Chat'),
      createElement('button', { onClick: () => navigate(-1) }, 'Back'),
      createElement('button', { onClick: () => navigate(1) }, 'Forward'),
      createElement(Location),
      createElement(Routes, null,
        createElement(Route, { path: '/chat', element: createElement(ChatWindow) }),
        createElement(Route, { path: '/insights', element: createElement(InsightsPanel) })));
  }
  const ownerKey = 'haris.chatSession.password%3Adefault%3Afixture-user';
  const otherOwnerKey = 'haris.chatSession.password%3Adefault%3Abob';
  function sentSession(index: number) {
    return new URL(fixture.streams.mock.calls[index][0], 'http://localhost').searchParams.get('sessionId');
  }
  async function sendWelcomeDigest() {
    await click('Discuss');
    await click('Send message');
  }

  it('places expanded digest run diagnostics before Insights controls in normal flow', async () => {
    fixture.list.mockResolvedValue([items[0]]);
    fixture.run.mockResolvedValueOnce({ run_id: 'completed-run', status: 'queued', stage: 'queued', correlation_id: 'corr' });
    fixture.status.mockResolvedValueOnce({
      run_id: 'completed-run', job_name: 'weekly-digest', period: '2026-W40', executor: 'aca',
      status: 'completed', stage: 'done', attempt: 1, max_attempts: 3,
      created_at: '2026-10-04T10:00:00Z', updated_at: '2026-10-04T10:05:00Z', correlation_id: 'corr',
      result: { created_count: 1, message: 'Digest persisted.' }, error: null,
    });
    await mount(createElement(InsightsPanel), '/insights');
    await click('Run weekly digest');
    expect(host.textContent).toContain('Weekly digest completed: Digest persisted.');
    await act(async () => host.querySelector<HTMLElement>('.digest-status__details > summary')?.click());

    const status = host.querySelector('.digest-status');
    const details = host.querySelector<HTMLDetailsElement>('.digest-status__details');
    const controls = host.querySelector('.insights-list__controls');
    expect(details?.open).toBe(true);
    expect(status?.contains(details)).toBe(false);
    const detailsPosition = details && controls ? details.compareDocumentPosition(controls) : 0;
    expect(detailsPosition & document.defaultView!.Node.DOCUMENT_POSITION_FOLLOWING).not.toBe(0);
  });

  it('fresh session intent: real New Chat rotates same-owner SSE ID and consumes URL before reload', async () => {
    localStorage.setItem(ownerKey, 'previous-session');
    localStorage.setItem(otherOwnerKey, 'bob-private-session');
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(ChatNavigation));
    await sendWelcomeDigest();
    expect(sentSession(0)).toBe('previous-session');
    await click('New Chat');
    expect(host.querySelector('output')?.textContent).toBe('');
    expect(host.querySelector('textarea')?.value).toBe('');
    expect(host.querySelector('[aria-label="Pinned report"]')).toBeNull();
    expect(fixture.streams).toHaveBeenCalledTimes(1);
    await sendWelcomeDigest();
    const fresh = sentSession(1);
    expect(fresh).toBeTruthy();
    expect(fresh).not.toBe('previous-session');
    expect(localStorage.getItem(ownerKey)).toBe(fresh);
    expect(localStorage.getItem(otherOwnerKey)).toBe('bob-private-session');
    await act(async () => root.unmount());
    host.remove();
    await mount(createElement(ChatNavigation));
    await sendWelcomeDigest();
    expect(sentSession(2)).toBe(fresh);
    await click('New Chat');
    await sendWelcomeDigest();
    expect(sentSession(3)).not.toBe(fresh);
    expect(localStorage.getItem(otherOwnerKey)).toBe('bob-private-session');
  });

  it('fresh session intent: real Insights handoff rotates SSE ID, preserves exact prefill and does not send', async () => {
    localStorage.setItem(ownerKey, 'previous-session');
    localStorage.setItem(otherOwnerKey, 'bob-private-session');
    fixture.latest.mockResolvedValue(items[0]);
    fixture.list.mockResolvedValue([items[1]]);
    await mount(createElement(ChatNavigation));
    await sendWelcomeDigest();
    fixture.latest.mockResolvedValue(items[1]);
    await click('Ordinary Insights');
    await click('Ask Haris about this');
    expect(host.querySelector('output')?.textContent).toBe('');
    expect(host.querySelector('textarea')?.value).toContain('version 1');
    expect(host.querySelector('[aria-label="Pinned report"]')?.textContent).toContain('Version 1');
    expect(fixture.streams).toHaveBeenCalledTimes(1);
    await click('Send message');
    const request = new URL(fixture.streams.mock.calls[1][0], 'http://localhost');
    expect(request.searchParams.get('sessionId')).toBeTruthy();
    expect(request.searchParams.get('sessionId')).not.toBe(sentSession(0));
    expect(request.searchParams.get('insightId')).toBe('w40-v1');
    expect(request.searchParams.get('reportVersion')).toBe('1');
    expect(localStorage.getItem(ownerKey)).toBe(sentSession(1));
    expect(localStorage.getItem(otherOwnerKey)).toBe('bob-private-session');
  });

  it('fresh session intent: ordinary routes and history reuse SSE ID; welcome Discuss keeps current ID without auto-send', async () => {
    localStorage.setItem(ownerKey, 'current-session');
    localStorage.setItem(otherOwnerKey, 'bob-private-session');
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(ChatNavigation));
    await click('Discuss');
    expect(fixture.streams).not.toHaveBeenCalled();
    expect(localStorage.getItem(ownerKey)).toBe('current-session');
    expect(host.querySelector('textarea')?.value).toContain('version 2');
    await click('Send message');
    await click('Ordinary Insights');
    await click('Ordinary Chat');
    await sendWelcomeDigest();
    await click('Back');
    await click('Forward');
    await sendWelcomeDigest();
    expect([sentSession(0), sentSession(1), sentSession(2)]).toEqual(['current-session', 'current-session', 'current-session']);
    expect(fixture.streams.mock.calls.every(([url]) => new URL(url, 'http://localhost').searchParams.get('insightId') === 'w40-v2')).toBe(true);
    expect(fixture.streams.mock.calls.every(([url]) => new URL(url, 'http://localhost').searchParams.get('reportVersion') === '2')).toBe(true);
    expect(localStorage.getItem(otherOwnerKey)).toBe('bob-private-session');
  });

  it('loads the latest weekly report independently of fifty nonweekly inbox items', async () => {
    fixture.list.mockResolvedValue(Array.from({ length: 50 }, (_, index) => ({ ...items[3], id: `anomaly-${index}` })));
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(InsightsPanel), '/insights');
    expect(fixture.list).toHaveBeenCalledWith(50);
    expect(fixture.latest).toHaveBeenCalled();
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.querySelectorAll('details.insight-card')).toHaveLength(51);
  });

  it('keeps saved reports visible while refreshing and after a refresh fails', async () => {
    fixture.list.mockResolvedValue([items[0]]);
    await mount(createElement(InsightsPanel), '/insights');
    let rejectRefresh!: (error: Error) => void;
    fixture.list.mockReturnValueOnce(new Promise<Insight[]>((_, reject) => { rejectRefresh = reject; }));
    await click('Refresh');
    expect(host.textContent).toContain('New W40 summary.');
    await act(async () => rejectRefresh(new Error('Inbox temporarily unavailable')));
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Showing saved reports');
  });

  it('renders weekly reports when inbox retrieval fails', async () => {
    fixture.list.mockRejectedValueOnce(new Error('Inbox temporarily unavailable'));
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(InsightsPanel), '/insights');
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Inbox temporarily unavailable');
  });

  it('retains the saved weekly report when its refresh fails and the inbox is empty', async () => {
    fixture.latest.mockResolvedValueOnce(items[0]);
    await mount(createElement(InsightsPanel), '/insights');
    fixture.latest.mockRejectedValueOnce(new Error('Weekly report temporarily unavailable'));
    await click('Refresh');
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('Weekly report temporarily unavailable');
  });

  it.each(['empty', 'failure'])('ignores an older %s inbox response after a completed digest refresh', async outcome => {
    let resolveOld!: (value: Insight[]) => void;
    let rejectOld!: (error: Error) => void;
    fixture.list.mockReturnValueOnce(new Promise<Insight[]>((resolve, reject) => { resolveOld = resolve; rejectOld = reject; }));
    await mount(createElement(InsightsPanel), '/insights');
    fixture.list.mockResolvedValueOnce([items[0]]);
    fixture.run.mockResolvedValueOnce({ run_id: 'new-run', status: 'queued', stage: 'queued', correlation_id: 'corr' });
    fixture.status.mockResolvedValueOnce({ run_id: 'new-run', status: 'completed', result: { created_count: 1, message: 'Digest persisted.' } });
    await click('Run weekly digest');
    expect(host.textContent).toContain('New W40 summary.');
    await act(async () => outcome === 'empty' ? resolveOld([]) : rejectOld(new Error('Old inbox failure')));
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.textContent).not.toContain('Old inbox failure');
  });

  it('resolves a deduplicated report by returned ID even when both lists omit it', async () => {
    fixture.run.mockResolvedValueOnce({ run_id: 'existing-run', status: 'queued', stage: 'queued', correlation_id: 'corr', deduplicated: true });
    fixture.status.mockResolvedValueOnce({ run_id: 'existing-run', status: 'completed', result: { created_count: 0, insight_id: 'w40-v2', message: 'An existing digest already covers this period.' } });
    fixture.get.mockResolvedValueOnce(items[0]);
    await mount(createElement(InsightsPanel), '/insights');
    await click('Run weekly digest');
    expect(fixture.get).toHaveBeenCalledWith('w40-v2');
    expect(host.textContent).toContain('Weekly report already available');
    expect(host.textContent).toContain('New W40 summary.');
    expect(host.textContent).not.toContain('completed without a new insight');
  });

  it('clears all report state across identities and ignores delayed old list results', async () => {
    let resolveOld!: (insights: Insight[]) => void;
    fixture.user = { username: 'alice', user_id: 'alice', tenant_id: 'one' };
    fixture.list.mockReturnValueOnce(new Promise<Insight[]>(done => { resolveOld = done; }));
    await mount(createElement(InsightsPanel), '/insights');
    fixture.user = { username: 'alice', user_id: 'alice', tenant_id: 'two' };
    fixture.list.mockResolvedValueOnce([items[2]]);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(InsightsPanel))));
    expect(host.textContent).toContain('W39 summary.');
    await act(async () => resolveOld([items[0]]));
    expect(host.textContent).not.toContain('New W40 summary.');
    await click('Ask Haris about this');
    expect(fixture.prefill).toHaveBeenCalledWith(expect.objectContaining({ insightId: 'w39-v1', reportVersion: 1 }), 'password:two:alice');
    fixture.user = null;
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(InsightsPanel))));
    expect(host.textContent).not.toContain('W39 summary.');
  });

  it('clears old run notices and polling and ignores its delayed status after user switch', async () => {
    let resolveStatus!: (status: JobRunStatus) => void;
    fixture.list.mockResolvedValueOnce([items[0]]);
    fixture.run.mockResolvedValueOnce({ run_id: 'alice-run', status: 'queued', stage: 'queued', correlation_id: 'alice-correlation' });
    fixture.status.mockReturnValueOnce(new Promise<JobRunStatus>(done => { resolveStatus = done; }));
    const timers = vi.spyOn(window, 'setTimeout');
    const clear = vi.spyOn(window, 'clearTimeout');
    await mount(createElement(InsightsPanel), '/insights');
    await click('Run weekly digest');
    expect(host.textContent).toContain('Weekly digest queued');
    const timerIndex = timers.mock.calls.findIndex(call => call[1] === 2000);
    expect(timerIndex).toBeGreaterThanOrEqual(0);
    fixture.user = { username: 'bob' };
    fixture.list.mockResolvedValueOnce([items[2]]);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(InsightsPanel))));
    expect(clear).toHaveBeenCalledWith(timers.mock.results[timerIndex].value);
    expect(host.textContent).not.toContain('alice-run');
    expect(host.textContent).not.toContain('Weekly digest queued');
    expect(host.textContent).not.toContain('New W40 summary.');
    await act(async () => resolveStatus({ run_id: 'alice-run', job_name: 'weekly-digest', period: 'old', executor: '', status: 'completed', stage: 'done', attempt: 1, max_attempts: 1, created_at: '', updated_at: '', correlation_id: 'old', result: { created_count: 1, message: 'alice private result' } }));
    expect(host.textContent).not.toContain('alice private result');
    expect(fixture.list).toHaveBeenCalledTimes(2);
    expect(fixture.status).toHaveBeenCalledTimes(1);
    expect([...host.querySelectorAll('button')].find(button => button.textContent === 'Run weekly digest')?.disabled).toBe(false);
  });

  it('does not read an old dispatched run after auth-mode switch and clears expired content', async () => {
    let resolveDispatch!: (dispatch: { run_id: string; status: string; stage: string; correlation_id: string }) => void;
    fixture.list.mockResolvedValueOnce([items[0]]);
    fixture.run.mockReturnValueOnce(new Promise(done => { resolveDispatch = done; }));
    await mount(createElement(InsightsPanel), '/insights');
    await click('Run weekly digest');
    fixture.entra = true;
    fixture.list.mockResolvedValueOnce([items[2]]);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(InsightsPanel))));
    await act(async () => resolveDispatch({ run_id: 'old-run', status: 'queued', stage: 'queued', correlation_id: 'old' }));
    expect(fixture.status).not.toHaveBeenCalled();
    expect(host.textContent).not.toContain('New W40 summary.');
    fixture.expired = true;
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(InsightsPanel))));
    expect(host.textContent).toBe('');
  });

  it('aborts old exact report and ignores late response on mounted owner switch', async () => {
    let resolveExact!: (insight: Insight) => void;
    fixture.get.mockReturnValueOnce(new Promise<Insight>(done => { resolveExact = done; }));
    await mount(createElement(InsightsPanel), '/insights?insightId=w40-v1&reportVersion=1');
    const signal = fixture.get.mock.calls.at(-1)![2] as AbortSignal;
    fixture.user = { username: 'bob' };
    fixture.get.mockRejectedValueOnce(new Error('not found'));
    await act(async () => root.render(createElement(MemoryRouter, { initialEntries: ['/insights?insightId=w40-v1&reportVersion=1'] }, createElement(InsightsPanel))));
    expect(signal.aborted).toBe(true);
    await act(async () => resolveExact(items[1]));
    expect(host.textContent).not.toContain('Old W40 summary.');
    expect(host.querySelector('[role="alert"]')?.textContent).toContain('could not be opened');
  });

  it('Discuss fills actual composer, pins exact identity, does not send, and rapid submit creates one stream', async () => {
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(ChatWindow));
    await click('Discuss');
    expect(host.querySelector('textarea')?.value).toContain('version 2');
    expect(host.textContent).toContain('Weekly digest · Version 2');
    expect(fixture.streams).not.toHaveBeenCalled();
    await act(async () => {
      const send = host.querySelector<HTMLButtonElement>('[aria-label="Send message"]')!;
      send.click();
      send.click();
    });
    expect(fixture.streams).toHaveBeenCalledTimes(1);
    expect(fixture.streams.mock.calls[0][0]).toContain('&insightId=w40-v2&reportVersion=2');
  });

  it('View navigates with persisted id/version and marks only current user seen', async () => {
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement('div', null,
      createElement(WeeklyDigestReady, { owner: 'password:fixture-user', onDiscuss: vi.fn() }), createElement(Location)));
    await click('View');
    expect(host.querySelector('output')?.textContent).toBe('?insightId=w40-v2&reportVersion=2');
    expect(localStorage.getItem('haris.digest.seen.password%3Afixture-user')).toBe('w40-v2:2');
  });

  it('opens exact old version absent from list, expanded and focused', async () => {
    fixture.get.mockResolvedValue(items[1]);
    fixture.list.mockResolvedValue([items[0]]);
    await mount(createElement(InsightsPanel), '/insights?insightId=w40-v1&reportVersion=1');
    expect(fixture.get).toHaveBeenCalledWith('w40-v1', 1, expect.any(AbortSignal));
    expect(host.querySelector<HTMLDetailsElement>('details.insight-card')?.open).toBe(true);
    expect(document.activeElement?.textContent).toContain('Version 1');
    expect(host.textContent).toContain('Old W40 summary.');
    expect(host.querySelectorAll('[aria-label="Filter insights"]')).toHaveLength(1);
    expect(host.querySelectorAll('details.insight-card')).toHaveLength(2);
  });

  it('does not substitute list latest on missing, conflict or storage failure', async () => {
    for (const status of [404, 409, 503]) {
      fixture.get.mockRejectedValueOnce({ response: { status } });
      fixture.list.mockResolvedValue([items[0]]);
      await mount(createElement(InsightsPanel), '/insights?insightId=missing&reportVersion=1');
      expect(host.querySelector('[role="alert"]')?.textContent).toContain('could not be opened');
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('aborts old identity fetch, ignores late response, and tolerates null/error', async () => {
    let resolve!: (insight: Insight) => void;
    fixture.latest.mockReturnValueOnce(new Promise<Insight>(done => { resolve = done; }));
    await mount(createElement(WeeklyDigestReady, { owner: 'alice', onDiscuss: vi.fn() }));
    const signal = fixture.latest.mock.calls.at(-1)![0] as AbortSignal;
    fixture.latest.mockResolvedValueOnce(null);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(WeeklyDigestReady, { owner: 'bob', onDiscuss: vi.fn() }))));
    expect(signal.aborted).toBe(true);
    await act(async () => resolve(items[0]));
    expect(host.querySelector('section')).toBeNull();
    fixture.latest.mockRejectedValueOnce(new Error('Storage unavailable'));
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(WeeklyDigestReady, { owner: 'carol', onDiscuss: vi.fn() }))));
    expect(host.querySelector('section')).toBeNull();
  });

  it('clears pinned composer when identity changes', async () => {
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(ChatWindow));
    await click('Discuss');
    fixture.user = null;
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    expect(host.querySelector('textarea')?.value).toBe('');
    expect(host.querySelector('[aria-label="Pinned report"]')).toBeNull();
  });

  it('separates chat session and pinned state across tenants for the same user', async () => {
    fixture.user = { username: 'alice', user_id: 'alice', tenant_id: 'tenant-one' };
    fixture.latest.mockResolvedValue(items[0]);
    await mount(createElement(ChatWindow));
    const firstSession = localStorage.getItem('sessionId');
    await click('Discuss');
    expect(host.querySelector('textarea')?.value).toContain('version 2');
    fixture.user = { username: 'alice', user_id: 'alice', tenant_id: 'tenant-two' };
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ChatWindow))));
    expect(localStorage.getItem('sessionId')).not.toBe(firstSession);
    expect(host.querySelector('textarea')?.value).toBe('');
    expect(host.querySelector('[aria-label="Pinned report"]')).toBeNull();
  });
});

const browserModule = process.env.HARIS_TEST_BROWSER_MODULE;
describe.skipIf(!browserModule)('local fixture browser smoke', () => {
  it.each([
    { name: 'desktop-light', width: 1440, height: 900, colorScheme: 'light' },
    { name: 'desktop-dark', width: 1440, height: 900, colorScheme: 'dark' },
    { name: 'mobile-light', width: 390, height: 844, colorScheme: 'light' },
    { name: 'mobile-dark', width: 390, height: 844, colorScheme: 'dark' },
  ] as const)('checks actual chat/Insights routes at $name', async ({ name, width, height, colorScheme }) => {
    const { chromium } = await import(/* @vite-ignore */ browserModule!);
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    try {
      const page = await browser.newPage({ viewport: { width, height }, colorScheme, locale: 'en-US' });
      await page.addInitScript(() => {
        localStorage.setItem('haris_tour_seen', 'true');
        for (const [key, value] of [
          ['haris.chatSession.password%3Adefault%3Afixture-user', 'fixture-existing-session'],
          ['haris.chatSession.password%3Adefault%3Afixture-bob', 'bob-private-session'],
        ]) {
          if (!localStorage.getItem(key)) localStorage.setItem(key, value);
        }
      });
      const errors: string[] = [];
      page.on('pageerror', (error: Error) => errors.push(error.message));
      let sends = 0;
      let opened = false;
      let activeUser = 'fixture-user';
      let authenticated = true;
      const requests: URL[] = [];
      const writes: string[] = [];
      const jobWrites: string[] = [];
      const saved = { ...items[0], details: { ...items[0].details, sections: {
        header: { status: 'available', data: { current_spend: 1234, previous_spend: 1500, currency: 'USD', delta: -266, delta_percent: -17.7 } },
      } } };
      await page.route('**/*', async (route: {
        request(): { url(): string; method(): string };
        fulfill(options: { status?: number; contentType?: string; body: string }): Promise<void>;
        continue(): Promise<void>;
        abort(): Promise<void>;
      }) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/env-config.js') {
          await route.fulfill({ contentType: 'application/javascript', body: 'window._env_={VITE_AUTH_MODE:"both",VITE_ENTRA_SPA_CLIENT_ID:"00000000-0000-0000-0000-000000000001",VITE_ENTRA_TENANT_ID:"00000000-0000-0000-0000-000000000002"};' });
          return;
        }
        if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
          if (route.request().method() !== 'GET') {
            if (url.pathname.startsWith('/api/jobs/')) jobWrites.push(url.pathname);
            else writes.push(url.pathname);
          }
          let data: unknown = {};
          if (url.pathname === '/api/auth/logout') { authenticated = false; data = { success: true }; }
          else if (url.pathname === '/api/auth/login') { authenticated = true; activeUser = 'fixture-bob'; data = { success: true }; }
          else if (url.pathname === '/api/auth/check') data = { authenticated, user: authenticated ? { username: activeUser } : null };
          else if (url.pathname === '/api/auth/me') data = { username: activeUser };
          else if (url.pathname === '/api/auth/capabilities') data = { features: { action_center: true, weekly_insights: true, savings_ledger: true } };
          else if (url.pathname === '/api/insights/latest-weekly-digest') data = { digest: activeUser === 'fixture-user' ? saved : items[2] };
          else if (url.pathname === '/api/insights/w40-v2') {
            opened = url.searchParams.get('reportVersion') === '2';
            data = { insight: saved };
          } else if (url.pathname === '/api/insights/w39-v1') data = { insight: items[2] };
          else if (url.pathname === '/api/insights') data = { insights: activeUser === 'fixture-user' ? [items[1]] : [items[2]] };
          else if (url.pathname === '/api/jobs/weekly-digest/run') data = { run_id: 'browser-completed-run', status: 'queued', stage: 'queued', correlation_id: 'browser-correlation' };
          else if (url.pathname === '/api/jobs/runs/browser-completed-run') data = {
            run_id: 'browser-completed-run', job_name: 'weekly-digest', period: '2026-W42', executor: 'aca',
            status: 'completed', stage: 'done', attempt: 1, max_attempts: 3,
            created_at: '2026-10-12T10:00:00Z', updated_at: '2026-10-12T10:05:00Z', correlation_id: 'browser-correlation',
            result: { created_count: 1, message: 'Digest persisted.' }, error: null,
          };
          else if (url.pathname === '/api/ask-stream') {
            sends++;
            requests.push(url);
            await route.fulfill({ contentType: 'text/event-stream', body: 'data: [DONE]\n\n' });
            return;
          } else if (url.pathname === '/api/config' || url.pathname === '/health') data = { demo_mode: false };
          await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
          return;
        }
        if (url.origin !== new URL(process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191').origin) { await route.abort(); return; }
        await route.continue();
      });
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191'}/chat`, { waitUntil: 'domcontentloaded', timeout: 90_000 });
      const strip = page.getByRole('region', { name: 'Saved weekly digest' });
      await strip.waitFor();
      expect(await page.locator('html').getAttribute('data-theme')).toBe(colorScheme);
      expect(await strip.textContent()).toMatch(/Lower spend \(-17[.,]7%\)/);
      expect(await strip.textContent()).toContain('Weekly digest ready');
      await page.getByRole('button', { name: 'What are my top 5 costly services over the last 30 days?', exact: true }).click();
      expect(await page.locator('textarea').inputValue()).toBe('What are my top 5 costly services over the last 30 days?');
      expect(sends).toBe(0);
      await page.getByRole('button', { name: 'More Cost Overview prompts', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Which resource groups cost the most this month?', exact: true }).click();
      expect(await page.locator('textarea').inputValue()).toBe('Which resource groups cost the most this month?');
      expect(sends).toBe(0);
      await page.locator('textarea').fill('');
      const contained = await strip.evaluate((element: HTMLElement) => {
        const bounds = element.getBoundingClientRect();
        return bounds.top >= 0 && bounds.bottom <= innerHeight &&
          element.scrollWidth <= element.clientWidth &&
          [...element.querySelectorAll('strong, span, button')].every(child => {
            const rect = child.getBoundingClientRect();
            return rect.left >= bounds.left && rect.right <= bounds.right &&
              rect.top >= bounds.top && rect.bottom <= bounds.bottom;
          });
      });
      if (!contained) {
        console.error('Digest containment failure', name, await strip.evaluate((element: HTMLElement) => {
          const geometry = (node: Element) => {
            const rect = node.getBoundingClientRect();
            const style = getComputedStyle(node);
            return {
              tag: node.tagName, className: node.className, text: node.textContent,
              x: rect.x, y: rect.y, width: rect.width, height: rect.height,
              right: rect.right, bottom: rect.bottom,
              clientWidth: node.clientWidth, scrollWidth: node.scrollWidth,
              display: style.display, flexDirection: style.flexDirection,
              minWidth: style.minWidth, overflow: style.overflow,
            };
          };
          return { strip: geometry(element), parent: geometry(element.parentElement!),
            children: [...element.querySelectorAll('div, strong, span, button')].map(geometry) };
        }));
        await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-digest-failure-${name}.png`, fullPage: true });
      }
      expect(contained).toBe(true);
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-digest-welcome-${name}.png`, fullPage: true });
      await page.waitForTimeout(250);
      expect(await page.locator('#chat-container').evaluate((element: HTMLElement) => element.scrollTop)).toBe(0);
      await strip.getByRole('button', { name: 'Discuss', exact: true }).focus();
      await page.keyboard.press('Enter');
      expect(await page.locator('textarea').inputValue()).toContain('version 2');
      expect(sends).toBe(0);
      expect(await page.locator('[aria-label="Pinned report"]').count()).toBe(1);
      const bounds = await strip.boundingBox();
      expect(bounds!.x).toBeGreaterThanOrEqual(0);
      expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(width);
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-digest-${name}.png`, fullPage: true });
      await page.getByRole('button', { name: 'Send message', exact: true }).click();
      await vi.waitFor(() => expect(sends).toBe(1));
      expect(requests[0].searchParams.get('sessionId')).toBe('fixture-existing-session');
      expect(requests[0].searchParams.get('insightId')).toBe('w40-v2');
      expect(requests[0].searchParams.get('reportVersion')).toBe('2');
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191'}/chat`, { waitUntil: 'domcontentloaded' });
      await strip.waitFor();
      await strip.getByRole('button', { name: 'View', exact: true }).click();
      await page.waitForURL('**/insights?insightId=w40-v2&reportVersion=2');
      await page.locator('details.insight-card[open]').first().waitFor();
      expect(opened).toBe(true);
      expect(await page.locator('details.insight-card summary').first().evaluate((element: HTMLElement) => element === document.activeElement)).toBe(true);
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-digest-view-${name}.png`, fullPage: true });
      expect(await page.locator('details.insight-card').first().textContent()).toContain('New W40 summary.');
      await page.getByRole('button', { name: 'Ask Haris about this' }).first().click();
      await page.waitForURL('**/chat');
      expect(await page.locator('textarea').inputValue()).toContain('version 2');
      expect(await page.locator('[aria-label="Pinned report"]').count()).toBe(1);
      expect(sends).toBe(1);
      await page.getByRole('button', { name: 'Send message', exact: true }).click();
      await page.waitForFunction(() => !document.querySelector('textarea')?.value);
      await vi.waitFor(() => expect(sends).toBe(2));
      const insightSession = requests[1].searchParams.get('sessionId');
      expect(insightSession).toBeTruthy();
      expect(insightSession).not.toBe(requests[0].searchParams.get('sessionId'));
      expect(requests[1].searchParams.get('insightId')).toBe('w40-v2');
      expect(requests[1].searchParams.get('reportVersion')).toBe('2');
      expect(await page.evaluate(() => localStorage.getItem('haris.chatSession.password%3Adefault%3Afixture-bob'))).toBe('bob-private-session');
      await page.locator('button[data-tour="new-chat-btn"]').click();
      await page.waitForURL('**/chat');
      await page.getByRole('region', { name: 'Saved weekly digest' }).waitFor();
      expect(await page.locator('textarea').inputValue()).toBe('');
      expect(await page.locator('[aria-label="Pinned report"]').count()).toBe(0);
      expect(sends).toBe(2);
      await page.locator('textarea').fill('Discuss my latest weekly digest');
      await page.getByRole('button', { name: 'Send message', exact: true }).click();
      await page.waitForFunction(() => !document.querySelector('textarea')?.value);
      await vi.waitFor(() => expect(sends).toBe(3));
      const newChatSession = requests[2].searchParams.get('sessionId');
      expect(newChatSession).toBeTruthy();
      expect(newChatSession).not.toBe(insightSession);
      expect(newChatSession).not.toBe('fixture-existing-session');
      expect(requests[2].searchParams.get('prompt')).toBe('Discuss my latest weekly digest');
      expect(requests[2].searchParams.has('insightId')).toBe(false);
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191'}/insights`, { waitUntil: 'domcontentloaded' });
      await page.getByText('New W40 summary.', { exact: true }).first().waitFor({ state: 'attached' });
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191'}/chat`, { waitUntil: 'domcontentloaded' });
      await strip.waitFor();
      await page.goBack();
      await page.getByText('New W40 summary.', { exact: true }).first().waitFor({ state: 'attached' });
      await page.goForward();
      await strip.waitFor();
      await page.reload();
      await strip.waitFor();
      await strip.getByRole('button', { name: 'Discuss', exact: true }).click();
      expect(sends).toBe(3);
      expect(await page.evaluate(() => localStorage.getItem('haris.chatSession.password%3Adefault%3Afixture-user'))).toBe(newChatSession);
      await page.getByRole('button', { name: 'Send message', exact: true }).click();
      await vi.waitFor(() => expect(sends).toBe(4));
      expect(requests[3].searchParams.get('sessionId')).toBe(newChatSession);
      expect(requests[3].searchParams.get('insightId')).toBe('w40-v2');
      expect(requests[3].searchParams.get('reportVersion')).toBe('2');
      expect(await page.evaluate(() => localStorage.getItem('haris.chatSession.password%3Adefault%3Afixture-bob'))).toBe('bob-private-session');
      expect(writes).toEqual([]);
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5191'}/insights`, { waitUntil: 'domcontentloaded' });
      await page.getByText('New W40 summary.', { exact: true }).first().waitFor({ state: 'attached' });
      await page.getByRole('button', { name: 'Run weekly digest', exact: true }).click();
      await page.getByText('Weekly digest completed: Digest persisted.', { exact: true }).waitFor();
      const runDetails = page.locator('.digest-status__details');
      await runDetails.locator('summary').click();
      const statusBounds = await page.locator('.digest-status').boundingBox();
      const detailsBounds = await runDetails.boundingBox();
      const controlsBounds = await page.locator('.insights-list__controls').boundingBox();
      expect(detailsBounds!.y).toBeGreaterThanOrEqual(statusBounds!.y + statusBounds!.height - 1);
      expect(controlsBounds!.y).toBeGreaterThanOrEqual(detailsBounds!.y + detailsBounds!.height - 1);
      expect(jobWrites).toEqual(['/api/jobs/weekly-digest/run']);
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-insights-run-details-${name}.png`, fullPage: true });
      await page.getByRole('button', { name: 'User menu', exact: true }).click();
      await page.getByRole('menuitem', { name: 'Sign out', exact: true }).click();
      await page.getByRole('heading', { name: 'Sign in to Haris', exact: true }).waitFor();
      expect(await page.getByRole('button', { name: 'Sign in with Microsoft', exact: true }).isVisible()).toBe(true);
      await page.getByLabel('Username', { exact: true }).fill('fixture-bob');
      await page.getByLabel('Password', { exact: true }).fill('fixture-only-not-a-secret');
      await page.getByRole('button', { name: 'Show password', exact: true }).click();
      expect(await page.getByLabel('Password', { exact: true }).getAttribute('type')).toBe('text');
      await page.getByRole('button', { name: 'Hide password', exact: true }).click();
      expect(await page.getByLabel('Password', { exact: true }).getAttribute('type')).toBe('password');
      expect(await page.getByLabel('Password', { exact: true }).inputValue()).toBe('fixture-only-not-a-secret');
      await page.getByLabel('Password', { exact: true }).fill('');
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-login-refresh-${name}.png`, fullPage: true });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      const loginContained = await page.locator('.login-card').evaluate((element: HTMLElement) => {
        const bounds = element.getBoundingClientRect();
        return [...element.querySelectorAll('input, button, h2')].every(child => {
          const rect = child.getBoundingClientRect();
          return rect.left >= bounds.left && rect.right <= bounds.right;
        });
      });
      expect(loginContained).toBe(true);
      await page.getByLabel('Password', { exact: true }).fill('fixture-only-not-a-secret');
      await page.getByRole('button', { name: 'Sign in', exact: true }).click();
      await page.getByText('W39 summary.', { exact: true }).first().waitFor({ state: 'attached' });
      expect(await page.locator('body').textContent()).not.toContain('Old W40 summary.');
      expect(await page.locator('body').textContent()).not.toContain('New W40 summary.');
      await page.getByRole('button', { name: 'Expand all', exact: true }).click();
      await page.getByRole('button', { name: 'Ask Haris about this', exact: true }).click();
      await page.waitForURL('**/chat');
      expect(await page.locator('textarea').inputValue()).toContain('version 1');
      expect(sends).toBe(4);
      expect(await page.locator('[aria-label="Pinned report"]').textContent()).toContain('Version 1');
      await page.screenshot({ path: `${process.env.TEMP ?? '.'}/haris-digest-auth-switch-${name}.png`, fullPage: true });
      await page.getByRole('button', { name: 'Send message', exact: true }).click();
      await vi.waitFor(() => expect(sends).toBe(5));
      expect(requests[4].searchParams.get('sessionId')).toBeTruthy();
      expect(requests[4].searchParams.get('sessionId')).not.toBe('bob-private-session');
      expect(requests[4].searchParams.get('sessionId')).not.toBe(newChatSession);
      expect(requests[4].searchParams.get('insightId')).toBe('w39-v1');
      expect(requests[4].searchParams.get('reportVersion')).toBe('1');
      expect(await page.evaluate(() => localStorage.getItem('haris.chatSession.password%3Adefault%3Afixture-user'))).toBe(newChatSession);
      expect(writes).toEqual(['/api/auth/logout', '/api/auth/login']);
      expect(errors).toEqual([]);
    } finally { await browser.close(); }
  }, 120_000);
});
