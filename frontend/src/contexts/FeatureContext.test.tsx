import { act, useEffect } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { JSDOM } from 'jsdom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';

const fixture = vi.hoisted(() => ({
  user: { user_id: 'alice', username: 'alice', tenant_id: 'tenant' } as { user_id: string; username: string; tenant_id: string } | null,
  expired: false, entra: true, get: vi.fn(), latest: vi.fn().mockResolvedValue(null), mounted: vi.fn(),
}));
vi.mock('./AuthContext', () => ({ useAuth: () => ({ user: fixture.user, sessionExpired: fixture.expired, signedInWithEntra: fixture.entra }) }));
vi.mock('../api/harnessApi', () => ({ capabilitiesApi: { get: fixture.get }, insightsApi: { latestWeeklyDigest: fixture.latest } }));
import { FeatureProvider } from './FeatureContext';
import { useFeatures } from './FeatureContext';
import { FeatureGate, FeatureLink } from '../components/FeatureGate';
import WeeklyDigestReady from '../components/WeeklyDigestReady';

const off = { action_center: false, weekly_insights: false, savings_ledger: false, preflight: false };
const on = { action_center: true, weekly_insights: true, savings_ledger: true, preflight: true };
function Page() {
  useEffect(() => { fixture.mounted(); }, []);
  return <div>Private action page</div>;
}
function Surface() {
  const { features } = useFeatures();
  return <>
    <output>{JSON.stringify(features)}</output>
    <FeatureGate feature="action_center"><Page /></FeatureGate>
    <FeatureLink to="/actions?id=private">Action evidence</FeatureLink>
    <WeeklyDigestReady owner="alice" onDiscuss={() => undefined} />
  </>;
}

describe('server-owned UI capabilities', () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeAll(() => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MouseEvent', 'localStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] });
    }
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true, getComputedStyle: dom.window.getComputedStyle.bind(dom.window) });
    window.matchMedia = () => ({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {}, dispatchEvent: () => false, media: '', onchange: null });
  });
  beforeEach(() => {
    fixture.user = { user_id: 'alice', username: 'alice', tenant_id: 'tenant' };
    fixture.expired = false;
    fixture.entra = true;
    fixture.get.mockReset().mockResolvedValue(off);
    fixture.latest.mockClear();
    fixture.mounted.mockClear();
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });
  async function render() {
    await act(async () => root.render(<MemoryRouter><FeatureProvider><Surface /></FeatureProvider></MemoryRouter>));
  }
  function values() { return JSON.parse(host.querySelector('output')!.textContent!); }

  it('does not mount feature pages, link or fetch reports while loading, off or failed', async () => {
    let resolve!: (value: typeof off) => void;
    fixture.get.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await render();
    expect(values()).toEqual(off);
    expect(fixture.mounted).not.toHaveBeenCalled();
    expect(fixture.latest).not.toHaveBeenCalled();
    expect(host.querySelector('a')).toBeNull();
    await act(async () => resolve(off));
    expect(host.textContent).toContain('This page is unavailable');
    fixture.get.mockRejectedValueOnce(new Error('offline'));
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(host.textContent).toContain('Feature access could not be checked');
    expect(fixture.mounted).not.toHaveBeenCalled();
  });

  it.each(Array.from({ length: 8 }, (_, combination) => combination))('keeps combination %i independent', async combination => {
    const features = { action_center: Boolean(combination & 1), weekly_insights: Boolean(combination & 2), savings_ledger: Boolean(combination & 4), preflight: false };
    fixture.get.mockResolvedValue(features);
    await render();
    expect(values()).toEqual(features);
    expect(fixture.mounted).toHaveBeenCalledTimes(features.action_center ? 1 : 0);
    expect(fixture.latest).toHaveBeenCalledTimes(features.weekly_insights ? 1 : 0);
    expect(Boolean(host.querySelector('a'))).toBe(features.action_center);
  });

  it('rejects late grants from another identity and clears on expiry', async () => {
    let grantAlice!: (value: typeof on) => void;
    fixture.get.mockReturnValueOnce(new Promise(done => { grantAlice = done; }));
    await render();
    fixture.user = { user_id: 'bob', username: 'bob', tenant_id: 'other' };
    await render();
    await act(async () => grantAlice(on));
    expect(values()).toEqual(off);
    fixture.get.mockResolvedValueOnce(on);
    await act(async () => window.dispatchEvent(new Event('focus')));
    expect(values()).toEqual(on);
    fixture.expired = true;
    await render();
    expect(values()).toEqual(off);
    expect(host.textContent).not.toContain('Private action page');
  });

  it('never restores an older grant after a newer denied refresh', async () => {
    fixture.get.mockResolvedValueOnce(on);
    await render();
    let staleGrant!: (value: typeof on) => void;
    fixture.get.mockReturnValueOnce(new Promise(done => { staleGrant = done; }));
    await act(async () => window.dispatchEvent(new Event('focus')));
    fixture.get.mockResolvedValueOnce(off);
    await act(async () => window.dispatchEvent(new Event('focus')));
    await act(async () => staleGrant(on));
    expect(values()).toEqual(off);
    expect(host.querySelector('a')).toBeNull();
  });

  it('does not reuse grants when the same user logs out and back in', async () => {
    fixture.get.mockResolvedValueOnce(on);
    await render();
    fixture.user = null;
    await render();
    fixture.user = { user_id: 'alice', username: 'alice', tenant_id: 'tenant' };
    let resolve!: (value: typeof off) => void;
    fixture.get.mockReturnValueOnce(new Promise(done => { resolve = done; }));
    await render();
    expect(values()).toEqual(off);
    await act(async () => resolve(off));
    expect(values()).toEqual(off);
  });
});

const browserModule = process.env.HARIS_TEST_BROWSER_MODULE;
describe.skipIf(!browserModule)('feature containment browser checks', () => {
  it.each([
    { width: 1440, height: 900, colorScheme: 'light' },
    { width: 390, height: 844, colorScheme: 'dark' },
  ] as const)('protects direct URLs and menus at $width', async ({ width, height, colorScheme }) => {
    const { chromium } = await import(/* @vite-ignore */ browserModule!);
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    try {
      const page = await browser.newPage({ viewport: { width, height }, colorScheme });
      const origin = new URL(process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5234').origin;
      const requests: string[] = [];
      const errors: string[] = [];
      let capabilities: typeof off | null = off;
      page.on('pageerror', (error: Error) => errors.push(error.message));
      await page.addInitScript(() => { localStorage.setItem('haris_tour_seen', 'true'); });
      await page.route('**/*', async (route: {
        request(): { url(): string };
        fulfill(options: { status?: number; contentType: string; body: string }): Promise<void>;
        continue(): Promise<void>; abort(): Promise<void>;
      }) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/env-config.js') {
          await route.fulfill({ contentType: 'application/javascript', body: 'window._env_={VITE_AUTH_MODE:"password"};' });
          return;
        }
        if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
          requests.push(url.pathname);
          const user = { user_id: 'owner', username: 'owner', tenant_id: null };
          let data: unknown = {};
          if (url.pathname === '/api/auth/check') data = { authenticated: true, user };
          else if (url.pathname === '/api/auth/me') data = user;
          else if (url.pathname === '/api/auth/capabilities') {
            await route.fulfill({ status: capabilities ? 200 : 503, contentType: 'application/json', body: JSON.stringify({ features: capabilities }) });
            return;
          } else if (url.pathname === '/api/insights/latest-weekly-digest') data = { digest: null };
          else if (url.pathname === '/api/insights') data = { insights: [] };
          else if (url.pathname === '/api/actions/ledger/summary') data = { summary: {} };
          else if (url.pathname === '/api/actions/ledger/resource-timeline') data = { groups: [], owner_id: 'owner', tenant_id: null, visibility_scope: 'owner_only' };
          else if (url.pathname === '/api/config' || url.pathname === '/health') data = { demo_mode: false };
          await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
          return;
        }
        if (url.origin !== origin) { await route.abort(); return; }
        await route.continue();
      });
      await page.goto(`${origin}/chat`, { waitUntil: 'domcontentloaded' });
      await page.locator('textarea').waitFor();
      await page.locator('button').filter({ hasText: 'Workspace' }).click();
      expect(await page.getByRole('menuitem', { name: 'Insights', exact: true }).count()).toBe(0);
      expect(await page.getByRole('menuitem', { name: 'Action Center', exact: true }).count()).toBe(0);
      expect(await page.getByRole('menuitem', { name: 'Savings Ledger', exact: true }).count()).toBe(0);
      expect(await page.getByRole('menuitem', { name: 'Cost Analysis (FOCUS)', exact: true }).count()).toBe(1);
      for (const path of ['/actions', '/savings', '/insights']) {
        await page.goto(`${origin}${path}`, { waitUntil: 'domcontentloaded' });
        await page.getByText('This page is unavailable.', { exact: true }).waitFor();
      }
      expect(requests.filter(path => /^\/api\/(actions|insights|jobs)(\/|$)/.test(path))).toEqual([]);
      capabilities = { ...off, savings_ledger: true };
      const ledgerSummary = page.waitForResponse((response: { url(): string }) => response.url().includes('/api/actions/ledger/summary'));
      await page.goto(`${origin}/savings`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('heading', { name: 'Savings Ledger', exact: true }).waitFor();
      await ledgerSummary;
      expect(requests).toContain('/api/actions/ledger/summary');
      expect(requests).not.toContain('/api/actions/proposals');
      capabilities = on;
      await page.goto(`${origin}/insights`, { waitUntil: 'domcontentloaded' });
      await page.getByRole('button', { name: 'Run weekly digest', exact: true }).waitFor();
      await page.locator('button').filter({ hasText: 'Workspace' }).click();
      expect(await page.getByRole('menuitem', { name: 'Insights', exact: true }).count()).toBe(1);
      expect(await page.getByRole('menuitem', { name: 'Action Center', exact: true }).count()).toBe(1);
      expect(await page.getByRole('menuitem', { name: 'Savings Ledger', exact: true }).count()).toBe(1);
      capabilities = null;
      await page.goto(`${origin}/actions`, { waitUntil: 'domcontentloaded' });
      await page.getByText('Feature access could not be checked. Reload to retry.', { exact: true }).waitFor();
      await page.screenshot({ path: `.azure/feature-containment-${width}.png`, fullPage: true });
      expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
      expect(errors).toEqual([]);
    } finally { await browser.close(); }
  });
});