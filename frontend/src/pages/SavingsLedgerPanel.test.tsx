import { JSDOM } from 'jsdom';
import { act, createElement } from 'react';
import { createRoot } from 'react-dom/client';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';

const fixture = vi.hoisted(() => ({ summary: vi.fn(), list: vi.fn(), timeline: vi.fn().mockRejectedValue(new Error('Timeline unavailable')) }));
const authFixture = vi.hoisted(() => ({ user: { username: 'fixture-owner', user_id: 'fixture-owner', tenant_id: 'fixture-tenant' as string | null }, signedInWithEntra: true }));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => authFixture }));
vi.mock('../contexts/FeatureContext', async importOriginal => ({
  ...await importOriginal<typeof import('../contexts/FeatureContext')>(),
  useFeatures: () => ({ features: { action_center: true, weekly_insights: true, savings_ledger: true }, loading: false, failed: false }),
}));
vi.mock('../api/harisApi', () => ({ BASE_URL: 'http://localhost' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/harnessApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/harnessApi')>(),
  fetchDemoModeState: vi.fn().mockResolvedValue('live'),
  ledgerApi: { summary: fixture.summary, resourceTimeline: fixture.timeline }, actionsApi: { list: fixture.list },
}));
vi.mock('recharts', () => ({
  ResponsiveContainer: ({ children }: { children: React.ReactNode }) => createElement('div', null, children),
  BarChart: () => null, Bar: () => null, Cell: () => null, CartesianGrid: () => null,
  Legend: () => null, Tooltip: () => null, XAxis: () => null, YAxis: () => null,
}));
import SavingsLedgerPanel from './SavingsLedgerPanel';
import {
  EndpointUnavailableError,
  fetchDemoModeState,
  normalizeLedgerSummary,
  normalizeResourceTimelinePage,
  type ResourceTimelineEntry,
  type ResourceTimelinePage,
} from '../api/harnessApi';

function timelineEntry(id: string, overrides: Partial<ResourceTimelineEntry> = {}): ResourceTimelineEntry {
  return { kind: 'proposal', record: { id }, scope_kind: 'resource', events: [], event_at: '2026-10-01T06:00:00Z', timestamp_state: 'known',
    execution_state: 'completed', linked_action_state: 'not_applicable', conflicts: [], ...overrides };
}

function timelinePage(target: string, entries: ResourceTimelineEntry[], overrides: Partial<ResourceTimelinePage> = {}): ResourceTimelinePage {
  return { schema_version: 1, owner_id: 'fixture-owner', tenant_id: 'fixture-tenant', visibility_scope: 'owner_and_tenant',
    completeness: 'page_only_not_resource_wide', attribution: 'not_evaluated', order: 'record_type_then_id_not_chronology',
    conflict_detection_scope: 'page_and_referenced_actions', page_size: 100, scanned_count: entries.length, returned_count: entries.length,
    excluded_unscoped_count: 0, resources: entries.length ? [{ scope_kind: entries[0]?.scope_kind ?? 'resource', resource_key: target.toLowerCase(), display_resource_ids: [target],
      incarnation: 'unknown', partial: true, entries }] : [], invalid_resources: [], next_cursor: null, ...overrides };
}

const passwordScope = { tenant_id: null, visibility_scope: 'owner_only' as const };

function passwordTimelinePage(target: string, entries: ResourceTimelineEntry[], overrides: Partial<ResourceTimelinePage> = {}) {
  const ownerId = overrides.owner_id ?? 'fixture-owner';
  return timelinePage(target, entries.map(entry => ({ ...entry, record: { ...entry.record, owner_id: ownerId, tenant_id: null } })),
    { ...passwordScope, ...overrides });
}

async function mountLedger() {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
  for (const name of ['window', 'document', 'HTMLElement', 'Event', 'localStorage']) {
    Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
  }
  Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
  Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true, getComputedStyle: dom.window.getComputedStyle.bind(dom.window), requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout });
  window.matchMedia = vi.fn().mockReturnValue({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(createElement(MemoryRouter, null, createElement(SavingsLedgerPanel))));
  return { host, root };
}

describe('read-only resource timeline', () => {
  it('hides portfolio aggregates and retains returned evidence when summary coverage is partial', async () => {
    fixture.summary.mockReset().mockResolvedValue({
      estimated_monthly_savings: 100,
      realized_monthly_savings: 25,
      currency: 'USD',
      items: [{
        id: 'ledger-entry',
        action_id: 'resize-action',
        target: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm',
        estimated_monthly_savings: 50,
        realized_monthly_savings: 25,
        attribution_status: 'attributed',
        verification_method: 'azure_cost_management_resource_id',
        verification_window_days: 7,
        raw: {},
      }],
      summary_complete: false,
      summary_record_limit_per_type: 500,
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Evidence status');
      expect(host.textContent).toContain('Qualified observed comparison');
      expect(host.textContent).toContain('Portfolio totals are unavailable');
      expect(host.textContent).toContain('500-record limit');
      expect(host.querySelector('.panel-grid')).toBeNull();
      expect(host.querySelector('.ledger-realization')).toBeNull();
      expect(host.querySelector('.ledger-breakdown')).toBeNull();
      expect(host.textContent).toContain('Returned measurement records');
      expect(host.querySelectorAll('.panel-stat__label')).toHaveLength(0);
      expect(host.textContent).not.toContain('Attribution rate');
      expect(host.textContent).not.toContain('Attributed monthly savings');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('withholds portfolio totals when an older backend omits summary completeness', async () => {
    fixture.summary.mockReset().mockResolvedValue({
      estimated_monthly_savings: 100,
      realized_monthly_savings: 25,
      currency: 'USD',
      items: [],
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Portfolio totals are unavailable');
      expect(host.textContent).toContain('did not report summary completeness');
      expect(host.querySelector('.panel-grid')).toBeNull();
      expect(host.querySelector('.ledger-realization')).toBeNull();
      expect(host.querySelector('.ledger-breakdown')).toBeNull();
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('shows tenantless password coverage through cursor exhaustion and rejects changed page scope without merging', async () => {
    authFixture.user.tenant_id = null;
    authFixture.signedInWithEntra = false;
    const target = '/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/RG/providers/Microsoft.Compute/virtualMachines/VM';
    const cursor = 'opaque-cursor-'.padEnd(16384, 'x');
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 6, realized_monthly_savings: 0, currency: 'USD', items: [], summary_complete: true });
    fixture.list.mockResolvedValue([]);
    fixture.timeline.mockReset().mockResolvedValueOnce(passwordTimelinePage(target, [timelineEntry('password-record')], { next_cursor: cursor }))
      .mockResolvedValueOnce(timelinePage(target, [timelineEntry('entra-record')]))
      .mockResolvedValueOnce(passwordTimelinePage(target, []));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Owner-only coverage of tenantless records; tenant-scoped records excluded');
      expect(host.textContent).not.toContain('within your tenant');
      await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === 'Load more')!.click());
      expect(fixture.timeline).toHaveBeenLastCalledWith(cursor);
      expect(host.textContent).toContain('Timeline visibility scope changed between pages');
      expect(host.querySelectorAll('.ledger-timeline-entry')).toHaveLength(1);
      expect(host.textContent).not.toContain('entra-record');
      await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === 'Load more')!.click());
      expect(host.textContent).toContain('2 page(s) loaded');
      expect(host.textContent).toContain('End of owner-visible pages');
      expect(host.textContent).toContain('Owner-only coverage of tenantless records');
      expect(host.textContent).toContain('not resource-wide');
      expect(host.textContent).toContain('Resource incarnation: unknown');
      expect(host.textContent).toContain('Resource-wide completeness remains unknown');
      expect(host.textContent).not.toContain('Timeline visibility scope changed');
    } finally {
      await act(async () => root.unmount());
      host.remove();
      authFixture.user.tenant_id = 'fixture-tenant';
      authFixture.signedInWithEntra = true;
    }
  });

  it.each([
    { tenant_id: null, visibility_scope: undefined },
    { tenant_id: undefined, visibility_scope: 'owner_only' },
    { tenant_id: null, visibility_scope: 'owner_and_tenant' },
    { tenant_id: 'fixture-tenant', visibility_scope: 'owner_only' },
  ])('does not invent coverage for incomplete or invalid scope $visibility_scope/$tenant_id', async scope => {
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 6, realized_monthly_savings: 0, currency: 'USD', items: [], summary_complete: true });
    fixture.list.mockResolvedValue([]);
    fixture.timeline.mockReset().mockResolvedValueOnce(timelinePage('target', [timelineEntry('untrusted')], scope as Partial<ResourceTimelinePage>));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('missing or invalid visibility scope');
      expect(host.textContent).toContain('Coverage not yet available');
      expect(host.textContent).not.toContain('Owner-visible coverage within your tenant');
      expect(host.textContent).not.toContain('Owner-only coverage of tenantless records');
      expect(host.querySelectorAll('.ledger-timeline-entry')).toHaveLength(0);
      expect(host.textContent).toContain('Recent measured results');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('discards previous actual user pages and pending responses on identity change and unmount', async () => {
    const target = '/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/RG/providers/Microsoft.Compute/virtualMachines/VM';
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 6, realized_monthly_savings: 0, currency: 'USD', items: [], summary_complete: true });
    fixture.list.mockResolvedValue([]);
    let resolveOld!: (page: ResourceTimelinePage) => void;
    let resolveUnmounted!: (page: ResourceTimelinePage) => void;
    fixture.timeline.mockReset().mockResolvedValueOnce(timelinePage(target, [timelineEntry('old-user')], { next_cursor: 'old-next' }))
      .mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveOld = resolve; }))
      .mockResolvedValueOnce(passwordTimelinePage(target, [timelineEntry('new-user')], { owner_id: 'new-owner', next_cursor: 'new-next' }))
      .mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveUnmounted = resolve; }));
    const { host, root } = await mountLedger();
    let unmounted = false;
    try {
      await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === 'Load more')!.click());
      authFixture.user = { username: 'new-user', user_id: 'new-owner', tenant_id: null };
      authFixture.signedInWithEntra = false;
      await act(async () => root.render(createElement(MemoryRouter, null, createElement(SavingsLedgerPanel))));
      await act(async () => resolveOld(timelinePage(target, [timelineEntry('late-old-user')])));
      expect(host.querySelectorAll('.ledger-timeline-entry')).toHaveLength(1);
      expect(host.querySelector('.ledger-timeline-resource')?.textContent).toContain('new-user');
      expect(host.textContent).not.toContain('old-user');
      expect(host.textContent).not.toContain('scope changed');
      expect(host.textContent).toContain('Owner-only coverage of tenantless records');
      await act(async () => [...host.querySelectorAll('button')].find(button => button.textContent === 'Load more')!.click());
      await act(async () => root.unmount());
      unmounted = true;
      await act(async () => resolveUnmounted(passwordTimelinePage(target, [timelineEntry('late-unmounted-user')], { owner_id: 'new-owner' })));
      expect(host.childElementCount).toBe(0);
    } finally {
      if (!unmounted) await act(async () => root.unmount());
      host.remove();
      authFixture.user = { username: 'fixture-owner', user_id: 'fixture-owner', tenant_id: 'fixture-tenant' };
      authFixture.signedInWithEntra = true;
    }
  });

  it('renders subscription-scoped reservation records as subscription history', async () => {
    const subscription = '/subscriptions/00000000-0000-0000-0000-000000000001';
    const reservation = timelineEntry('reservation', { record: { id: 'reservation', type: 'buy_reservation', target: subscription }, execution_state: 'not_applicable' });
    const response = normalizeResourceTimelinePage({ ...timelinePage(subscription, []), resources: [{ scope_kind: 'subscription', resource_key: subscription, display_resource_ids: [subscription], incarnation: 'unknown', partial: true, entries: [reservation] }], returned_count: 1, scanned_count: 1 });
    expect(response.resources[0].scope_kind).toBe('subscription');
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 0, realized_monthly_savings: 0, currency: 'USD', items: [], summary_complete: true });
    fixture.list.mockResolvedValue([]);
    fixture.timeline.mockReset().mockResolvedValue(response);
    const { host, root } = await mountLedger();
    try {
      expect(host.querySelector('.ledger-timeline-resource')?.textContent).toContain('Scope: Subscription');
      expect(host.querySelector('.ledger-timeline-resource')?.textContent).toContain('Partial owner-visible subscription history');
      expect(host.textContent).toContain('reservation');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('merges case variants, retains uncertainty and invalid IDs, retries empty pages, and isolates refresh from stale load more', async () => {
    const target = '/subscriptions/00000000-0000-0000-0000-000000000001/resourceGroups/RG/providers/Microsoft.Compute/virtualMachines/VM';
    const early = timelineEntry('early');
    const late = timelineEntry('measurement', { kind: 'ledger', record: { id: 'measurement', action_id: 'late', currency: 'USD',
      estimated_monthly_savings_usd: '72.25', realized_monthly_savings_usd: -28 }, event_at: '2026-10-03T06:00:00Z', linked_action_state: 'available' });
    const unknown = timelineEntry('unknown', { event_at: null, timestamp_state: 'missing', execution_state: 'unknown',
      linked_action_state: 'unresolved', conflicts: [
        { action_id: 'available-ref', resolution: 'available', reason: null },
        { action_id: 'third-unresolved-ref', resolution: 'unresolved', reason: 'lookup_budget_exhausted' },
      ] });
    const invalid = timelineEntry('bad-id', { record: { id: 'bad-id', target_resource_id: 'not-an-arm-id' }, event_at: 'garbage', timestamp_state: 'invalid' });
    const first = timelinePage(target, [late, unknown, early], { next_cursor: 'empty', invalid_resources: [{ reason: 'invalid_full_vm_arm_id', entry: invalid }] });
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 6, realized_monthly_savings: 0, currency: 'USD', items: [], summary_complete: true });
    fixture.list.mockResolvedValue([]);
    fixture.timeline.mockReset().mockResolvedValueOnce(first).mockRejectedValueOnce(new Error('Temporary page failure'))
      .mockResolvedValueOnce(timelinePage(target, [], { next_cursor: 'duplicate' }))
      .mockResolvedValueOnce(timelinePage(target.toUpperCase(), [early, timelineEntry('next')], { next_cursor: 'delayed' }));
    const { host, root } = await mountLedger();
    const click = async (text: string) => {
      const button = [...host.querySelectorAll('button')].find(candidate => candidate.textContent === text)!;
      expect(button).toBeTruthy();
      await act(async () => button.click());
    };
    try {
      expect([...host.querySelectorAll('[aria-label="Known event times"] > li')].map(entry => entry.querySelector('a')?.textContent)).toEqual(['early', 'late']);
      expect(host.querySelector('[aria-label="Unknown event times"]')?.textContent).toContain('unknown');
      expect(host.textContent).toContain('third-unresolved-ref: Not resolved (lookup budget exhausted)');
      expect(host.textContent).toContain('available-ref: Available');
      expect(host.textContent).toContain('Raw observed monthly delta (realized_monthly_savings_usd): -28 USD');
      expect(host.textContent).toContain('Raw estimated monthly savings (estimated_monthly_savings_usd): 72.25 USD');
      expect(host.textContent).toContain('Invalid scope IDs');
      expect(host.textContent).toContain('not-an-arm-id');
      expect(host.textContent).toContain('Owner-visible coverage within your tenant only');
      await click('Load more');
      expect(host.textContent).toContain('Temporary page failure');
      await click('Load more');
      expect(fixture.timeline).toHaveBeenLastCalledWith('empty');
      await click('Load more');
      expect(host.querySelectorAll('.ledger-timeline-resource')).toHaveLength(1);
      expect(host.querySelectorAll('.ledger-timeline-resource .ledger-timeline-entry')).toHaveLength(4);
      expect(host.textContent).toContain(target.toUpperCase());
      let resolveStale!: (page: ResourceTimelinePage) => void;
      fixture.timeline.mockImplementationOnce(() => new Promise<ResourceTimelinePage>(resolve => { resolveStale = resolve; }))
        .mockResolvedValueOnce(timelinePage(target, [timelineEntry('fresh')]));
      await click('Load more');
      await click('Refresh');
      await act(async () => resolveStale(timelinePage(target, [timelineEntry('stale')])));
      expect(host.querySelectorAll('.ledger-timeline-resource .ledger-timeline-entry')).toHaveLength(1);
      expect(host.querySelector('.ledger-timeline-resource')?.textContent).toContain('fresh');
      expect(host.querySelector('.ledger-timeline-resource')?.textContent).not.toContain('stale');
      expect(host.textContent).toContain('Resource-wide completeness remains unknown');
      expect(host.querySelectorAll('button')).toHaveLength(1);
      fixture.timeline.mockRejectedValueOnce(new EndpointUnavailableError('/api/actions/ledger/resource-timeline'));
      await click('Refresh');
      expect(host.textContent).toContain('Resource timeline partially available');
      expect(host.textContent).toContain('not available on the connected backend yet');
      expect(host.textContent).toContain('Recent measured results');
      expect(host.querySelector('.ledger-summary-band')).not.toBeNull();
      expect(host.querySelectorAll('.panel-stat__value')[0].textContent).toContain('$6');
      expect(host.querySelectorAll('.ledger-timeline-entry')).toHaveLength(0);
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});

describe('ledger attribution presentation', () => {
  it('renders a compact three-KPI hierarchy with one visual and disclosed technical evidence', async () => {
    const proposals = [110, 90, 70, 50, 30].map((amount, index) => ({
      id: `estimate-${index}`,
      type: 'vm_resize',
      target: `/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-${index}`,
      current: {},
      proposed: { vm_size: 'Standard_D4s_v5' },
      estimated_monthly_savings: amount,
      currency: 'USD',
      risk: 'low',
      blast_radius: [],
      status: 'proposed',
      policy_decision: 'allowed',
      policy_reasons: [],
      raw: {},
    }));
    fixture.summary.mockReset().mockResolvedValue({
      estimated_monthly_savings: 350,
      realized_monthly_savings: 0,
      currency: 'USD',
      summary_complete: true,
      proposal_count: 5,
      verified_action_count: 1,
      items: [{ id: 'measurement-0', action_id: 'action-0', target: proposals[0].target,
        estimated_monthly_savings: 110, realized_monthly_savings: -5, attribution_status: 'attributed',
        verification_method: 'azure_cost_management_resource_id', verification_window_days: 7,
        verified_at: '2026-10-11T06:00:00Z', raw: {} }],
      estimate_proposals: proposals,
    });
    fixture.list.mockReset().mockResolvedValue(proposals);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.querySelectorAll('.panel-stat')).toHaveLength(3);
      expect(host.querySelector('.ledger-breakdown')).toBeNull();
      expect(host.querySelectorAll('.panel-stat__label')).toHaveLength(3);
      expect(host.textContent).not.toContain('Other proposals');
      expect(host.querySelector('.ledger-results-heading a')?.getAttribute('href')).toBe('/actions');
      expect(host.querySelector('.ledger-results-heading')?.textContent).toContain('Review proposals in Action Center');
      expect(host.querySelectorAll('.ledger-visual')).toHaveLength(1);
      expect(host.querySelectorAll('.ledger-donut')).toHaveLength(1);
      expect(host.querySelectorAll('.ledger-donut svg')).toHaveLength(1);
      expect(host.querySelectorAll('.ledger-result-card')).toHaveLength(1);
      expect(host.querySelectorAll('.ledger-evidence')).toHaveLength(1);
      expect(host.querySelector('.ledger-evidence')?.hasAttribute('open')).toBe(false);
      expect(host.querySelector('.ledger-evidence > summary')?.textContent).toBe('Evidence, scope & methodology');
      expect(host.querySelector('#observed-cost-chart')).toBeNull();
      expect(host.querySelector('.ledger-about')?.textContent).toContain('not invoice-reconciled savings');
      expect(host.textContent).not.toContain('US$404');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('preserves conflicted observations, displays attribution warning and selected estimate scenario', async () => {
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'Event', 'localStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true, getComputedStyle: dom.window.getComputedStyle.bind(dom.window), requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout });
    window.matchMedia = vi.fn().mockReturnValue({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
    const proposal = { id: 'second', type: 'vm_resize', target: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/VMDEMO',
      current: {}, proposed: {}, estimated_monthly_savings: 6, currency: 'USD', risk: 'medium', blast_radius: [],
      status: 'verified', policy_decision: 'require_approval', policy_reasons: [], raw: {} };
    fixture.list.mockResolvedValue([{ ...proposal, id: 'first', estimated_monthly_savings: 72 }, proposal]);
    fixture.summary.mockResolvedValue({ estimated_monthly_savings: 6, realized_monthly_savings: 0, currency: 'USD', summary_complete: true,
      verified_action_count: 2, unique_measured_resource_count: 1, attribution_conflict_count: 2, provisional_entry_count: 0,
      excluded_estimate_count: 1, estimate_proposals: [proposal], items: ['first', 'second'].map(actionId => ({
        id: actionId, action_id: actionId, target: proposal.target, estimated_monthly_savings: 6, realized_monthly_savings: -28,
        attribution_status: 'conflict', conflicting_action_ids: [actionId === 'first' ? 'second' : 'first'], raw: {
          before_start: '2026-01-01', before_end: '2026-01-08', after_start: '2026-01-09', after_end: '2026-01-16',
        },
      })) });
    const host = document.createElement('div');
    document.body.append(host);
    const root = createRoot(host);
    try {
      await act(async () => root.render(createElement(MemoryRouter, null, createElement(SavingsLedgerPanel))));
      expect(host.textContent).toContain('2 overlapping measurements');
      expect(host.textContent).toContain('2 measured actions across 1 unique resources');
      expect(host.querySelector('.ledger-breakdown')).toBeNull();
      expect(host.querySelector('.ledger-about')?.textContent).toContain('Alternatives and compatible interventions are not automatically additive.');
      expect(host.querySelectorAll('.panel-table tbody tr')).toHaveLength(2);
      expect(host.querySelectorAll('.panel-table tbody tr:first-child td[data-label]')).toHaveLength(9);
      expect(host.querySelector('[aria-label="Measurement history"]')?.getAttribute('tabindex')).toBe('0');
      expect(host.textContent).toContain('Measured actions');
      expect(host.textContent).toContain('Difference vs estimate');
      expect(host.textContent).toContain('Observed cost increase');
      expect(host.textContent).toContain('Conflicts: second');
      expect(host.textContent).toContain('2026-01-16');
      expect(host.querySelectorAll('.panel-stat__value')[1].textContent).toContain('$0');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});

describe('Savings Ledger reliability states', () => {
  const completeSummary = {
    estimated_monthly_savings: 100,
    realized_monthly_savings: 25,
    currency: 'USD',
    items: [],
    items_status: 'available' as const,
    summary_complete: true,
    proposal_count: 0,
  };

  it('rejects malformed timeline arrays at the API boundary and renders the explicit error without crashing', async () => {
    const malformed = { ...timelinePage('/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm', []), resources: {} };
    expect(() => normalizeResourceTimelinePage(malformed)).toThrow('resourceTimeline.resources must be an array');
    fixture.summary.mockReset().mockResolvedValue(completeSummary);
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockImplementation(() => Promise.resolve(normalizeResourceTimelinePage(malformed)));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Resource timeline partially available');
      expect(host.textContent).toContain('resourceTimeline.resources must be an array');
      expect(host.textContent).toContain('$100');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('retains summary totals while exposing failed legacy ledger-entry retrieval as partial', async () => {
    const summary = await normalizeLedgerSummary({
      estimated_monthly_savings: 100,
      realized_monthly_savings: 25,
      currency: 'USD',
      summary_complete: true,
      proposal_count: 0,
    }, async () => {
      throw new Error('Ledger entry endpoint failed');
    });
    expect(summary.items_status).toBe('partial');
    expect(summary.items_error).toContain('Ledger entry endpoint failed');
    fixture.summary.mockReset().mockResolvedValue(summary);
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Ledger entries are partially available');
      expect(host.textContent).toContain('empty detail list is not evidence');
      expect(host.textContent).toContain('Verified result details unavailable');
      expect(host.textContent).not.toContain('No verified results yet');
      expect(host.textContent).toContain('$100');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('loads legacy ledger entries when an embedded items array is empty without authoritative zero proof', async () => {
    const loadEntries = vi.fn().mockResolvedValue({
      entries: [{
        id: 'legacy-measurement',
        action_id: 'legacy-action',
        estimated_monthly_savings: 80,
        realized_monthly_savings: 20,
      }],
    });
    const summary = await normalizeLedgerSummary({
      estimated_monthly_savings: 80,
      realized_monthly_savings: 20,
      currency: 'USD',
      items: [],
    }, loadEntries);

    expect(loadEntries).toHaveBeenCalledOnce();
    expect(summary.items).toHaveLength(1);
    expect(summary.items[0]?.id).toBe('legacy-measurement');
    expect(summary.items_status).toBe('available');
  });

  it('accepts an empty embedded items array when complete summary metadata proves zero measurements', async () => {
    const loadEntries = vi.fn();
    const summary = await normalizeLedgerSummary({
      estimated_monthly_savings: 0,
      realized_monthly_savings: 0,
      currency: 'USD',
      items: [],
      summary_complete: true,
      verified_action_count: 0,
    }, loadEntries);

    expect(loadEntries).not.toHaveBeenCalled();
    expect(summary.items).toEqual([]);
    expect(summary.items_status).toBe('available');
  });

  it('renders unknown demo provenance instead of silently treating failed probes as live', async () => {
    vi.mocked(fetchDemoModeState).mockResolvedValueOnce('unknown');
    fixture.summary.mockReset().mockResolvedValue(completeSummary);
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Data provenance could not be verified');
      expect(host.textContent).not.toContain('Demo mode:');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('keeps an explicit demo probe authoritative over generic non-empty provenance', async () => {
    vi.mocked(fetchDemoModeState).mockResolvedValueOnce('demo');
    fixture.summary.mockReset().mockResolvedValue({
      ...completeSummary,
      provenance: { source: 'savings_ledger' },
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Demo mode:');
      expect(host.textContent).not.toContain('Data provenance could not be verified');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('keeps zero-baseline realization neutral and avoids a misleading percentage', async () => {
    fixture.summary.mockReset().mockResolvedValue({
      ...completeSummary,
      estimated_monthly_savings: 0,
      realized_monthly_savings: 25,
      verified_action_count: 1,
      items: [{
        id: 'zero-baseline-result',
        action_id: 'zero-baseline-result',
        estimated_monthly_savings: 0,
        realized_monthly_savings: 25,
        attribution_status: 'attributed',
        raw: {},
      }],
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Baseline unavailable');
      expect(host.textContent).not.toContain('0%');
      expect(host.querySelector('.ledger-donut--empty')).not.toBeNull();
      expect(host.querySelector<SVGCircleElement>('.ledger-donut-value')?.style.strokeDasharray).toBe('0 100');
      expect(host.querySelector('.ledger-donut')?.getAttribute('aria-label')).toContain('baseline unavailable');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('reports realization above 100 percent while constraining only the visual track', async () => {
    fixture.summary.mockReset().mockResolvedValue({
      ...completeSummary,
      estimated_monthly_savings: 100,
      realized_monthly_savings: 150,
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockResolvedValue(timelinePage('/subscriptions/sub', []));
    const { host, root } = await mountLedger();
    try {
      expect(host.querySelector('.ledger-donut-label')?.textContent).toContain('150%');
      expect(host.querySelector<SVGCircleElement>('.ledger-donut-value')?.style.strokeDasharray).toBe('100 100');
      expect(host.querySelector('.ledger-donut')?.getAttribute('aria-label')).toContain('150 percent');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('surfaces timeline errors in the top-level alert instead of hiding them in a collapsed section', async () => {
    fixture.summary.mockReset().mockResolvedValue({ ...completeSummary, items: [] });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline fetch failed'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Resource timeline partially available: Timeline fetch failed');
      expect(host.textContent).toContain('Existing savings measurements are unchanged');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('renders negative qualified savings as an observed cost increase, never pending', async () => {
    fixture.summary.mockReset().mockResolvedValue({
      ...completeSummary,
      realized_monthly_savings: -40,
      verified_action_count: 1,
      items: [{
        id: 'negative-result',
        action_id: 'negative-result',
        estimated_monthly_savings: 100,
        realized_monthly_savings: -40,
        attribution_status: 'attributed',
        raw: {},
      }],
    });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('Observed cost increase');
      expect(host.textContent).not.toContain('Verification pending');
      expect(host.querySelector('.ledger-donut--adverse')?.getAttribute('aria-label')).toContain('Observed cost increase');
      expect(host.querySelector<SVGCircleElement>('.ledger-donut-value')?.style.strokeDasharray).toBe('100 100');
      expect(host.querySelector('[role="meter"]')).toBeNull();
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('formats the gauge heading with the normalized EUR code instead of hard-coding US dollars', async () => {
    fixture.summary.mockReset().mockResolvedValue({ ...completeSummary, currency: 'EUR' });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.querySelector('.ledger-visual')?.textContent).toContain('EUR qualified monthly comparison');
      expect(host.querySelector('.ledger-visual')?.textContent).not.toContain('US$');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('uses the unambiguous CAD code in the gauge heading', async () => {
    fixture.summary.mockReset().mockResolvedValue({ ...completeSummary, currency: 'cad' });
    fixture.list.mockReset().mockResolvedValue([]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.querySelector('.ledger-visual')?.textContent).toContain('CAD qualified monthly comparison');
      expect(host.querySelector('.ledger-visual')?.textContent).not.toContain('$ qualified');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });

  it('discloses a partial awaiting-verification count when the proposal list cannot prove completeness', async () => {
    fixture.summary.mockReset().mockResolvedValue({ ...completeSummary, proposal_count: 10 });
    fixture.list.mockReset().mockResolvedValue([{
      id: 'executed-action',
      type: 'vm_resize',
      target: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm',
      current: {},
      proposed: {},
      estimated_monthly_savings: 10,
      currency: 'USD',
      risk: 'low',
      blast_radius: [],
      status: 'executed',
      policy_decision: 'allow',
      policy_reasons: [],
      raw: {},
    }]);
    fixture.timeline.mockReset().mockRejectedValue(new Error('Timeline unavailable'));
    const { host, root } = await mountLedger();
    try {
      expect(host.textContent).toContain('At least 1 executed action awaiting measurement');
      expect(host.textContent).toContain('proposal list is partial or capped');
      expect(host.textContent).not.toContain('1 executed action awaiting measurement. Observed');
    } finally {
      await act(async () => root.unmount());
      host.remove();
    }
  });
});

const browserModule = process.env.HARIS_TEST_BROWSER_MODULE;
describe.skipIf(!browserModule)('responsive ledger browser checks', () => {
  it.each([
    { name: 'wide-desktop-light', width: 1920, height: 1080, colorScheme: 'light' },
    { name: 'desktop-light', width: 1440, height: 900, colorScheme: 'light' },
    { name: 'desktop-dark', width: 1440, height: 900, colorScheme: 'dark' },
    { name: 'tablet-light', width: 768, height: 1024, colorScheme: 'light' },
    { name: 'mobile-light', width: 390, height: 844, colorScheme: 'light' },
    { name: 'small-mobile-dark', width: 320, height: 740, colorScheme: 'dark' },
  ] as const)('contains long measurement evidence at $name', async ({ name, width, height, colorScheme }) => {
    const { chromium } = await import(/* @vite-ignore */ browserModule!);
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    try {
      const page = await browser.newPage({ viewport: { width, height }, colorScheme, reducedMotion: 'reduce' });
      await page.addInitScript(() => localStorage.setItem('haris_tour_seen', 'true'));
      const errors: string[] = [];
      const writes: string[] = [];
      page.on('pageerror', (error: Error) => errors.push(error.message));
      const target = `/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/long-resource-group-${'x'.repeat(50)}/providers/Microsoft.Compute/virtualMachines/long-resource-name-${'y'.repeat(50)}`;
      const ids = ['e61e7ff2cfe745a5b9d0fa1d244637e1', '4fcc0f9bc25b47bfb4f0588e4339226d'];
      const proposal = { id: ids[1], type: 'vm_resize', target_resource_id: target, estimated_monthly_savings_usd: 6,
        status: 'verified', payload_valid: true, currency: 'USD' };
      const summary = { estimated_monthly_savings_usd: 6, realized_monthly_savings_usd: 0, currency: 'USD', summary_complete: true,
        verified_action_count: 2, proposal_count: 2, unique_measured_resource_count: 1, attribution_conflict_count: 2,
        excluded_estimate_count: 1, estimate_proposals: [proposal], items: ids.map((id, index) => ({
          id, action_id: id, target_resource_id: target, estimated_monthly_savings_usd: index === 0 ? 72 : 6,
          realized_monthly_savings_usd: index === 0 ? -9 : -28, attribution_status: 'conflict',
          conflicting_action_ids: ids.filter(other => other !== id), verification_method: 'azure_cost_management_resource_id',
          verification_window_days: index === 0 ? 7 : 1, verified_at: '2026-10-11T06:00:00Z',
          before_start: '2026-09-25T20:44:19.510791Z', before_end: '2026-10-02T20:44:19.510791Z',
          after_start: '2026-10-02T20:44:19.510791Z', after_end: '2026-10-09T20:44:19.510791Z',
        })) };
      const initialTimeline = passwordTimelinePage(target, [timelineEntry('measurement', { kind: 'ledger', record: { id: 'measurement', action_id: ids[1],
        estimated_monthly_savings_usd: '6.25', realized_monthly_savings_usd: -28, currency: 'USD' },
        event_at: '2026-10-03T06:00:00Z', linked_action_state: 'available' }),
        timelineEntry(ids[0]), timelineEntry('unknown-time', { event_at: null, timestamp_state: 'missing', execution_state: 'unknown',
          linked_action_state: 'unresolved', conflicts: [{ action_id: 'third-reference-long-id', resolution: 'unresolved', reason: 'missing_or_out_of_scope' },
            { action_id: ids[0], resolution: 'available', reason: null }] })],
        { next_cursor: 'empty cursor/+?', invalid_resources: [{ reason: 'invalid_full_vm_arm_id', entry: timelineEntry('invalid-id', {
          record: { id: 'invalid-id', target_resource_id: 'invalid-short-id', owner_id: 'fixture-owner', tenant_id: null }, event_at: null, timestamp_state: 'invalid' }) }] });
      const timelineRequests: string[] = [];
      let duplicateAttempts = 0;
      await page.route('**/*', async (route: {
        request(): { url(): string; method(): string };
        fulfill(options: { contentType: string; body: string; status?: number }): Promise<void>;
        continue(): Promise<void>; abort(): Promise<void>;
      }) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/env-config.js') {
          await route.fulfill({ contentType: 'application/javascript', body: 'window._env_={VITE_AUTH_MODE:"password"};' });
          return;
        }
        if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
          if (route.request().method() !== 'GET') writes.push(url.pathname);
          let data: unknown = {};
          if (url.pathname === '/api/auth/check') data = { authenticated: true, user: { username: 'fixture-user', user_id: 'fixture-owner', tenant_id: null } };
          else if (url.pathname === '/api/auth/me') data = { username: 'fixture-user', user_id: 'fixture-owner', tenant_id: null };
          else if (url.pathname === '/api/auth/capabilities') data = { features: { action_center: true, weekly_insights: true, savings_ledger: true } };
          else if (url.pathname === '/api/actions/ledger/summary') data = summary;
          else if (url.pathname === '/api/actions/ledger/resource-timeline') {
            expect(url.searchParams.get('page_size')).toBe('100');
            const cursor = url.searchParams.get('cursor') ?? '';
            timelineRequests.push(cursor);
            if (!cursor) data = initialTimeline;
            else if (cursor === 'empty cursor/+?') data = passwordTimelinePage(target, [], { next_cursor: 'duplicates' });
            else if (++duplicateAttempts === 1) {
              await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'Timeline page temporarily unavailable' }) });
              return;
            } else data = passwordTimelinePage(target.toUpperCase(), [timelineEntry(ids[0]), timelineEntry('next-page-action')]);
          }
          else if (url.pathname === '/api/actions') data = { proposals: [proposal] };
          else if (url.pathname === '/api/config' || url.pathname === '/health') data = { demo_mode: false };
          await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
          return;
        }
        if (!['127.0.0.1', 'localhost'].includes(url.hostname)) { await route.abort(); return; }
        await route.continue();
      });
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5207'}/savings`, { waitUntil: 'domcontentloaded', timeout: 90_000 });
      await page.getByText('2 overlapping measurements', { exact: false }).waitFor();
      expect(await page.locator('html').getAttribute('data-theme')).toBe(colorScheme);
      expect(await page.locator('.ledger-measurements tbody tr').count()).toBe(2);
      expect(await page.locator('.ledger-technical[open]').count()).toBe(0);
      expect(await page.locator('.ledger-summary-band .panel-stat').count()).toBe(3);
      expect(await page.locator('.ledger-visual').count()).toBe(1);
      expect(await page.locator('.ledger-result-card').count()).toBe(2);
      await page.getByText('Evidence, scope & methodology', { exact: true }).click();
      const timeline = page.getByRole('region', { name: 'Resource timeline', exact: true });
      await timeline.getByText('third-reference-long-id: Not resolved', { exact: false }).waitFor();
      expect(await timeline.locator('.ledger-timeline-resource').count()).toBe(1);
      expect(await timeline.locator('[aria-label="Known event times"] > li a').allTextContents()).toEqual([ids[0], ids[1]]);
      expect(await timeline.locator('[aria-label="Unknown event times"]').textContent()).toContain('unknown-time');
      expect(await timeline.textContent()).toContain('invalid-short-id');
      expect(await timeline.textContent()).toContain('Raw observed monthly delta (realized_monthly_savings_usd): -28 USD');
      expect(await timeline.textContent()).toContain('Owner-only coverage of tenantless records; tenant-scoped records excluded');
      expect(await timeline.textContent()).not.toContain('within your tenant');
      await timeline.getByRole('button', { name: 'Load more', exact: true }).click();
      await page.waitForFunction(() => document.querySelector('.ledger-timeline')?.textContent?.includes('2 page(s) loaded'));
      await timeline.getByRole('button', { name: 'Load more', exact: true }).click();
      await timeline.getByText('Timeline page temporarily unavailable', { exact: false }).waitFor();
      await timeline.getByRole('button', { name: 'Load more', exact: true }).click();
      await timeline.getByText('End of owner-visible pages.', { exact: false }).waitFor();
      expect(await timeline.locator('.ledger-timeline-resource').count()).toBe(1);
      expect(await timeline.locator('.ledger-timeline-resource .ledger-timeline-entry').count()).toBe(4);
      expect(await timeline.textContent()).toContain(target.toUpperCase());
      expect(await timeline.textContent()).toContain('not resource-wide');
      expect(await timeline.textContent()).toContain('Owner-only coverage of tenantless records');
      expect(await timeline.textContent()).toContain('Resource incarnation: unknown');
      expect(await timeline.locator('a[href="/actions?proposal=next-page-action"]').count()).toBe(1);
      await timeline.locator('summary').first().click();
      await timeline.scrollIntoViewIfNeeded();
      const timelineWidth = await timeline.evaluate((element: HTMLElement) => ({
        scroll: element.scrollWidth,
        client: element.clientWidth,
        overflowing: [...element.querySelectorAll<HTMLElement>('*')]
          .filter(child => child.scrollWidth > child.clientWidth + 1)
          .map(child => ({ tag: child.tagName, className: child.className, scroll: child.scrollWidth, client: child.clientWidth, text: child.textContent?.slice(0, 100) })),
      }));
      expect(timelineWidth.scroll <= timelineWidth.client + 1, JSON.stringify(timelineWidth)).toBe(true);
      await page.getByRole('button', { name: 'Refresh savings ledger', exact: true }).click();
      await page.getByText('Evidence, scope & methodology', { exact: true }).waitFor();
      await page.getByText('Evidence, scope & methodology', { exact: true }).click();
      await timeline.getByRole('button', { name: 'Load more', exact: true }).waitFor();
      expect(await timeline.locator('.ledger-timeline-resource .ledger-timeline-entry').count()).toBe(3);
      expect(timelineRequests).toEqual(['', 'empty cursor/+?', 'duplicates', 'duplicates', '']);
      const warning = page.locator('.savings-ledger-page > .fui-MessageBar').last();
      expect(await warning.evaluate((element: HTMLElement) => {
        const bounds = element.getBoundingClientRect();
        const body = element.querySelector('.fui-MessageBarBody')!.getBoundingClientRect();
        return body.bottom <= bounds.bottom + 1 && body.top >= bounds.top - 1;
      })).toBe(true);
      const { mkdir } = await import('node:fs/promises');
      const { fileURLToPath } = await import('node:url');
      const screenshotDirectory = fileURLToPath(new URL('../../../.azure/ui-validation/', import.meta.url));
      await mkdir(screenshotDirectory, { recursive: true });
      await page.screenshot({ path: `${screenshotDirectory}/ledger-${name}-overview.png` });
      await timeline.scrollIntoViewIfNeeded();
      await page.screenshot({ path: `${screenshotDirectory}/ledger-${name}-timeline.png` });
      await page.getByText('Evidence windows', { exact: true }).first().click();
      await page.locator('.ledger-measurements').scrollIntoViewIfNeeded();
      const sizes = await page.evaluate(() => {
        const panel = document.querySelector('.savings-ledger-page') as HTMLElement;
        const row = document.querySelector('.ledger-measurements td') as HTMLElement;
        const overflowing = [...panel.querySelectorAll<HTMLElement>('*')]
          .filter(child => child.scrollWidth > child.clientWidth + 1)
          .map(child => ({ tag: child.tagName, className: child.className, scroll: child.scrollWidth, client: child.clientWidth, text: child.textContent?.slice(0, 100) }));
        return { documentWidth: document.documentElement.scrollWidth, viewport: window.innerWidth,
          panelWidth: panel.clientWidth, panelScrollWidth: panel.scrollWidth, cellDisplay: getComputedStyle(row).display,
          contentWidth: panel.clientWidth - parseFloat(getComputedStyle(panel).paddingLeft) - parseFloat(getComputedStyle(panel).paddingRight), overflowing };
      });
      expect(sizes.documentWidth).toBeLessThanOrEqual(sizes.viewport + 1);
      expect(sizes.panelScrollWidth, JSON.stringify(sizes)).toBeLessThanOrEqual(sizes.panelWidth + 1);
      expect(sizes.panelWidth).toBeGreaterThanOrEqual(Math.min(width, 1600) - 2);
      expect(sizes.cellDisplay).toBe(sizes.contentWidth <= 704 ? 'grid' : 'table-cell');
      expect(await page.locator('.ledger-measurements details[open]').textContent()).toContain(target);
      const history = page.getByRole('region', { name: 'Measurement history', exact: true });
      await history.focus();
      expect(await history.evaluate((element: HTMLElement) => element === document.activeElement)).toBe(true);
      await page.screenshot({ path: `${screenshotDirectory}/ledger-${name}-history.png` });
      expect(errors).toEqual([]);
      expect(writes).toEqual([]);
    } finally {
      await browser.close();
    }
  }, 120_000);
});