import { JSDOM } from 'jsdom';
import { act, createElement, Fragment } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter, useLocation } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

const fixture = vi.hoisted(() => ({ overview: vi.fn(), repository: vi.fn(), backendUrl: '' }));
vi.mock('../config/env', () => ({ default: { get BACKEND_URL() { return fixture.backendUrl; } } }));
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: { username: 'fixture-owner', user_id: 'fixture-owner', tenant_id: 'fixture-tenant' }, signedInWithEntra: true }),
}));
vi.mock('../api/harisApi', () => ({ BASE_URL: 'http://localhost' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/harnessApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/harnessApi')>(),
  preflightApi: { overview: fixture.overview, repository: fixture.repository },
}));
// Fluent's drawer motion cannot run in this JSDOM setup; render its slots as plain elements.
vi.mock('@fluentui/react-components', async importOriginal => {
  const original = await importOriginal<typeof import('@fluentui/react-components')>();
  type SlotProps = { children?: React.ReactNode; className?: string; action?: React.ReactNode };
  return {
    ...original,
    OverlayDrawer: ({ open, children }: { open: boolean; children?: React.ReactNode }) =>
      open ? createElement('div', { role: 'dialog' }, children) : null,
    DrawerHeader: ({ children }: SlotProps) => createElement('header', null, children),
    DrawerHeaderTitle: ({ children, action }: SlotProps) => createElement('h2', null, children, action),
    DrawerBody: ({ children, className }: SlotProps) => createElement('div', { className }, children),
  };
});
import PreflightPanel from './PreflightPanel';
import { consumeChatPrefill, EndpointUnavailableError, normalizePreflightOverview, normalizePreflightRepository } from '../api/harnessApi';

const hoursAgo = (hours: number) => new Date(Date.now() - hours * 3_600_000).toISOString();

const overview = normalizePreflightOverview({
  totals: { repositories: 2, potential: 1250.5, auto: 900, monthly: 4800, open_reviews: 3, realized_saving: 611.2,
    accuracy: { verified: 2, median_error_percent: 6, enabled: true, awaiting: 0 } },
  repositories: [
    { repo: 'contoso/platform', currency: 'USD', scanned_at: hoursAgo(2), potential: 1000, auto: 800, findings: 7, monthly: 3000,
      open_reviews: 2, fix_prs: { open: 1, merged: 2 } },
    { repo: 'contoso/data', currency: 'USD', scanned_at: hoursAgo(50), potential: 250.5, auto: 100, findings: 2, monthly: 1800,
      open_reviews: 1, fix_prs: { open: 0, merged: 0 } },
  ],
  reviews: [
    { repo: 'contoso/platform', number: 26, title: 'Scale container apps to zero', url: 'https://github.com/contoso/platform/pull/26',
      status: 'ok', environments: [{ name: 'dev', base: 900, head: 250, delta: -650.43, status: 'ok', reasons: [] }],
      merged: false, fix_rule: 'scale-to-zero-nonprod', received_at: hoursAgo(1), currency: 'USD' },
    { repo: 'contoso/data', number: 12, title: 'Add premium Redis', url: 'https://github.com/contoso/data/pull/12',
      status: 'over_budget', environments: [{ name: 'prod', base: 1000, head: 1400, delta: 400, status: 'over_budget', reasons: ['Budget exceeded'] }],
      merged: false, fix_rule: null, received_at: hoursAgo(3), currency: 'USD' },
    { repo: 'contoso/data', number: 13, title: 'Bigger SQL tier', status: 'review', environments: [], merged: false, currency: 'USD' },
  ],
  verifications: [],
});

const detail = normalizePreflightRepository({
  repo: 'contoso/platform',
  scan: { repo: 'contoso/platform', currency: 'USD', findings: [
    { rule: 'scale-to-zero-nonprod', title: 'Scale non-production apps to zero', environment: 'dev', resource: 'ca-api-dev',
      fix: 'auto', saving: 216.81, tradeoff: 'First request after idle is slower.' },
    { rule: 'scale-to-zero-nonprod', title: 'Scale non-production apps to zero', environment: 'test', resource: 'ca-web-test',
      fix: 'auto', saving: 100 },
    { rule: 'log-retention', title: 'Shorten Log Analytics retention', environment: 'prod', resource: 'log-prod',
      fix: 'manual', saving: 80, reason: 'Retention is set by a shared module.', file: 'infra/main.bicep', line: 42 },
    { rule: 'reserved-capacity', title: 'Consider reservations', environment: 'prod', resource: 'sql-prod', fix: 'advisory', saving: 50 },
  ] },
  reviews: [{ repo: 'contoso/platform', number: 26, title: 'Scale container apps to zero', url: 'https://github.com/contoso/platform/pull/26',
    status: 'review', environments: [{ name: 'dev', delta: -650.43 }], merged: true, fix_rule: 'scale-to-zero-nonprod', currency: 'USD',
    changes: [{ environment: 'dev', address: 'module.app', action: 'update', delta: -650.43 }] }],
  verifications: [{ number: 26, kind: 'fix', status: 'verified', estimated_monthly_delta: -650.43, billed_monthly_delta: -611.2,
    error_percent: 6, realized_monthly_saving: 611.2, resources: [], notes: [] }],
});

function LocationProbe() {
  const location = useLocation();
  return createElement('output', { 'data-route': true }, location.pathname + location.search);
}

let cleanup: (() => Promise<void>) | null = null;

async function mountPanel(initialEntry = '/preflight') {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'https://haris.contoso.com/preflight' });
  for (const name of ['window', 'document', 'HTMLElement', 'Event', 'KeyboardEvent', 'MouseEvent', 'Node', 'localStorage', 'sessionStorage']) {
    Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
  }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true, getComputedStyle: dom.window.getComputedStyle.bind(dom.window),
    requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout });
  window.matchMedia = vi.fn().mockReturnValue({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(createElement(MemoryRouter, { initialEntries: [initialEntry] }, createElement(Fragment, null, createElement(PreflightPanel), createElement(LocationProbe)))));
  cleanup = async () => { await act(async () => root.unmount()); host.remove(); };
  return host;
}

afterEach(async () => {
  await cleanup?.();
  cleanup = null;
  vi.restoreAllMocks();
});

describe('Preflight panel', () => {
  it('opens a shareable walkthrough without GitHub access and closes it without changing reports', async () => {
    fixture.overview.mockReset().mockResolvedValue(overview);
    const host = await mountPanel();
    const link = host.querySelector<HTMLAnchorElement>('.preflight-walkthrough-link')!;
    expect(link.getAttribute('href')).toBe('/preflight?guide=preflight');
    await act(async () => link.dispatchEvent(new MouseEvent('click', { bubbles: true, button: 0 })));
    const drawer = document.querySelector('.preflight-walkthrough')!;
    expect(drawer).not.toBeNull();
    expect(drawer.textContent).toContain('Unknown prices are not zero');
    expect(drawer.textContent).toContain('Leave cost-review in place');
    expect(drawer.textContent).toContain('A PR merge alone does not prove deployment or savings');
    expect(drawer.textContent).toContain('HARIS_URL');
    const close = document.querySelector<HTMLButtonElement>('button[aria-label="Close walkthrough"]')!;
    await act(async () => close.click());
    expect(document.querySelector('.preflight-walkthrough')).toBeNull();
    expect(fixture.overview).toHaveBeenCalledTimes(1);
    expect(host.querySelectorAll('.preflight-repos tbody tr')).toHaveLength(2);
  });

  it('opens a directly linked walkthrough even when the backend is unavailable', async () => {
    fixture.overview.mockReset().mockRejectedValue(new EndpointUnavailableError('/api/preflight/overview'));
    await mountPanel('/preflight?guide=preflight');
    expect(document.querySelector('.preflight-walkthrough')?.textContent).toContain('1. Connect a repository');
  });

  it('filters pending decisions without including within-policy or merged reviews', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, reviews: [
      ...overview.reviews,
      { ...overview.reviews[1], number: 30, title: 'Already merged decision', merged: true },
    ] });
    const host = await mountPanel();
    const filter = [...host.querySelectorAll('button')].find(button => button.textContent === 'Needs decision (2)')!;
    await act(async () => filter.click());
    const cards = [...host.querySelectorAll('.preflight-review-card')];
    expect(cards).toHaveLength(2);
    expect(cards.map(card => card.querySelector('.preflight-chip')?.textContent)).toEqual(['Over budget', 'Needs review']);
    expect(filter.getAttribute('aria-pressed')).toBe('true');
    const all = [...host.querySelectorAll('button')].find(button => button.textContent === 'All reviews')!;
    await act(async () => all.click());
    expect(host.querySelectorAll('.preflight-review-card')).toHaveLength(4);
  });

  it('does not imply all GitHub PRs are approved when no received review needs a decision', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, reviews: [overview.reviews[0]] });
    const host = await mountPanel();
    const filter = [...host.querySelectorAll('button')].find(button => button.textContent === 'Needs decision (0)')!;
    await act(async () => filter.click());
    expect(host.textContent).toContain('No pending decisions in received reviews');
    expect(host.textContent).toContain('Haris only shows reports it has received');
    expect(host.querySelector('.preflight-review-card')).toBeNull();
  });

  it('renders the summary tiles, repositories and recent reviews from the overview', async () => {
    fixture.overview.mockReset().mockResolvedValue(overview);
    const host = await mountPanel();
    expect(host.querySelector('h1')?.textContent).toBe('Preflight');
    expect(host.textContent).toContain('Cost reviews and scans from your repositories');

    const tiles = [...host.querySelectorAll('.preflight-summary-band .panel-stat')].map(tile => tile.textContent ?? '');
    expect(tiles).toHaveLength(5);
    expect(tiles[0]).toContain('Potential savings/mo');
    expect(tiles[0]).toContain('$1,251');
    expect(tiles[0]).toContain('$900 auto-fixable');
    expect(tiles[1]).toContain('$4,800');
    expect(tiles[2]).toContain('Open cost decisions');
    expect(tiles[2]).toContain('3');
    expect(tiles[3]).toContain('$611');
    expect(tiles[4]).toContain('6.0%');

    const rows = [...host.querySelectorAll('.preflight-repos tbody tr')];
    expect(rows.map(row => row.querySelector('.preflight-repo-name')?.textContent)).toEqual(['contoso/platform', 'contoso/data']);
    expect(rows[0].textContent).toContain('contoso · USD');
    expect(rows[0].textContent).toContain('$3,000');
    expect(rows[0].textContent).toContain('1/2');
    expect(rows[0].textContent).toContain('2 hours ago');

    const chips = [...host.querySelectorAll('.ledger-result-list .preflight-chip')].map(chip => chip.textContent);
    expect(chips).toEqual(['Within policy', 'Over budget', 'Needs review']);
    expect(host.querySelectorAll('.ledger-result-list .preflight-fix-pr')).toHaveLength(1);
    expect(host.querySelector<HTMLAnchorElement>('a[href="https://github.com/contoso/platform/pull/26"]')?.textContent).toBe('View PR');
  });

  it('never renders a non-https review link', async () => {
    const reviews = overview.reviews.map((review, index) => ({ ...review, url: index === 0 ? 'javascript:alert(1)' : 'http://github.com/a/b' }));
    fixture.overview.mockReset().mockResolvedValue({ ...overview, reviews });
    const host = await mountPanel();
    expect(host.querySelectorAll('.ledger-result-list .preflight-review-card')).toHaveLength(3);
    expect([...host.querySelectorAll('a')].filter(link => /^(javascript|http):/i.test(link.getAttribute('href') ?? ''))).toEqual([]);
    expect([...host.querySelectorAll('a')].filter(link => link.textContent === 'View PR')).toEqual([]);
  });

  it('shows "Collecting" accuracy before any verification', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, totals: { ...overview.totals, accuracy: { verified: 0, median_error_percent: null, enabled: true, awaiting: 0 } } });
    const host = await mountPanel();
    const card = host.querySelectorAll('.preflight-summary-band .panel-stat')[4].textContent;
    expect(card).toContain('Collecting');
    expect(card).toContain('Starts about 3 weeks after a reviewed change merges');
  });

  it('explains why accuracy is missing when verification is off or waiting for billing', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, totals: { ...overview.totals, accuracy: { verified: 0, median_error_percent: null, enabled: false, awaiting: 0 } } });
    let host = await mountPanel();
    let card = host.querySelectorAll('.preflight-summary-band .panel-stat')[4].textContent;
    expect(card).toContain('Off');
    expect(card).toContain('PREFLIGHT_VERIFY_ENABLED');
    fixture.overview.mockReset().mockResolvedValue({ ...overview, totals: { ...overview.totals, accuracy: { verified: 0, median_error_percent: null, enabled: true, awaiting: 2 } } });
    host = await mountPanel();
    card = host.querySelectorAll('.preflight-summary-band .panel-stat')[4].textContent;
    expect(card).toContain('2 merged changes waiting for billed cost');
  });

  it('explains how to connect a repository when nothing has reported yet', async () => {
    fixture.overview.mockReset().mockResolvedValue(normalizePreflightOverview({ totals: {}, repositories: [], reviews: [], verifications: [] }));
    const host = await mountPanel();
    expect(host.textContent).toContain('Connect a repository');
    expect(host.textContent).toContain('PREFLIGHT_ALLOWED_REPOS');
    const yaml = host.querySelector('.preflight-snippet pre')?.textContent ?? '';
    expect(yaml).toContain('id-token: write');
    expect(yaml).toContain('uses: jamelachahbar/haris-preflight@v1');
    expect(yaml).toContain('haris-url: https://haris.contoso.com');
    expect(host.querySelector('.preflight-summary-band')).toBeNull();
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText } });
    const copy = [...host.querySelectorAll('button')].find(button => button.textContent === 'Copy')!;
    await act(async () => copy.click());
    expect(writeText).toHaveBeenCalledWith(yaml);
  });

  it('points haris-url at the API backend, not the UI host, when one is configured', async () => {
    fixture.overview.mockReset().mockResolvedValue(normalizePreflightOverview({ totals: {}, repositories: [], reviews: [], verifications: [] }));
    fixture.backendUrl = 'https://haris-api.contoso.com/';
    try {
      const host = await mountPanel();
      const yaml = host.querySelector('.preflight-snippet pre')?.textContent ?? '';
      expect(yaml).toContain('haris-url: https://haris-api.contoso.com');
      expect(yaml).not.toContain('haris.contoso.com');
    } finally {
      fixture.backendUrl = '';
    }
  });

  it('reports a disabled backend and errors like the other panels', async () => {
    fixture.overview.mockReset().mockRejectedValue(new EndpointUnavailableError('/api/preflight/overview'));
    let host = await mountPanel();
    expect(host.textContent).toContain("Preflight isn't enabled on this backend yet.");
    await cleanup?.();
    fixture.overview.mockReset().mockRejectedValue(new Error('Network down'));
    host = await mountPanel();
    expect(host.querySelector('.panel-error')?.textContent).toBe('Network down');
  });

  it('opens repository detail with findings grouped by rule, fix badges, reviews and verifications', async () => {
    fixture.overview.mockReset().mockResolvedValue(overview);
    fixture.repository.mockReset().mockResolvedValue(detail);
    const host = await mountPanel();
    const row = host.querySelector<HTMLTableRowElement>('.preflight-repos tbody tr')!;
    await act(async () => row.dispatchEvent(new MouseEvent('click', { bubbles: true })));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 0)); });
    expect(fixture.repository).toHaveBeenCalledWith('contoso/platform', expect.anything());

    const drawer = document.querySelector('.preflight-drawer')!;
    expect(drawer).not.toBeNull();
    const rules = [...drawer.querySelectorAll('.preflight-rule')];
    expect(rules.map(rule => rule.querySelector('strong')?.textContent)).toEqual([
      'Scale non-production apps to zero', 'Shorten Log Analytics retention', 'Consider reservations',
    ]);
    expect(rules[0].querySelectorAll('.preflight-finding')).toHaveLength(2);
    const usd = new Intl.NumberFormat(undefined, { style: 'currency', currency: 'USD', maximumFractionDigits: 0 }).format(317);
    expect(rules[0].querySelector('.preflight-rule__head .preflight-saving')?.textContent).toBe(`${usd}/mo`);
    expect([...drawer.querySelectorAll('.preflight-fix')].map(badge => badge.textContent)).toEqual(['Auto', 'Auto', 'Manual', 'Advisory']);
    expect(drawer.textContent).toContain('First request after idle is slower.');
    expect(drawer.textContent).toContain('Why manual: Retention is set by a shared module.');
    expect(drawer.textContent).toContain('infra/main.bicep:42');

    expect(drawer.querySelector('.preflight-review-card .preflight-chip')?.textContent).toBe('Needs review');
    expect(drawer.querySelector('.preflight-review-card a')?.getAttribute('href')).toBe('https://github.com/contoso/platform/pull/26');
    expect(drawer.querySelector('.jzy-delta-down')?.textContent).toContain('650.43');

    const verification = drawer.querySelector('table[aria-label="Estimate versus billed"] tbody tr')!;
    expect(verification.textContent).toContain('Verified');
    expect(verification.textContent).toContain('650.43');
    expect(verification.textContent).toContain('611.20');
    expect(verification.textContent).toContain('6.0%');
  });
});


describe('Preflight evidence and next steps', () => {
  it('distinguishes stale and missing receipts from a diagnosed connection outage', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, repositories: [{ ...overview.repositories[0], scanned_at: hoursAgo(9 * 24), last_review_at: null, pricing_coverage: { priced: 2, billable: 3 } }] });
    fixture.repository.mockReset();
    const host = await mountPanel();
    const row = host.querySelector('.preflight-repo-row')!;
    expect(row.textContent).toContain('Scan older than 8 days');
    expect(row.textContent).toContain('Review: No valid receipt');
    expect(row.textContent).toContain('2/3 priced; 1 unpriced');
    const actions = row.querySelector<HTMLAnchorElement>('a')!;
    expect(actions.href).toBe('https://github.com/contoso/platform/actions');
    await act(async () => actions.dispatchEvent(new KeyboardEvent('keydown', { bubbles: true, key: 'Enter' })));
    expect(fixture.repository).not.toHaveBeenCalled();
    expect(host.textContent).not.toContain('Connection failed');
  });

  it('never presents unknown or truncated changes as zero total but preserves a genuinely priced zero', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, reviews: [
      { ...overview.reviews[0], coverage: { changed: 3, unpriced: 1, truncated: true }, environments: [{ name: 'dev', base: 0, head: 0, delta: 0, reasons: [] }] },
      { ...overview.reviews[1], coverage: { changed: 1, unpriced: 0, truncated: false }, environments: [{ name: 'dev', base: 0, head: 0, delta: 0, reasons: [] }] },
      { ...overview.reviews[2], environments: [{ name: 'dev', base: null, head: null, delta: null, reasons: [] }] },
    ] });
    const host = await mountPanel();
    const cards = host.querySelectorAll('.preflight-review-card');
    expect(cards[0].querySelector('.ledger-result-value')?.textContent).toBe('Unknown total');
    expect(cards[0].textContent).toContain('2/3 received changes priced; 1 unpriced; report truncated');
    expect(cards[0].textContent).toContain('known subtotal');
    expect(cards[1].querySelector('.ledger-result-value')?.textContent).toContain('$0');
    expect(cards[1].textContent).not.toContain('Unknown total');
    expect(cards[2].querySelector('.ledger-result-value')?.textContent).toBe('Unknown total');
    expect(cards[2].textContent).toContain('Not priced');
  });

  it('matches billed outcomes by repository and PR, never by merge alone or a colliding PR number', async () => {
    fixture.overview.mockReset().mockResolvedValue({ ...overview, reviews: [
      { ...overview.reviews[0], merged: true },
      { ...overview.reviews[0], repo: 'contoso/data', merged: true },
    ], verifications: [{ ...detail.verifications[0], repo: 'contoso/data' }] });
    const host = await mountPanel();
    const cards = host.querySelectorAll('.preflight-review-card');
    expect(cards[0].textContent).toContain('Merged; awaiting billed verification');
    expect(cards[0].textContent).toContain('merge is not proof of deployment');
    expect(cards[0].textContent).not.toContain('Billed outcome verified');
    expect(cards[1].textContent).toContain('Billed outcome verified');
  });

  it('links reported fix PRs and prepares an owner-scoped message without sending it', async () => {
    fixture.overview.mockReset().mockResolvedValue(overview);
    fixture.repository.mockReset().mockResolvedValue(detail);
    const host = await mountPanel();
    await act(async () => host.querySelector<HTMLTableRowElement>('.preflight-repo-row')!.click());
    expect(document.querySelector('.preflight-reported-fixes')?.textContent).toContain('#26 (Merged)');
    const ask = document.querySelector<HTMLButtonElement>('button[aria-label="Ask Haris about ca-api-dev"]')!;
    await act(async () => ask.click());
    const prefill = consumeChatPrefill('entra:fixture-tenant:fixture-owner');
    expect(typeof prefill).toBe('string');
    expect(prefill).toContain('contoso/platform');
    expect(prefill).toContain('ca-api-dev');
    expect(prefill).toContain('First request after idle is slower.');
    expect(prefill).toContain('Do not execute changes or claim realized savings');
    expect(host.querySelector('[data-route]')?.textContent).toMatch(/^\/chat\?new=\d+$/);
    expect(fixture.overview).toHaveBeenCalledTimes(1);
    expect(fixture.repository).toHaveBeenCalledTimes(1);
  });

  it('surfaces blocked storage instead of silently navigating to an empty chat', async () => {
    fixture.overview.mockReset().mockResolvedValue(overview);
    fixture.repository.mockReset().mockResolvedValue(detail);
    const host = await mountPanel();
    await act(async () => host.querySelector<HTMLTableRowElement>('.preflight-repo-row')!.click());
    sessionStorage.setItem('haris.chatPrefill', 'Previous owner private context');
    sessionStorage.setItem('haris.chatPrefill.owner', 'entra:another-tenant:another-owner');
    vi.spyOn(Object.getPrototypeOf(sessionStorage), 'setItem').mockImplementation(() => { throw new Error('Storage disabled'); });
    await act(async () => document.querySelector<HTMLButtonElement>('button[aria-label="Ask Haris about ca-api-dev"]')!.click());
    expect(document.querySelector('[role="alert"]')?.textContent).toContain('session storage is unavailable');
    expect(host.querySelector('[data-route]')?.textContent).toBe('/preflight');
    expect(consumeChatPrefill('entra:fixture-tenant:fixture-owner')).toBeNull();
  });
});
