import { JSDOM } from 'jsdom';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { Simulate } from 'react-dom/test-utils';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { ResourceTimelineEntry, ResourceTimelinePage } from '../api/harnessApi';

const fixture = vi.hoisted(() => ({ timeline: vi.fn() }));
const auth = vi.hoisted(() => ({ user: { user_id: 'owner', username: 'owner', tenant_id: null as string | null }, signedInWithEntra: false }));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../api/harisApi', () => ({ BASE_URL: 'http://localhost' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/harnessApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/harnessApi')>(),
  ledgerApi: { resourceTimeline: fixture.timeline },
}));

import ActionCenterTimeMachine from './ActionCenterTimeMachine';
import { EndpointUnavailableError } from '../api/harnessApi';
import { gsap } from 'gsap';

const target = '/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/operations/providers/Microsoft.Compute/virtualMachines/production-vm';

function entry(id: string, record: Record<string, unknown> = {}, kind: 'proposal' | 'ledger' = 'proposal'): ResourceTimelineEntry {
  return { kind, record: { id, ...record }, scope_kind: 'resource', events: [], event_at: null, timestamp_state: 'missing', execution_state: 'unknown', linked_action_state: 'not_applicable', conflicts: [] };
}

function page(entries: ResourceTimelineEntry[], overrides: Partial<ResourceTimelinePage> = {}): ResourceTimelinePage {
  return {
    schema_version: 1,
    owner_id: 'owner',
    tenant_id: null,
    visibility_scope: 'owner_only',
    completeness: 'page_only_not_resource_wide',
    attribution: 'not_evaluated',
    order: 'record_type_then_id_not_chronology',
    conflict_detection_scope: 'page_and_referenced_actions',
    page_size: 100,
    scanned_count: entries.length,
    returned_count: entries.length,
    excluded_unscoped_count: 0,
    resources: entries.length ? [{ scope_kind: 'resource', resource_key: target.toLowerCase(), display_resource_ids: [target], incarnation: 'unknown', partial: true, entries }] : [],
    invalid_resources: [],
    next_cursor: null,
    ...overrides,
  };
}

const history = [
  entry('resize-one', {
    type: 'vm_resize',
    estimated_savings: { monthly_usd: 100, currency: 'USD' },
    status: 'verified',
    created_at: '2026-10-01T09:00:00Z',
    approvals: [{ username: 'reviewer', approved_at: '2026-10-01T10:00:00Z' }],
    executed_at: '2026-10-03T09:00:00Z',
    current: { vm_size: 'Standard_D4s_v4' },
    proposed: { vm_size: 'Standard_D2s_v4' },
  }),
  entry('measurement-one', { action_id: 'resize-one', verified_at: '2026-10-10T09:00:00Z', realized_monthly_savings_usd: -28, attribution_status: 'conflict', verification_window_days: 7 }, 'ledger'),
  entry('unknown-one', { status: 'approved' }),
];

async function mount(options: { reducedMotion?: boolean; width?: number; theme?: 'light' | 'dark' } = {}) {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
  for (const name of ['window', 'document', 'HTMLElement', 'HTMLInputElement', 'Element', 'Event', 'MouseEvent', 'localStorage']) {
    Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
  }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: options.width ?? 1280 });
  document.documentElement.dataset.theme = options.theme ?? 'light';
  Object.assign(globalThis, {
    IS_REACT_ACT_ENVIRONMENT: true,
    getComputedStyle: dom.window.getComputedStyle.bind(dom.window),
    requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0),
    cancelAnimationFrame: clearTimeout,
  });
  window.matchMedia = vi.fn().mockReturnValue({ matches: options.reducedMotion ?? false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(createElement(ActionCenterTimeMachine)));
  const click = async (label: string) => {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.getAttribute('aria-label') === label || item.textContent?.trim() === label);
    expect(button, label).toBeTruthy();
    await act(async () => button!.click());
  };
  return { host, root, click, close: async () => { await act(async () => root.unmount()); host.remove(); } };
}

afterEach(() => {
  fixture.timeline.mockReset();
  auth.user = { user_id: 'owner', username: 'owner', tenant_id: null };
  auth.signedInWithEntra = false;
});

describe('Action Center Time Machine', () => {
  it('reloads recorded history without remounting or losing chosen date and evidence', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const { host, root, click, close } = await mount();
    try {
      await click('Previous day');
      const dateBefore = host.querySelector('.time-machine-date time')?.getAttribute('datetime');
      const section = host.querySelector('.time-machine');
      fixture.timeline.mockResolvedValue(page([...history, entry('new-record', { created_at: '2026-10-12T10:00:00Z' })]));
      await act(async () => root.render(createElement(ActionCenterTimeMachine, { refreshVersion: 1 })));
      expect(fixture.timeline).toHaveBeenCalledTimes(2);
      expect(host.querySelector('.time-machine-date time')?.getAttribute('datetime')).toBe(dateBefore);
      expect(host.querySelector('.time-machine')).toBe(section);
      await click('Latest recorded');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('12 October 2026');
    } finally { await close(); }
  });
  it('opens on actual activity, keeps one calendar, and marks empty Today honestly', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const { host, click, close } = await mount();
    try {
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('10 October 2026');
      expect(host.querySelector('.time-machine-lane')).not.toBeNull();
      expect(host.querySelector('.time-machine-day-strip')).toBeNull();
      await click('Today');
      const today = Math.floor(Date.now() / 86_400_000) * 86_400_000;
      expect(host.querySelector('.time-machine-date time')?.getAttribute('datetime')).toBe(new Date(today + 86_400_000 - 1).toISOString());
      expect(host.querySelector('.time-machine-empty-window')?.textContent).toContain('No recorded events');
      await click('Back to latest activity');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('10 October 2026');
    } finally { await close(); }
  });

  it('jumps to exact UTC day without inventing facts and pauses when hidden', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const { host, root, click, close } = await mount();
    const originalTo = gsap.to.bind(gsap);
    const playback = vi.spyOn(gsap, 'to').mockImplementation((target, vars) => {
      const animation = originalTo(target, vars);
      if (vars.index !== undefined) animation.pause();
      return animation;
    });
    try {
      const date = host.querySelector<HTMLInputElement>('[aria-label="Jump to UTC date"]')!;
      await act(async () => { date.value = '2026-10-02'; Simulate.change(date); });
      expect(host.querySelector('.time-machine-date time')?.getAttribute('datetime')).toBe('2026-10-02T23:59:59.999Z');
      await click('Play local replay');
      expect(host.querySelector('.time-machine-date time')?.getAttribute('datetime')).toBe('2026-10-02T23:59:59.999Z');
      await act(async () => root.render(createElement(ActionCenterTimeMachine, { active: false })));
      expect(host.querySelector('[aria-label="Pause local replay"]')).toBeNull();
      expect(fixture.timeline).toHaveBeenCalledTimes(1);
    } finally { await close(); playback.mockRestore(); }
  });

  it('does not label a multi-action resource with one proposal estimate', async () => {
    fixture.timeline.mockResolvedValue(page([
      entry('resize', { type: 'vm_resize', created_at: '2026-10-12T09:00:00Z', estimated_savings: { monthly_usd: 100, currency: 'USD' } }),
      entry('tag', { type: 'set_tag', created_at: '2026-10-12T20:00:00Z' }),
    ]));
    const { host, click, close } = await mount();
    try {
      expect(host.querySelector('.time-machine-lane-label')?.textContent).toContain('2 recorded actions');
      expect(host.querySelector('.time-machine-lane-label')?.textContent).not.toContain('/ mo');
      expect(host.querySelectorAll('.time-machine-event')).toHaveLength(1);
      await click('2 events resize 12 October 2026');
      expect(host.querySelector('[aria-expanded="true"].time-machine-event')).not.toBeNull();
      await click('Proposed tag 2026-10-12 20:00:00 UTC');
      expect(host.querySelector('.time-machine-action-reference')?.textContent).toContain('tag');
    } finally { await close(); }
  });

  it('automatically follows cursors through an empty intermediate page', async () => {
    fixture.timeline
      .mockResolvedValueOnce(page(history.slice(0, 1), { next_cursor: 'empty' }))
      .mockResolvedValueOnce(page([], { next_cursor: 'last' }))
      .mockResolvedValueOnce(page(history.slice(1)));
    const { host, close } = await mount();
    try {
      expect(fixture.timeline.mock.calls).toEqual([[undefined], ['empty'], ['last']]);
      expect(host.textContent).toContain('3 page(s) loaded automatically');
      expect(host.textContent).toContain('2026-10-10 09:00:00 UTC');
      expect(host.textContent).toContain('End of owner-visible pages');
    } finally { await close(); }
  });

  it('renders one lane per resource when several actions target the same VM', async () => {
    fixture.timeline.mockResolvedValueOnce(page([
      entry('resize-one', { type: 'vm_resize', created_at: '2026-10-02T09:00:00Z' }),
      entry('resize-two', { type: 'vm_resize', created_at: '2026-10-03T09:00:00Z' }),
    ]));
    const { host, click, close } = await mount();
    try {
      await click('Latest recorded');
      expect(host.querySelectorAll('.time-machine-lane')).toHaveLength(1);
      expect(host.querySelectorAll('.time-machine-resource-name')).toHaveLength(1);
    } finally { await close(); }
  });

  it('keeps the date slider aligned with the selected day window', async () => {
    fixture.timeline.mockResolvedValueOnce(page([
      entry('day-two', { created_at: '2026-10-02T09:00:00Z' }),
      entry('day-ten', { created_at: '2026-10-10T09:00:00Z' }),
    ]));
    const { host, close } = await mount();
    try {
      const range = host.querySelector<HTMLInputElement>('.time-machine-range');
      const today = Math.floor(Date.now() / 86_400_000) * 86_400_000;
      expect(range?.max).toBe(String(Math.round((today - Date.parse('2026-10-02T00:00:00Z')) / 86_400_000)));
      expect(range?.value).toBe('8');
      await act(async () => { range!.value = '0'; Simulate.change(range!); });
      expect(range?.value).toBe('0');
      expect(host.textContent).toContain('Timeline position2 October 2026');
    } finally { await close(); }
  });

  it('preserves loaded pages and retries from the failed cursor', async () => {
    fixture.timeline
      .mockResolvedValueOnce(page(history.slice(0, 1), { next_cursor: 'remaining' }))
      .mockRejectedValueOnce(new Error('Temporary history failure'))
      .mockResolvedValueOnce(page(history.slice(1)));
    const { host, click, close } = await mount();
    try {
      expect(host.textContent).toContain('Partial history');
      expect(host.textContent).toContain('Temporary history failure');
      expect(host.textContent).toContain('resize-one');
      await click('Retry remaining history');
      expect(fixture.timeline).toHaveBeenLastCalledWith('remaining');
      expect(host.textContent).not.toContain('Temporary history failure');
      expect(host.textContent).toContain('2 page(s) loaded automatically');
      expect(host.textContent).toContain('2026-10-10 09:00:00 UTC');
    } finally { await close(); }
  });

  it('stops repeated cursors without issuing another request', async () => {
    fixture.timeline
      .mockResolvedValueOnce(page(history.slice(0, 1), { next_cursor: 'repeat' }))
      .mockResolvedValueOnce(page([], { next_cursor: 'repeat' }));
    const { host, close } = await mount();
    try {
      expect(fixture.timeline).toHaveBeenCalledTimes(2);
      expect(host.textContent).toContain('Timeline cursor repeated');
      expect(host.textContent).toContain('Partial history');
    } finally { await close(); }
  });

  it('caps runaway automatic pagination', async () => {
    let cursor = 0;
    fixture.timeline.mockImplementation(() => Promise.resolve(page([], { next_cursor: `cursor-${cursor += 1}` })));
    const { host, close } = await mount();
    try {
      expect(fixture.timeline).toHaveBeenCalledTimes(100);
      expect(host.textContent).toContain('stopped after 100 pages');
      expect(host.textContent).toContain('Partial history');
    } finally { await close(); }
  });

  it('rejects changed scope while retaining prior owner history', async () => {
    fixture.timeline
      .mockResolvedValueOnce(page(history.slice(0, 1), { next_cursor: 'wrong-scope' }))
      .mockResolvedValueOnce(page([entry('wrong-owner', { created_at: '2026-10-11T00:00:00Z' })], { owner_id: 'wrong-owner' }));
    const { host, close } = await mount();
    try {
      expect(host.textContent).toContain('visibility scope changed');
      expect(host.textContent).toContain('resize-one');
      expect(host.textContent).not.toContain('wrong-owner');
    } finally { await close(); }
  });

  it('ignores a stale continuation after refresh', async () => {
    let resolveOld!: (value: ResourceTimelinePage) => void;
    fixture.timeline
      .mockResolvedValueOnce(page(history.slice(0, 1), { next_cursor: 'old' }))
      .mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveOld = resolve; }))
      .mockResolvedValueOnce(page([entry('fresh', { created_at: '2026-10-12T09:00:00Z' })]));
    const { host, click, close } = await mount();
    try {
      await click('Refresh recorded history');
      await act(async () => resolveOld(page([entry('stale', { created_at: '2026-10-11T09:00:00Z' })])));
      expect(host.textContent).toContain('fresh');
      expect(host.textContent).not.toContain('stale');
      expect(host.textContent).not.toContain('resize-one');
    } finally { await close(); }
  });

  it('isolates changed identity scope and pending unmounts', async () => {
    let resolveOld!: (value: ResourceTimelinePage) => void;
    fixture.timeline
      .mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveOld = resolve; }))
      .mockResolvedValueOnce(page([entry('new-owner-event', { created_at: '2026-10-12T09:00:00Z' })], { owner_id: 'new-owner', tenant_id: 'tenant', visibility_scope: 'owner_and_tenant' }));
    const mounted = await mount();
    auth.user = { user_id: 'new-owner', username: 'new-owner', tenant_id: 'tenant' };
    auth.signedInWithEntra = true;
    await act(async () => mounted.root.render(createElement(ActionCenterTimeMachine)));
    await act(async () => resolveOld(page(history)));
    expect(mounted.host.textContent).toContain('new-owner-event');
    expect(mounted.host.textContent).not.toContain('resize-one');
    expect(mounted.host.textContent).toContain('within your tenant');
    await mounted.close();

    let resolveUnmounted!: (value: ResourceTimelinePage) => void;
    fixture.timeline.mockReset().mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveUnmounted = resolve; }));
    const unmounted = await mount();
    await unmounted.close();
    await act(async () => resolveUnmounted(page(history)));
    expect(unmounted.host.textContent).toBe('');
  });

  it('shows seven consecutive dates and makes day 11 directly reachable', async () => {
    const entries = Array.from({ length: 12 }, (_, day) => entry(`day-${day + 1}`, { type: 'vm_resize', created_at: `2026-10-${String(day + 1).padStart(2, '0')}T09:00:00Z` }));
    fixture.timeline.mockResolvedValue(page(entries));
    const { host, click, close } = await mount();
    try {
      const dayButtons = () => [...host.querySelectorAll<HTMLButtonElement>('.time-machine-calendar button')];
      expect(dayButtons()).toHaveLength(7);
      expect(host.querySelector('.time-machine-lane')).not.toBeNull();
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('Timeline position12 October 2026');
      await click('Latest recorded');
      expect(dayButtons().map(button => button.textContent)).toEqual(expect.arrayContaining([expect.stringContaining('11'), expect.stringContaining('12')]));
      await click('Select 11 October 2026');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('11 October 2026');
      expect(host.querySelector('[aria-label="Select 11 October 2026"]')?.getAttribute('aria-pressed')).toBe('true');
      await click('Previous day');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('10 October 2026');
      await click('Next day');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('11 October 2026');
      await click('Latest recorded');
      expect(host.querySelector('.time-machine-date')?.textContent).toContain('12 October 2026');
      expect(host.querySelectorAll('.time-machine-calendar time')).toHaveLength(7);
    } finally { await close(); }
  });

  it('extends a short recorded range with real UTC days toward today', async () => {
    fixture.timeline.mockResolvedValue(page([
      entry('first', { created_at: '2026-10-05T09:00:00Z' }),
      entry('last', { created_at: '2026-10-07T09:00:00Z' }),
    ]));
    const { host, close } = await mount();
    try {
      expect(host.querySelectorAll('.time-machine-calendar button')).toHaveLength(7);
      expect(host.querySelectorAll('.time-machine-calendar time')).toHaveLength(7);
      expect(host.textContent).toContain('Latest recorded event: 7 October 2026');
      expect(host.textContent).toContain('Today (UTC):');
    } finally { await close(); }
  });

  it('omits off-window action lanes and renders events in every current-window lane', async () => {
    fixture.timeline.mockResolvedValue(page([
      entry('outside-window', { type: 'vm_resize', created_at: '2026-10-01T09:00:00Z' }),
      entry('window-start', { type: 'vm_resize', created_at: '2026-10-06T09:00:00Z' }),
      entry('window-end', {
        type: 'vm_resize',
        created_at: '2026-10-12T09:00:00Z',
        current: { vm_size: 'Standard_D4s_v4' },
        proposed: { vm_size: 'Standard_D2s_v4' },
      }),
    ]));
    const { host, click, close } = await mount();
    try {
      await click('Latest recorded');
      const lanes = [...host.querySelectorAll<HTMLElement>('.time-machine-lane')];
      expect(lanes).toHaveLength(1);
      expect(lanes.every(lane => lane.querySelectorAll('.time-machine-event').length > 0)).toBe(true);
      expect(host.querySelectorAll('.time-machine-resource-name')).toHaveLength(1);
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('2026-10-12 09:00:00 UTC');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('Standard_D2s_v4');
    } finally { await close(); }
  });

  it('keeps slider labels, replay, cutoff dimming and exact evidence synchronized', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const originalTo = gsap.to.bind(gsap);
    const playbackSpy = vi.spyOn(gsap, 'to').mockImplementation((target, vars) => {
      const animation = originalTo(target, vars);
      if (vars.index !== undefined) animation.pause();
      return animation;
    });
    const { host, click, close } = await mount({ reducedMotion: true });
    try {
      expect(host.querySelector('.time-machine-slider')?.textContent).toContain('1 October 2026');
      expect(host.querySelector('.time-machine-slider')?.textContent).toContain(new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' }).format(Date.now()));
      const range = host.querySelector<HTMLInputElement>('input[type="range"]')!;
      await act(async () => { range.value = '0'; Simulate.change(range); });
      expect(host.querySelector('.time-machine-later')).not.toBeNull();
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('2026-10-01 10:00:00 UTC');
      await click('Replay');
      expect(host.querySelector('[aria-label="Pause local replay"]')).toBeNull();
      expect(playbackSpy).not.toHaveBeenCalled();
      await click('Latest recorded');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('not proven savings');
    } finally { await close(); playbackSpy.mockRestore(); }
  });

  it('includes an invalid-only dated record in latest date visualization and diagnostics', async () => {
    fixture.timeline
      .mockResolvedValueOnce(page([], {
        next_cursor: 'invalid-latest',
      }))
      .mockResolvedValueOnce(page([], {
        invalid_resources: [{ reason: 'invalid_scope_id', entry: entry('invalid-latest', {
          type: 'vm_resize',
          target_resource_id: 'not-an-arm-id',
          created_at: '2026-10-22T20:21:22.345Z',
          updated_at: '2099-01-01T00:00:00Z',
        }) }],
      }));
    const { host, click, close } = await mount();
    try {
      expect(fixture.timeline.mock.calls).toEqual([[undefined], ['invalid-latest']]);
      expect(host.textContent).toContain('Latest recorded event: 22 October 2026');
      expect(host.textContent).toContain(`Today (UTC): ${new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'long', year: 'numeric', timeZone: 'UTC' }).format(Date.now())}`);
      expect(host.querySelector('.time-machine-slider')?.textContent).toContain('22 October 2026');
      expect(host.querySelector('.time-machine-resource-name')?.textContent).toContain('Invalid scope ID (not grouped)');
      expect(host.querySelector('.time-machine-diagnostics')?.textContent).toContain('Ungrouped or invalid target records (1)');
      expect(host.querySelector('.time-machine-diagnostics')?.textContent).toContain('invalid-latest');
      await click('Proposed invalid-latest 2026-10-22 20:21:22.345Z');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('2026-10-22 20:21:22.345Z');
      expect(host.textContent).not.toContain('1 January 2099');
    } finally { await close(); }
  });

  it('preserves unknown times, invalid diagnostics, scope caveats and selected payload evidence', async () => {
    fixture.timeline.mockResolvedValue(page(history, {
      invalid_resources: [{ reason: 'invalid_full_vm_arm_id', entry: entry('invalid-only', { target_resource_id: 'invalid', created_at: '2026-10-02T09:00:00Z' }) }],
    }));
    const { host, click, close } = await mount();
    try {
      expect(host.textContent).toContain('Owner-only tenantless history');
      expect(host.querySelector('.time-machine-diagnostics')?.textContent).toContain('invalid-only');
      expect(host.querySelector('.time-machine-unknown')?.textContent).toContain('no inferred order');
      const range = host.querySelector<HTMLInputElement>('input[type="range"]')!;
      await act(async () => { range.value = '2'; Simulate.change(range); });
      await click('Executed resize-one 2026-10-03 09:00:00 UTC');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('Standard_D4s_v4');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('Standard_D2s_v4');
      await click('Approved: unknown-one');
      expect(host.querySelector('.time-machine-evidence')?.textContent).toContain('Event time unknown');
    } finally { await close(); }
  });

  it('renders subscription-scoped withdrawal and external handoff facts at exact timestamps', async () => {
    const reservation = entry('reservation', { type: 'buy_reservation', created_at: '2026-10-20T01:02:03.456Z',
      approval_withdrawals: [{ user_id: 'owner', withdrawn_at: '2026-10-21T04:05:06.789Z' }],
      reservation_handoff_completed_at: '2026-10-22T07:08:09.123Z', reservation_handoff_completed_by: 'owner' });
    fixture.timeline.mockResolvedValueOnce(page([], { resources: [{ scope_kind: 'subscription', resource_key: '/subscriptions/sub', display_resource_ids: ['/subscriptions/sub'], incarnation: 'unknown', partial: true, entries: [reservation] }] }));
    const { host, close } = await mount();
    try {
      expect(host.textContent).toContain('Subscription scope');
      expect(host.textContent).toContain('Approval withdrawn');
      expect(host.textContent).toContain('External handoff (acknowledged, not purchased)');
      expect(host.querySelector('time[datetime="2026-10-22T07:08:09.123Z"]')).not.toBeNull();
      expect(host.textContent).toContain('Latest recorded event: 22 October 2026');
      expect(host.textContent).toContain('Today (UTC):');
    } finally { await close(); }
  });

  it('handles unavailable and empty history without action writes', async () => {
    fixture.timeline.mockRejectedValueOnce(new EndpointUnavailableError('/api/actions/ledger/resource-timeline'));
    const unavailable = await mount();
    try {
      expect(unavailable.host.textContent).toContain('Existing actions remain available');
      expect(fixture.timeline).toHaveBeenCalledTimes(1);
    } finally { await unavailable.close(); }

    fixture.timeline.mockReset().mockResolvedValue(page([]));
    const empty = await mount();
    try {
      expect(empty.host.textContent).toContain('No recorded events');
      expect(empty.host.querySelector('input')?.disabled).toBe(true);
      expect(fixture.timeline).toHaveBeenCalledTimes(1);
    } finally { await empty.close(); }
  });

  it.each([
    { tenant_id: null, visibility_scope: undefined },
    { tenant_id: 'tenant', visibility_scope: 'owner_only' },
    { tenant_id: null, visibility_scope: 'owner_and_tenant' },
  ])('rejects invalid response scope $visibility_scope/$tenant_id', async invalid => {
    fixture.timeline.mockResolvedValue(page(history, invalid as Partial<ResourceTimelinePage>));
    const { host, close } = await mount();
    try {
      expect(host.textContent).toContain('missing or invalid visibility scope');
      expect(host.querySelectorAll('.time-machine-event')).toHaveLength(0);
    } finally { await close(); }
  });

  it('opens and exits a fullscreen timeline with Escape', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const { host, close } = await mount();
    try {
      await act(async () => { host.querySelector<HTMLButtonElement>('[aria-label="Open timeline fullscreen"]')!.click(); });
      expect(document.body.querySelector('.time-machine-fullscreen')).not.toBeNull();
      expect(document.body.querySelector('.time-machine-fullscreen')?.getAttribute('role')).toBe('dialog');
      expect(document.body.querySelector('.time-machine-fullscreen')?.getAttribute('aria-modal')).toBe('true');
      expect(document.body.querySelector('[aria-label="Exit timeline fullscreen"]')).not.toBeNull();
      expect(document.body.style.overflow).toBe('hidden');
      await act(async () => { document.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape' })); });
      expect(document.body.querySelector('.time-machine-fullscreen')).toBeNull();
      expect(document.body.style.overflow).toBe('');
      await act(async () => { host.querySelector<HTMLButtonElement>('[aria-label="Open timeline fullscreen"]')!.click(); });
      await act(async () => { document.body.querySelector<HTMLButtonElement>('[aria-label="Exit timeline fullscreen"]')!.click(); });
      expect(document.body.querySelector('.time-machine-fullscreen')).toBeNull();
    } finally { await close(); }
  });

  it('retains accessible controls in narrow dark mode and reduced motion', async () => {
    fixture.timeline.mockResolvedValue(page(history));
    const { host, close } = await mount({ width: 320, theme: 'dark', reducedMotion: true });
    try {
      expect(document.documentElement.dataset.theme).toBe('dark');
      expect(window.innerWidth).toBe(320);
      expect(host.querySelectorAll('.time-machine-calendar button')).toHaveLength(7);
      expect(host.querySelector('[aria-label="Seven-day history window"]')).not.toBeNull();
      expect(host.querySelector('[aria-label="Recorded event cutoff"]')).not.toBeNull();
      expect(host.querySelector('[aria-label="Scrollable recorded timeline"]')).not.toBeNull();
      expect(host.querySelector('[aria-label="Selected recorded event"]')).not.toBeNull();
    } finally { await close(); }
  });
});

const browserModule = process.env.HARIS_TEST_BROWSER_MODULE;
describe.skipIf(!browserModule)('real Edge Action Center replay', () => {
  it.each([
    { name: 'desktop-light', width: 1440, height: 1100, colorScheme: 'light', reducedMotion: 'no-preference' },
    { name: 'desktop-dark', width: 1440, height: 1100, colorScheme: 'dark', reducedMotion: 'reduce' },
    { name: 'mobile-light', width: 390, height: 844, colorScheme: 'light', reducedMotion: 'no-preference' },
    { name: 'mobile-dark', width: 320, height: 740, colorScheme: 'dark', reducedMotion: 'reduce' },
  ] as const)('loads and navigates contained owner facts at $name', async ({ name, width, height, colorScheme, reducedMotion }) => {
    const { chromium } = await import(/* @vite-ignore */ browserModule!);
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    try {
      const browserPage = await browser.newPage({ viewport: { width, height }, colorScheme, reducedMotion });
      await browserPage.addInitScript(() => localStorage.setItem('haris_tour_seen', 'true'));
      const errors: string[] = [];
      const writes: string[] = [];
      const cursors: string[] = [];
      let retryAttempt = 0;
      browserPage.on('pageerror', (failure: Error) => errors.push(failure.message));
      const proposal = {
        ...history[0].record,
        type: 'vm_resize',
        target_resource_id: target,
        risk_level: 'medium',
        environment: 'production',
        policy_outcome: 'require_approval',
      };
      const laterHistory = Array.from({ length: 7 }, (_, offset) => entry(`day-${offset + 6}`, {
        type: 'vm_resize',
        created_at: `2026-10-${String(offset + 6).padStart(2, '0')}T09:00:00Z`,
        current: { vm_size: 'Standard_D4s_v4', tags: { owner: 'old' } },
        proposed: { vm_size: 'Standard_D2s_v4', tags: { owner: 'new' } },
      }));
      await browserPage.route('**/*', async (route: { request(): { url(): string; method(): string }; fulfill(options: { status?: number; contentType: string; body: string }): Promise<void>; continue(): Promise<void>; abort(): Promise<void> }) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/env-config.js') {
          await route.fulfill({ contentType: 'application/javascript', body: 'window._env_={VITE_AUTH_MODE:"password"};' });
          return;
        }
        if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
          if (route.request().method() !== 'GET') writes.push(`${route.request().method()} ${url.pathname}`);
          let data: unknown = {};
          if (url.pathname === '/api/auth/check') data = { authenticated: true, user: { user_id: 'owner', username: 'owner', tenant_id: null } };
          else if (url.pathname === '/api/auth/me') data = { user_id: 'owner', username: 'owner', tenant_id: null };
          else if (url.pathname === '/api/auth/capabilities') data = { features: { action_center: true, weekly_insights: true, savings_ledger: true } };
          else if (url.pathname === '/api/actions' || url.pathname === '/api/actions/proposals') data = { proposals: [proposal] };
          else if (url.pathname === '/api/actions/ledger/resource-timeline') {
            expect(url.searchParams.get('page_size')).toBe('100');
            const cursor = url.searchParams.get('cursor') ?? '';
            cursors.push(cursor);
            if (!cursor) data = page(history, { next_cursor: 'empty/+?' });
            else if (cursor === 'empty/+?') data = page([], { next_cursor: 'retry' });
            else if (retryAttempt++ === 0) {
              await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'History retry required' }) });
              return;
            } else data = page(laterHistory);
          } else if (url.pathname === '/api/config' || url.pathname === '/health') data = { demo_mode: false };
          await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
          return;
        }
        if (!['localhost', '127.0.0.1'].includes(url.hostname)) {
          await route.abort();
          return;
        }
        await route.continue();
      });

      await browserPage.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5221'}/actions`, { waitUntil: 'domcontentloaded', timeout: 90_000 });
      await browserPage.getByRole('button', { name: 'Action history', exact: true }).click();
      const machine = browserPage.getByRole('region', { name: 'Action time machine', exact: true });
      await machine.getByText('History retry required', { exact: false }).waitFor();
      expect(await machine.getByText('2 page(s) loaded automatically', { exact: false }).count()).toBe(1);
      await machine.getByRole('button', { name: 'Retry remaining history', exact: true }).click();
      await machine.getByText('3 page(s) loaded automatically', { exact: false }).waitFor();
      expect(cursors).toEqual(['', 'empty/+?', 'retry', 'retry']);

      expect(await browserPage.locator('html').getAttribute('data-theme')).toBe(colorScheme);
      expect(await machine.locator('.time-machine-calendar button').count()).toBe(7);
      await machine.getByRole('button', { name: 'Select 11 October 2026', exact: true }).click();
      expect(await machine.locator('.time-machine-date').textContent()).toContain('11 October 2026');
      await machine.getByRole('button', { name: 'Previous day', exact: true }).click();
      expect(await machine.locator('.time-machine-date').textContent()).toContain('10 October 2026');
      await machine.getByRole('button', { name: 'Next day', exact: true }).click();
      await machine.getByRole('button', { name: 'Latest recorded', exact: true }).click();
      expect(await machine.locator('.time-machine-date').textContent()).toContain('12 October 2026');

      const lanes = machine.locator('.time-machine-lane');
      expect(await lanes.count()).toBeGreaterThan(0);
      expect(await lanes.evaluateAll((items: HTMLElement[]) => items.every(item => item.querySelector('.time-machine-event') !== null))).toBe(true);
      expect(await machine.locator('.time-machine-lane-label[title*="resize-one"]').count()).toBe(1);
      await machine.getByRole('button', { name: 'Proposed day-12 2026-10-12 09:00:00 UTC', exact: true }).click();
      const evidence = machine.locator('[aria-label="Selected recorded event"]');
      expect(await evidence.textContent()).toContain('2026-10-12 09:00:00 UTC');
      expect(await evidence.textContent()).toContain('Standard_D4s_v4');
      expect(await evidence.textContent()).toContain('Standard_D2s_v4');
      expect(await evidence.evaluate((element: HTMLElement) => getComputedStyle(element).animationName)).toBe(reducedMotion === 'reduce' ? 'none' : 'time-machine-evidence-enter');

      expect(await machine.locator('.time-machine-cutoff').count()).toBe(await lanes.count());
      const selectedMarkerIsVisible = (element: HTMLElement) => {
        const track = element.querySelector('.time-machine-track')!;
        const marker = element.querySelector('.time-machine-event[aria-pressed="true"]')!;
        const label = element.querySelector('.time-machine-ticks > span')!;
        const markerRect = marker.getBoundingClientRect();
        return markerRect.left >= label.getBoundingClientRect().right && markerRect.right <= track.getBoundingClientRect().right + 1;
      };
      expect(await machine.evaluate(selectedMarkerIsVisible)).toBe(true);
      expect(await machine.evaluate((element: HTMLElement) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      expect(await browserPage.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth + 1)).toBe(true);
      const { fileURLToPath } = await import('node:url');
      const { mkdir } = await import('node:fs/promises');
      const screenshotDirectory = fileURLToPath(new URL('../../../.azure/ui-validation/', import.meta.url));
      await mkdir(screenshotDirectory, { recursive: true });
      await machine.screenshot({ path: `${screenshotDirectory}/action-time-machine-${name}.png` });

      const originalBackground = await machine.evaluate((element: HTMLElement) => getComputedStyle(element).getPropertyValue('--colorNeutralBackground1'));
      await machine.getByRole('button', { name: 'Open timeline fullscreen', exact: true }).click();
      const dialog = browserPage.getByRole('dialog', { name: 'Action time machine', exact: true });
      await dialog.waitFor();
      expect(await dialog.evaluate((element: HTMLElement) => getComputedStyle(element).getPropertyValue('--colorNeutralBackground1'))).toBe(originalBackground);
      expect(originalBackground.trim()).not.toBe('');
      expect(await dialog.evaluate((element: HTMLElement) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      expect(await dialog.locator('.time-machine-grid').evaluate((element: HTMLElement) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      expect(await dialog.evaluate(selectedMarkerIsVisible)).toBe(true);
      await dialog.getByRole('button', { name: 'Exit timeline fullscreen', exact: true }).focus();
      await browserPage.keyboard.press('Tab');
      expect(await dialog.evaluate((element: HTMLElement) => element.contains(document.activeElement))).toBe(true);
      await dialog.screenshot({ path: `${screenshotDirectory}/action-time-machine-fullscreen-${name}.png` });
      await browserPage.keyboard.press('Escape');
      await machine.waitFor();
      await browserPage.waitForFunction(() => document.activeElement?.getAttribute('aria-label') === 'Open timeline fullscreen');
      await browserPage.getByRole('button', { name: 'Review actions', exact: true }).click();
      expect(await machine.isVisible()).toBe(false);
      await browserPage.getByRole('button', { name: 'Action history', exact: true }).click();
      expect(await machine.locator('.time-machine-evidence').textContent()).toContain('2026-10-12 09:00:00 UTC');
      expect(cursors).toHaveLength(4);

      expect(errors).toEqual([]);
      expect(writes).toEqual([]);
      await browserPage.goto('about:blank');
    } finally {
      await browser.close();
    }
  }, 120_000);
});
