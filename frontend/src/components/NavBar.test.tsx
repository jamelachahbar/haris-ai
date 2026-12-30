import { act } from 'react';
import { JSDOM } from 'jsdom';
import { createRoot, type Root } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import { fetchDemoMode } from '../api/harnessApi';

const fixture = vi.hoisted(() => ({
  user: { user_id: 'alice', username: 'alice', tenant_id: 'tenant' } as { user_id: string; username: string; tenant_id: string } | null,
  expired: false, count: vi.fn(),
}));
vi.mock('../contexts/AuthContext', () => ({
  useAuth: () => ({ user: fixture.user, isAuthenticated: !!fixture.user, sessionExpired: fixture.expired, logout: vi.fn() }),
}));
vi.mock('../contexts/ThemeContext', () => ({ useTheme: () => ({ isDark: false, setMode: vi.fn() }) }));
vi.mock('../contexts/TourContext', () => ({ useTour: () => ({ startTour: vi.fn() }) }));
vi.mock('../contexts/FeatureContext', () => ({ useFeatures: () => ({ features: {} }), featureForPath: () => undefined }));
vi.mock('../api/harnessApi', () => ({ fetchDemoMode: vi.fn().mockResolvedValue(false) }));
vi.mock('../api/platformApi', () => ({ skillFactoryApi: { countProposed: fixture.count } }));
vi.mock('./SettingsModal', () => ({ default: () => null }));
import NavBar from './NavBar';
import { notifySkillDraftsChanged } from '../hooks/useSkillDraftCount';

describe('skill drafts waiting for review', () => {
  let host: HTMLDivElement;
  let root: Root;
  beforeAll(() => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/', pretendToBeVisual: true });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'MouseEvent', 'localStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name] });
    }
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
  });
  beforeEach(() => {
    fixture.user = { user_id: 'alice', username: 'alice', tenant_id: 'tenant' };
    fixture.expired = false;
    fixture.count.mockReset().mockResolvedValue(0);
    vi.mocked(fetchDemoMode).mockReset().mockResolvedValue(false);
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
  });
  afterEach(async () => {
    await act(async () => root.unmount());
    host.remove();
  });
  const render = () => act(async () => root.render(<MemoryRouter><NavBar /></MemoryRouter>));
  const workspace = () => host.querySelector<HTMLButtonElement>('button[aria-label^="Workspace"]')!;

  it('shows an accessible, fixed preview label alongside the demo badge', async () => {
    vi.mocked(fetchDemoMode).mockResolvedValueOnce(true);
    await render();
    const preview = host.querySelector('[role="status"]');
    expect(preview?.textContent).toBe('Preview 0.1.0');
    expect(preview?.closest('button')).toBeNull();
    expect(host.querySelector('.navbar-demo-badge')?.textContent).toBe('DEMO DATA');
  });

  it('shows and announces the number on the menu and its item, and follows changes', async () => {
    fixture.count.mockResolvedValueOnce(1);
    await render();
    expect(workspace().getAttribute('aria-label')).toBe('Workspace, 1 skill draft to review');
    expect(workspace().querySelector('.navbar-count')?.textContent).toBe('1');
    await act(async () => workspace().click());
    const item = host.querySelector('a[href="/proposed-skills"]')!;
    expect(item.getAttribute('aria-label')).toBe('Proposed skills, 1 skill draft to review');
    expect(host.querySelectorAll('a .navbar-count')).toHaveLength(1);
    fixture.count.mockResolvedValueOnce(120);
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(item.querySelector('.navbar-count')?.textContent).toBe('99+');
    fixture.count.mockResolvedValueOnce(0);
    await act(async () => notifySkillDraftsChanged());
    expect(workspace().getAttribute('aria-label')).toBe('Workspace');
    expect(host.querySelector('.navbar-count')).toBeNull();
  });

  it('shows nothing when the count fails, and never another user\'s number', async () => {
    fixture.count.mockRejectedValueOnce(new Error('offline'));
    await render();
    expect(host.querySelector('.navbar-count')).toBeNull();
    let late!: (count: number) => void;
    fixture.count.mockReturnValueOnce(new Promise(done => { late = done; }));
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    fixture.user = { user_id: 'bob', username: 'bob', tenant_id: 'tenant' };
    await render();
    await act(async () => late(7));
    expect(host.querySelector('.navbar-count')).toBeNull();
    fixture.count.mockResolvedValueOnce(2);
    await act(async () => { window.dispatchEvent(new Event('focus')); });
    expect(host.querySelector('.navbar-count')?.textContent).toBe('2');
    fixture.expired = true;
    await render();
    expect(host.querySelector('.navbar-count')).toBeNull();
  });

  it('does not ask while signed out', async () => {
    fixture.user = null;
    await render();
    expect(fixture.count).not.toHaveBeenCalled();
  });
});
