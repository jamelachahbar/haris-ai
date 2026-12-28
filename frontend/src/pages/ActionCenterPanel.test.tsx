import { JSDOM } from 'jsdom';
import { act, createElement } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { Simulate } from 'react-dom/test-utils';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import type { ActionProposal } from '../api/harnessApi';

const fixture = vi.hoisted(() => ({ list: vi.fn(), queue: vi.fn(), withdraw: vi.fn(), completeHandoff: vi.fn(), timeline: vi.fn(),
  approve: vi.fn(), reject: vi.fn(), execute: vi.fn(), verify: vi.fn(), retry: vi.fn(), replace: vi.fn() }));
const auth = vi.hoisted(() => ({ user: { user_id: 'owner', tenant_id: null as string | null }, signedInWithEntra: false }));
vi.mock('../contexts/AuthContext', () => ({ useAuth: () => auth }));
vi.mock('../api/harisApi', () => ({ BASE_URL: 'http://localhost' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/harnessApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/harnessApi')>(),
  fetchDemoMode: vi.fn().mockResolvedValue(false),
  actionsApi: { list: fixture.list, approvalQueue: fixture.queue, withdrawMyApproval: fixture.withdraw, completeReservationHandoff: fixture.completeHandoff,
    approve: fixture.approve, reject: fixture.reject, execute: fixture.execute, verify: fixture.verify, retry: fixture.retry, replace: fixture.replace },
  ledgerApi: { resourceTimeline: fixture.timeline },
}));
vi.mock('./CreateProposalForm', () => ({ default: ({ onCreated }: { onCreated: (proposal: ActionProposal) => void }) =>
  createElement('button', { 'data-testid': 'create-form', onClick: () => onCreated(proposal('created')) }, 'New action proposal') }));
import ActionCenterPanel from './ActionCenterPanel';

function proposal(id: string, overrides: Partial<ActionProposal> = {}): ActionProposal {
  return { id, type: 'vm_resize', target: `/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/${id}`,
    current: { vm_size: 'Standard_D4s_v4' }, proposed: { vm_size: 'Standard_D2s_v4' }, estimated_monthly_savings: 100,
    currency: 'USD', risk: 'medium', blast_radius: [], status: 'proposed', policy_decision: 'require_approval',
    policy_reasons: [], approvals: [], approvals_required: 1, raw: {}, ...overrides };
}

function deferred<T>() {
  let resolve!: (value: T) => void;
  let reject!: (error: Error) => void;
  const promise = new Promise<T>((yes, no) => { resolve = yes; reject = no; });
  return { promise, resolve, reject };
}

describe('Action Center interactions', () => {
  let root: Root;
  let host: HTMLDivElement;
  beforeAll(() => {
    const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
    for (const name of ['window', 'document', 'HTMLElement', 'HTMLInputElement', 'Event', 'MouseEvent', 'localStorage', 'sessionStorage']) {
      Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
    }
    Object.defineProperty(globalThis, 'navigator', { configurable: true, value: dom.window.navigator });
    Object.assign(globalThis, { getComputedStyle: dom.window.getComputedStyle.bind(dom.window), requestAnimationFrame: (callback: FrameRequestCallback) => setTimeout(callback, 0), cancelAnimationFrame: clearTimeout });
  });
  beforeEach(async () => {
    auth.user = { user_id: 'owner', tenant_id: null };
    for (const mock of [fixture.approve, fixture.reject, fixture.execute, fixture.verify, fixture.retry, fixture.replace]) mock.mockReset();
    Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });
    window.matchMedia = vi.fn().mockReturnValue({ matches: false, addListener() {}, removeListener() {}, addEventListener() {}, removeEventListener() {} });
    fixture.list.mockReset().mockResolvedValue([proposal('owner-vm'), proposal('two-approval', { approvals_required: 2 }), proposal('completed', { status: 'verified' })]);
    fixture.queue.mockReset().mockResolvedValue([proposal('other-owner')]);
    fixture.withdraw.mockReset();
    fixture.completeHandoff.mockReset();
    fixture.timeline.mockReset().mockRejectedValue(new Error('History unavailable'));
    host = document.createElement('div');
    document.body.append(host);
    root = createRoot(host);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ActionCenterPanel))));
  });
  afterEach(async () => { await act(async () => root.unmount()); host.remove(); });
  async function click(label: string) {
    const button = [...host.querySelectorAll<HTMLButtonElement>('button')].find(item => item.textContent === label || item.getAttribute('aria-label') === label);
    expect(button).toBeTruthy();
    await act(async () => button!.click());
  }
  async function search(value: string) {
    const input = host.querySelector<HTMLInputElement>('[aria-label="Search action proposals"]')!;
    await act(async () => { input.value = value; Simulate.change(input); });
  }
  it.each(['success', 'failure'])('ignores queue responses from a previous visit: stale %s', async outcome => {
    const old = deferred<ActionProposal[]>();
    fixture.queue.mockReturnValueOnce(old.promise).mockResolvedValueOnce([proposal('fresh-review')]);
    await click('Needs my approval');
    await click('History');
    await click('Needs my approval');
    expect(host.textContent).toContain('fresh-review');
    await act(async () => {
      if (outcome === 'failure') old.reject(new Error('old failure'));
      else old.resolve([proposal('stale-review')]);
    });
    expect(host.textContent).toContain('fresh-review');
    expect(host.textContent).not.toContain('old failure');
    expect(host.textContent).not.toContain('stale-review');
  });
  it('does not let a late queue read change navigation or selection', async () => {
    const old = deferred<ActionProposal[]>();
    fixture.queue.mockReturnValueOnce(old.promise);
    await click('Needs my approval');
    await click('Active');
    await act(async () => host.querySelectorAll<HTMLButtonElement>('.action-row')[1].click());
    await act(async () => old.resolve([proposal('stale-review')]));
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('two-approval');
    expect(host.textContent).not.toContain('stale-review');
  });
  it('ignores older owner refreshes completed after a newer queue read', async () => {
    const old = deferred<ActionProposal[]>();
    fixture.list.mockReturnValueOnce(old.promise);
    await click('Refresh');
    await click('Needs my approval');
    await act(async () => old.resolve([proposal('stale-owner')]));
    await click('Active');
    expect(host.textContent).toContain('owner-vm');
    expect(host.textContent).not.toContain('stale-owner');
  });
  it('keeps mutation response newer than an overlapping read and invalidates history', async () => {
    const mutation = deferred<ActionProposal>();
    fixture.approve.mockReturnValueOnce(mutation.promise);
    await click('Approve action proposal');
    const old = deferred<ActionProposal[]>();
    fixture.list.mockReturnValueOnce(old.promise);
    await click('Refresh');
    const calls = fixture.timeline.mock.calls.length;
    await act(async () => mutation.resolve(proposal('owner-vm', { status: 'approved' })));
    await act(async () => old.resolve([proposal('owner-vm')]));
    expect(host.querySelector('.action-detail-card')?.textContent).toContain('Approved');
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(calls);
    expect(fixture.execute).not.toHaveBeenCalled();
  });
  it('does not steal selection when approval completes after navigation', async () => {
    const mutation = deferred<ActionProposal>();
    fixture.approve.mockReturnValueOnce(mutation.promise);
    await click('Approve action proposal');
    await click('History');
    await act(async () => mutation.resolve(proposal('owner-vm', { status: 'approved' })));
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('completed');
  });
  it('reloads the approval queue when approval completes after navigating from Active', async () => {
    const mutation = deferred<ActionProposal>();
    const staleQueue = deferred<ActionProposal[]>();
    const freshQueue = deferred<ActionProposal[]>();
    fixture.approve.mockReturnValueOnce(mutation.promise);
    fixture.queue.mockReturnValueOnce(staleQueue.promise).mockReturnValueOnce(freshQueue.promise);

    await click('Approve action proposal');
    await click('Needs my approval');
    expect(fixture.queue).toHaveBeenCalledTimes(1);

    await act(async () => mutation.resolve(proposal('owner-vm', { status: 'approved' })));
    expect(fixture.queue).toHaveBeenCalledTimes(2);

    await act(async () => staleQueue.resolve([proposal('stale-review')]));
    expect(host.textContent).not.toContain('stale-review');

    await act(async () => freshQueue.resolve([proposal('fresh-review')]));
    expect(host.textContent).toContain('fresh-review');
    expect(host.textContent).not.toContain('stale-review');
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('fresh-review');
    const freshRow = [...host.querySelectorAll<HTMLButtonElement>('.action-row')]
      .find(row => row.textContent?.includes('fresh-review'));
    expect(freshRow?.getAttribute('aria-current')).toBe('true');
  });
  it('discards previous identity reads and mutation responses', async () => {
    const mutation = deferred<ActionProposal>();
    fixture.approve.mockReturnValueOnce(mutation.promise);
    await click('Approve action proposal');
    const old = deferred<ActionProposal[]>();
    fixture.list.mockReturnValueOnce(old.promise);
    await click('Refresh');
    auth.user = { user_id: 'new-owner', tenant_id: 'new-tenant' };
    fixture.list.mockResolvedValue([proposal('new-owner-vm')]);
    await act(async () => root.render(createElement(MemoryRouter, null, createElement(ActionCenterPanel))));
    await act(async () => { old.resolve([proposal('private-old-vm')]); mutation.resolve(proposal('owner-vm', { status: 'approved' })); });
    expect(host.textContent).toContain('new-owner-vm');
    expect(host.textContent).not.toContain('private-old-vm');
    expect(host.textContent).not.toContain('Approval threshold met');
  });
  it('shows a synchronization warning alongside authoritative lifecycle success', async () => {
    const approved = proposal('reservation', { type: 'buy_reservation', status: 'approved', approvals: [{ user_id: 'owner', approved_at: '2026-10-20' }] });
    fixture.list.mockResolvedValueOnce([approved]);
    await click('Refresh');
    fixture.withdraw.mockResolvedValue({ ...approved, status: 'proposed', approvals: [] });
    fixture.list.mockRejectedValueOnce(new Error('temporary synchronization outage'));
    await click('Undo my approval');
    expect(host.textContent).toContain('Your approval was withdrawn');
    expect(host.textContent).toContain('Proposal refresh failed: temporary synchronization outage');
    expect(host.textContent).not.toContain('Undo my approval');
  });
  it('renders currencies of eligible estimates, not an ineligible first proposal', async () => {
    fixture.list.mockResolvedValue([proposal('failed-gbp', { status: 'failed', currency: 'GBP' }), proposal('eur', { currency: 'EUR', estimated_monthly_savings: 30 }), proposal('usd')]);
    await click('Refresh');
    const summary = host.querySelector('.action-summary-savings')?.textContent;
    expect(summary).toContain('EUR');
    expect(summary).toContain('USD');
    expect(summary).not.toContain('GBP');
    expect(summary).not.toContain('130');
  });
  it('reveals a created proposal despite history, status and search filters', async () => {
    await click('History');
    const select = host.querySelector<HTMLSelectElement>('[aria-label="Filter proposals in this view by status"]')!;
    await act(async () => { select.value = 'verified'; select.dispatchEvent(new Event('change', { bubbles: true })); });
    await search('completed');
    await click('New proposal');
    const calls = fixture.timeline.mock.calls.length;
    await click('New action proposal');
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('created');
    expect(select.value).toBe('all');
    expect(host.querySelector<HTMLInputElement>('[aria-label="Search action proposals"]')?.value).toBe('');
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(calls);
  });
  it('reveals a corrected proposal created from filtered History', async () => {
    fixture.list.mockResolvedValue([proposal('broken', { dismissed_at: '2026-10-25', payload_issue: 'Missing vm_size', proposed: {} })]);
    await click('Refresh');
    await click('History');
    await search('broken');
    fixture.replace.mockResolvedValue(proposal('corrected'));
    const input = host.querySelector<HTMLInputElement>('.action-recovery-form input')!;
    expect(input).toBeTruthy();
    await act(async () => { input.value = 'Standard_D2s_v4'; Simulate.change(input); });
    const calls = fixture.timeline.mock.calls.length;
    await act(async () => Simulate.submit(host.querySelector('.action-recovery-form')!));
    expect(fixture.replace).toHaveBeenCalledWith('broken', { vm_size: 'Standard_D2s_v4' });
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('corrected');
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(calls);
    expect(fixture.approve).not.toHaveBeenCalled();
  });
  it('separates action history and preserves proposal selection without writes', async () => {
    const rows = host.querySelectorAll<HTMLButtonElement>('.action-row');
    await act(async () => rows[1].click());
    const calls = fixture.list.mock.calls.length;
    await click('Action history');
    expect(host.querySelector('#action-review-workspace')?.hasAttribute('hidden')).toBe(true);
    expect(host.querySelector('#action-history-workspace')?.hasAttribute('hidden')).toBe(false);
    await click('Review actions');
    expect(host.querySelector('#action-review-workspace')?.hasAttribute('hidden')).toBe(false);
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('two-approval');
    expect(fixture.list).toHaveBeenCalledTimes(calls);
    expect(fixture.withdraw).not.toHaveBeenCalled();
    expect(fixture.completeHandoff).not.toHaveBeenCalled();
  });
  it.each([
    { kind: 'reject', initial: 'proposed', final: 'rejected', label: 'Reject action proposal' },
    { kind: 'execute', initial: 'approved', final: 'executed', label: 'Confirm execution with my Azure account' },
    { kind: 'verify', initial: 'executed', final: 'verified', label: 'Verify executed action' },
  ] as const)('refreshes recorded history after $kind without bypassing gates', async ({ kind, initial, final, label }) => {
    fixture.list.mockResolvedValue([proposal('owner-vm', { status: initial })]);
    await click('Refresh');
    if (initial === 'executed') await click('History');
    fixture[kind].mockResolvedValue(proposal('owner-vm', { status: final }));
    if (kind === 'reject') {
      const input = host.querySelector<HTMLTextAreaElement>('[aria-label="Rejection reason"]')!;
      await act(async () => { input.value = 'Not appropriate for this workload'; Simulate.change(input); });
    }
    if (kind === 'execute') {
      expect(fixture.execute).not.toHaveBeenCalled();
      await click('Prepare to run action proposal with my Azure account');
      expect(fixture.execute).not.toHaveBeenCalled();
    }
    const calls = fixture.timeline.mock.calls.length;
    await click(label);
    expect(fixture[kind]).toHaveBeenCalled();
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(calls);
    if (kind === 'reject') expect(fixture.reject).toHaveBeenCalledWith('owner-vm', 'Not appropriate for this workload');
  });
  it('reveals a fresh retry from searched History and preserves fresh approval requirement', async () => {
    fixture.list.mockResolvedValue([proposal('failed-retry', { status: 'failed', execution_failure: {
      code: 'azure_authorization_failed', message: 'Denied', stage: 'submit', operation_outcome: 'rejected', retry_safe: false,
    } })]);
    await click('Refresh');
    await click('History');
    await search('failed-retry');
    fixture.retry.mockResolvedValue(proposal('fresh-retry'));
    const calls = fixture.timeline.mock.calls.length;
    await click('Create retry proposal');
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('fresh-retry');
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(calls);
    expect(fixture.approve).not.toHaveBeenCalled();
    expect(fixture.execute).not.toHaveBeenCalled();
  });
  it('does not add another owner approval response to owner estimates', async () => {
    await click('Needs my approval');
    const approve = deferred<ActionProposal>();
    fixture.approve.mockReturnValueOnce(approve.promise);
    await click('Approve proposal without running it');
    fixture.queue.mockResolvedValue([]);
    fixture.list.mockResolvedValue([proposal('owner-vm'), proposal('two-approval', { approvals_required: 2 }), proposal('completed', { status: 'verified' })]);
    await act(async () => approve.resolve(proposal('other-owner', { status: 'approved', estimated_monthly_savings: 99999 })));
    expect(host.querySelector('.action-summary-savings')?.textContent).toContain('300');
    expect(host.querySelector('.action-summary-savings')?.textContent).not.toContain('99,999');
  });
    it('closes creation on primary views and detailed status filters', async () => {
    await click('New proposal');
    expect(host.querySelector('[data-testid="create-form"]')).not.toBeNull();
    await click('History');
    expect(host.querySelector('[data-testid="create-form"]')).toBeNull();
    expect(host.querySelector('.action-row')?.textContent).toContain('completed');
    await click('New proposal');
      await click('Active');
    expect(host.querySelector('[data-testid="create-form"]')).toBeNull();
    expect(host.querySelector('.action-row')?.textContent).toContain('owner-vm');
      await click('New proposal');
      const select = host.querySelector<HTMLSelectElement>('[aria-label="Filter proposals in this view by status"]')!;
      await act(async () => { select.value = 'proposed'; select.dispatchEvent(new Event('change', { bubbles: true })); });
      expect(host.querySelector('[data-testid="create-form"]')).toBeNull();
      expect(host.querySelector('.action-row')?.textContent).toContain('owner-vm');
  });
  it('loads fresh eligible owner and server approvals without permitting owner multi-approval', async () => {
    await click('Needs my approval');
    expect(host.querySelector<HTMLSelectElement>('[aria-label="Filter proposals in this view by status"]')?.disabled).toBe(true);
    const rows = [...host.querySelectorAll('.action-row')].map(row => row.textContent);
    expect(rows).toHaveLength(2);
    expect(rows.join(' ')).toContain('owner-vm');
    expect(rows.join(' ')).toContain('other-owner');
    expect(rows.join(' ')).not.toContain('two-approval');
    expect(fixture.queue).toHaveBeenCalledTimes(1);
    expect(fixture.list).toHaveBeenCalledTimes(2);
    expect(host.querySelector('.action-summary-item strong')?.textContent).toContain('2');
  });
  it('proposal selection changes the detail pane without submitting an action', async () => {
    const rows = host.querySelectorAll<HTMLButtonElement>('.action-row');
    await act(async () => rows[1].click());
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('two-approval');
    expect(rows[1].getAttribute('aria-current')).toBe('true');
    expect(fixture.queue).not.toHaveBeenCalled();
    expect(host.querySelector('.action-evidence-disclosure')?.hasAttribute('open')).toBe(false);
    expect(host.querySelector('.action-detail-estimate')?.textContent).toContain('Estimated savings / month');
    expect(host.querySelector('.action-approval-summary')?.textContent).toContain('2 human approvals required');
  });
  it('search filters both rows and selection and resets when switching views', async () => {
    const input = host.querySelector<HTMLInputElement>('[aria-label="Search action proposals"]')!;
    expect(input.closest('.action-list-card')).not.toBeNull();
    expect(host.querySelector('[aria-label="Filter action proposals by status"]')?.closest('.action-list-card')).not.toBeNull();
    await act(async () => { input.value = 'two-approval'; Simulate.change(input); });
    expect(host.querySelectorAll('.action-row')).toHaveLength(1);
    expect(host.querySelector('.action-detail-heading')?.textContent).toContain('two-approval');
    await click('History');
    expect(input.value).toBe('');
    expect(host.querySelector('.action-row')?.textContent).toContain('completed');
  });
  it('keeps search and status controls available when the proposal filter returns no rows', async () => {
    const input = host.querySelector<HTMLInputElement>('[aria-label="Search action proposals"]')!;
    await act(async () => { input.value = 'no-matching-proposal'; Simulate.change(input); });
    expect(host.querySelectorAll('.action-row')).toHaveLength(0);
    expect(host.querySelector('[aria-label="Search action proposals"]')).not.toBeNull();
    expect(host.querySelector('[aria-label="Filter proposals in this view by status"]')).not.toBeNull();
    expect(host.textContent).toContain('No proposals match your search.');
  });
  it('withdraws only the current actor approval and refreshes actions and history', async () => {
    const approved = proposal('reservation', { type: 'buy_reservation', status: 'approved', target: '/subscriptions/00000000-0000-0000-0000-000000000001', approvals: [{ user_id: 'owner', approved_at: '2026-10-20T10:00:00Z' }] });
    fixture.list.mockResolvedValue([approved]);
    await click('Refresh');
    expect(host.textContent).toContain('Purchase outside Haris');
    expect(host.textContent).toContain('approved recommendation only');
    expect(host.textContent).toContain('Open Azure Reservations');
    expect(host.textContent).not.toContain('Run with my Azure account');
    const updated = { ...approved, status: 'proposed', approvals: [] };
    fixture.withdraw.mockResolvedValue(updated);
    fixture.list.mockResolvedValue([updated]);
    const historyCalls = fixture.timeline.mock.calls.length;
    await click('Undo my approval');
    expect(fixture.withdraw).toHaveBeenCalledWith('reservation');
    expect(fixture.list).toHaveBeenCalled();
    expect(fixture.timeline.mock.calls.length).toBeGreaterThan(historyCalls);
    expect(host.textContent).toContain('Your approval was withdrawn');
    expect(host.textContent).not.toContain('Undo my approval');
  });

  it('acknowledges reservation handoff without implying purchase or execution', async () => {
    const approved = proposal('reservation', { type: 'buy_reservation', status: 'approved', target: '/subscriptions/00000000-0000-0000-0000-000000000001', approvals: [{ user_id: 'reviewer', approved_at: '2026-10-20T10:00:00Z' }] });
    fixture.list.mockResolvedValue([approved]);
    await click('Refresh');
    const updated = { ...approved, status: 'handoff_completed', reservation_handoff_completed_at: '2026-10-22T12:34:56Z', reservation_handoff_completed_by: 'owner' };
    fixture.completeHandoff.mockResolvedValue(updated);
    fixture.list.mockResolvedValue([updated]);
    await click('Acknowledge handoff complete');
    expect(fixture.completeHandoff).toHaveBeenCalledWith('reservation');
    expect(host.textContent).toContain('does not mean Haris purchased or executed');
    expect(host.textContent).toContain('External handoff acknowledged');
    expect(host.textContent).not.toContain('Acknowledge handoff complete');
  });

  it('summarizes structured changes while retaining complete payload evidence', async () => {
    fixture.list.mockResolvedValue([proposal('tag-change', { type: 'set_tag', current: { description: 'Missing ownership tags' }, proposed: { description: 'Apply ownership tags', tags: { owner: 'Finance', costCenter: '123' } } })]);
    await click('Refresh');
    expect(host.querySelector('.action-diff-grid')?.textContent).toContain('Apply ownership tags');
    expect(host.querySelector('.action-diff-grid')?.textContent).toContain('2 tags');
    expect(host.querySelector('.action-diff-grid')?.textContent).not.toContain('"costCenter"');
    const evidence = host.querySelector<HTMLDetailsElement>('.action-evidence-disclosure')!;
    expect(evidence.open).toBe(false);
    expect(evidence.textContent).toContain('"costCenter": "123"');
    expect(host.querySelector('.action-row')?.textContent).not.toContain('Policy:');
  });
  it('keeps rejection explicit and reason-required behind a disclosure', async () => {
    const rejection = host.querySelector<HTMLDetailsElement>('.action-reject-box')!;
    expect(rejection.open).toBe(false);
    const reject = host.querySelector<HTMLButtonElement>('[aria-label="Reject action proposal"]')!;
    expect(reject.disabled).toBe(true);
    await act(async () => rejection.querySelector('summary')!.click());
    expect(rejection.open).toBe(true);
    expect(host.querySelector('[aria-label="Rejection reason"]')).not.toBeNull();
    expect(reject.disabled).toBe(true);
  });
});

const browserModule = process.env.HARIS_TEST_BROWSER_MODULE;
describe.skipIf(!browserModule)('responsive Action Center browser checks', () => {
  it.each([
    { name: 'desktop-light', width: 1440, height: 900, colorScheme: 'light' },
    { name: 'desktop-dark', width: 1440, height: 900, colorScheme: 'dark' },
    { name: 'mobile-light', width: 390, height: 844, colorScheme: 'light' },
    { name: 'small-mobile-dark', width: 320, height: 740, colorScheme: 'dark' },
  ] as const)('keeps proposal controls and master/detail contained at $name', async ({ name, width, height, colorScheme }) => {
    const { chromium } = await import(/* @vite-ignore */ browserModule!);
    const browser = await chromium.launch({ headless: true, channel: 'msedge' });
    try {
      const page = await browser.newPage({ viewport: { width, height }, colorScheme, reducedMotion: 'reduce' });
      const errors: string[] = [];
      const writes: string[] = [];
      page.on('pageerror', (error: Error) => errors.push(error.message));
      await page.addInitScript(() => localStorage.setItem('haris_tour_seen', 'true'));
      const proposals = [
        { id: 'vm-west-01', type: 'vm_resize', target_resource_id: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-west-01', current: { vm_size: 'Standard_D4s_v4' }, proposed: { vm_size: 'Standard_D2s_v4' }, estimated_savings: { monthly_usd: 58, currency: 'USD' }, risk_level: 'medium', blast_radius: [], status: 'proposed', policy_decision: 'require_approval', approvals: [], approvals_required: 1 },
        { id: 'vm-east-02', type: 'vm_resize', target_resource_id: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-east-02', current: { vm_size: 'Standard_D4s_v4' }, proposed: { vm_size: 'Standard_D2s_v4' }, estimated_savings: { monthly_usd: 115, currency: 'USD' }, risk_level: 'medium', blast_radius: [], status: 'approved', policy_decision: 'require_approval', approvals: [], approvals_required: 1 },
        { id: 'vm-north-03', type: 'vm_resize', target_resource_id: '/subscriptions/sub/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm-north-03', current: { vm_size: 'Standard_D4s_v4' }, proposed: { vm_size: 'Standard_D2s_v4' }, estimated_savings: { monthly_usd: 96, currency: 'USD' }, risk_level: 'low', blast_radius: [], status: 'verified', policy_decision: 'require_approval', approvals: [], approvals_required: 1 },
      ];
      const owner = { username: 'fixture-owner', user_id: 'fixture-owner', tenant_id: null };
      await page.route('**/*', async (route: {
        request(): { url(): string; method(): string };
        fulfill(options: { status?: number; contentType: string; body: string }): Promise<void>;
        continue(): Promise<void>;
        abort(): Promise<void>;
      }) => {
        const url = new URL(route.request().url());
        if (url.pathname === '/env-config.js') {
          await route.fulfill({ contentType: 'application/javascript', body: 'window._env_={VITE_AUTH_MODE:"password"};' });
          return;
        }
        if (url.pathname.startsWith('/api/') || url.pathname === '/health') {
          if (route.request().method() !== 'GET') writes.push(url.pathname);
          let data: unknown = {};
          if (url.pathname === '/api/auth/check') data = { authenticated: true, user: owner };
          else if (url.pathname === '/api/auth/me') data = owner;
          else if (url.pathname === '/api/auth/capabilities') data = { features: { action_center: true, weekly_insights: true, savings_ledger: true } };
          else if (url.pathname === '/api/config') data = { demo_mode: false };
          else if (url.pathname === '/api/actions/proposals') data = { proposals };
          else if (url.pathname === '/api/actions/approval-queue') data = { proposals: [] };
          else if (url.pathname === '/api/actions/ledger/resource-timeline') data = {
            schema_version: 1, owner_id: 'fixture-owner', tenant_id: null, visibility_scope: 'owner_only',
            completeness: 'page_only_not_resource_wide', attribution: 'not_evaluated',
            order: 'record_type_then_id_not_chronology', conflict_detection_scope: 'page_and_referenced_actions',
            page_size: 100, scanned_count: 0, returned_count: 0, excluded_unscoped_count: 0,
            resources: [], invalid_resources: [], next_cursor: null,
          };
          await route.fulfill({ contentType: 'application/json', body: JSON.stringify(data) });
          return;
        }
        if (!['127.0.0.1', 'localhost'].includes(url.hostname)) { await route.abort(); return; }
        await route.continue();
      });
      await page.goto(`${process.env.HARIS_TEST_UI_URL ?? 'http://127.0.0.1:5223'}/actions`, { waitUntil: 'domcontentloaded', timeout: 90_000 });
      await page.locator('.action-center-layout').waitFor();
      const search = page.getByRole('textbox', { name: 'Search action proposals', exact: true });
      const status = page.getByRole('combobox', { name: 'Filter proposals in this view by status', exact: true });
      expect(await page.locator('.action-summary-item').count()).toBe(3);
      expect(await search.evaluate((element: HTMLElement) => Boolean(element.closest('.action-list-card')))).toBe(true);
      expect(await status.evaluate((element: HTMLElement) => Boolean(element.closest('.action-list-card')))).toBe(true);
      expect(await status.isVisible()).toBe(true);
      await status.selectOption('approved');
      expect(await page.locator('.action-row').count()).toBe(1);
      await status.selectOption('all');
      expect(await page.locator('.action-row').count()).toBe(2);
      expect(await page.locator('.action-center-page').evaluate((element: HTMLElement) => element.scrollWidth <= element.clientWidth + 1)).toBe(true);
      await search.fill('no-matching-proposal');
      await page.getByText('No proposals match your search.', { exact: true }).waitFor();
      expect(await page.getByRole('textbox', { name: 'Search action proposals', exact: true }).count()).toBe(1);
      expect(await page.getByRole('combobox', { name: 'Filter proposals in this view by status', exact: true }).count()).toBe(1);
      await search.fill('');
      await page.getByRole('button', { name: 'Action history', exact: true }).click();
      await page.getByText('No recorded events in loaded owner history.', { exact: true }).waitFor();
      expect(await page.locator('.action-center-layout').isVisible()).toBe(false);
      await page.getByRole('button', { name: 'Review actions', exact: true }).click();
      expect(await page.locator('.action-center-layout').isVisible()).toBe(true);
      const { mkdir } = await import('node:fs/promises');
      const { fileURLToPath } = await import('node:url');
      const screenshotDirectory = fileURLToPath(new URL('../../../.azure/ui-validation/', import.meta.url));
      await mkdir(screenshotDirectory, { recursive: true });
      await page.screenshot({ path: `${screenshotDirectory}/action-center-clean-${name}.png`, fullPage: true });
      expect(errors).toEqual([]);
      expect(writes).toEqual([]);
    } finally {
      await browser.close();
    }
  }, 120_000);
});