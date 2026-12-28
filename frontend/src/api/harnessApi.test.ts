import { beforeEach, describe, expect, it, vi } from 'vitest';

const transport = vi.hoisted(() => ({
  delete: vi.fn(),
  post: vi.fn(),
  get: vi.fn(),
  interceptors: { request: { use: vi.fn() } },
}));

vi.mock('axios', () => ({
  default: { create: () => transport },
  AxiosError: class AxiosError extends Error {},
}));
vi.mock('./harisApi', () => ({ BASE_URL: 'http://localhost' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));

import { actionsApi, capabilitiesApi, insightsApi, normalizePreflightOverview, normalizePreflightReview, normalizeProposal, normalizeResourceTimelinePage, preflightApi } from './harnessApi';

const response = {
  id: 'reservation', type: 'buy_reservation', target_resource_id: '/subscriptions/sub', status: 'approved',
  approvals: [], policy_decision: 'require_approval',
  reservation_handoff_completed_at: '2026-10-22T12:34:56.789Z', reservation_handoff_completed_by: 'owner',
};

describe('saved weekly report lookup', () => {
  it('accepts a returned version when omitted but preserves explicit ID and version validation', async () => {
    transport.get.mockReset().mockResolvedValue({ data: { insight: {
      id: 'report / one', job_name: 'weekly-digest', title: 'Weekly report', summary: 'Saved evidence', details: { report_version: 3 },
    } } });
    expect((await insightsApi.get('report / one')).details.report_version).toBe(3);
    expect(transport.get).toHaveBeenCalledWith('/api/insights/report%20%2F%20one', { params: { reportVersion: undefined }, signal: undefined });
    await expect(insightsApi.get('report / one', 2)).rejects.toThrow('no longer matches');
    await expect(insightsApi.get('different-report')).rejects.toThrow('no longer matches');
  });
});

describe('approved action lifecycle API', () => {
  beforeEach(() => {
    transport.delete.mockReset();
    transport.post.mockReset();
  });

  it('uses the exact approval withdrawal endpoint and normalizes the updated proposal', async () => {
    transport.delete.mockResolvedValue({ data: response });
    const proposal = await actionsApi.withdrawMyApproval('reservation / one');
    expect(transport.delete).toHaveBeenCalledWith('/api/actions/proposals/reservation%20%2F%20one/approvals/me');
    expect(proposal.reservation_handoff_completed_at).toBe('2026-10-22T12:34:56.789Z');
  });

  it('uses the exact terminal reservation handoff endpoint without an execution call', async () => {
    transport.post.mockResolvedValue({ data: response });
    const proposal = await actionsApi.completeReservationHandoff('reservation');
    expect(transport.post).toHaveBeenCalledWith('/api/actions/proposals/reservation/reservation-handoff/complete', {});
    expect(proposal.reservation_handoff_completed_by).toBe('owner');
  });

  it('retains explicit subscription scope and infers resource scope for legacy pages', () => {
    const base = { schema_version: 1, owner_id: 'owner', tenant_id: null, visibility_scope: 'owner_only', completeness: 'page_only_not_resource_wide',
      attribution: 'not_evaluated', order: 'record_type_then_id_not_chronology', conflict_detection_scope: 'page_and_referenced_actions',
      page_size: 10, scanned_count: 0, returned_count: 0, excluded_unscoped_count: 0, invalid_resources: [], next_cursor: null };
    const group = { resource_key: '/subscriptions/sub', display_resource_ids: ['/subscriptions/sub'], incarnation: 'unknown', partial: true, entries: [] };
    expect(normalizeResourceTimelinePage({ ...base, resources: [{ ...group, scope_kind: 'subscription' }] }).resources[0].scope_kind).toBe('subscription');
    expect(normalizeResourceTimelinePage({ ...base, resources: [{ ...group, resource_key: '/subscriptions/sub/resourceGroups/rg' }] }).resources[0].scope_kind).toBe('resource');
    expect(normalizeProposal(response).type).toBe('buy_reservation');
  });

  it('strictly accepts v2 scope and lifecycle events', () => {
    const entry = {
      kind: 'proposal', record: { id: 'reservation' }, scope_kind: 'subscription',
      events: [{ event_type: 'proposal_created', event_at: '2026-10-22T12:34:56.789Z', actor_id: 'owner', actor_name: 'Owner', data: {} }],
      event_at: null, timestamp_state: 'missing', execution_state: 'not_applicable', linked_action_state: 'not_applicable', conflicts: [],
    };
    const page = {
      schema_version: 2, owner_id: 'owner', tenant_id: null, visibility_scope: 'owner_only', completeness: 'page_only_not_resource_wide',
      attribution: 'not_evaluated', order: 'record_type_then_id_not_chronology', conflict_detection_scope: 'page_and_referenced_actions',
      page_size: 10, scanned_count: 1, returned_count: 1, excluded_unscoped_count: 0,
      resources: [{ scope_kind: 'subscription', resource_key: '/subscriptions/sub', display_resource_ids: ['/subscriptions/sub'], incarnation: 'unknown', partial: true, entries: [entry] }],
      invalid_resources: [], next_cursor: null,
    };
    const normalized = normalizeResourceTimelinePage(page);
    expect(normalized.schema_version).toBe(2);
    expect(normalized.resources[0].entries[0].events[0]).toEqual(entry.events[0]);
    expect(() => normalizeResourceTimelinePage({ ...page, resources: [{ ...page.resources[0], scope_kind: undefined }] })).toThrow('scope_kind');
    expect(() => normalizeResourceTimelinePage({ ...page, resources: [{ ...page.resources[0], entries: [{ ...entry, events: [{ ...entry.events[0], event_type: 'unknown' }] }] }] })).toThrow('event_type');
    expect(() => normalizeResourceTimelinePage({ ...page, resources: [{ ...page.resources[0], entries: [{ ...entry, events: [{ ...entry.events[0], event_at: '2026-10-22' }] }] }] })).toThrow('timezone-qualified');
  });

});

describe('Preflight hub API', () => {
  beforeEach(() => transport.get.mockReset());

  it('reads the preflight capability and the repository detail path', async () => {
    transport.get.mockResolvedValueOnce({ data: { features: { preflight: true } } });
    expect((await capabilitiesApi.get()).preflight).toBe(true);
    transport.get.mockResolvedValueOnce({ data: { repo: 'contoso/platform', scan: null, reviews: [{ number: 26, fix_rule: 'scale-to-zero' }], verifications: [] } });
    const detail = await preflightApi.repository('contoso/platform');
    expect(transport.get).toHaveBeenLastCalledWith('/api/preflight/repos/contoso/platform', { signal: undefined });
    expect(detail.reviews[0]).toMatchObject({ number: 26, fix_rule: 'scale-to-zero', environments: [], changes: [] });
  });

  it('reports a disabled overview as unavailable', async () => {
    transport.get.mockRejectedValueOnce({ response: { status: 404 } });
    await expect(preflightApi.overview()).rejects.toThrow('Endpoint not available');
  });
});


describe('Preflight evidence normalization', () => {
  it('retains explicit zero coverage and receipt metadata but rejects invalid counts', () => {
    const rows = [
      { repo: 'org/zero', last_review_at: '2026-01-01T00:00:00Z', pricing_coverage: { priced: 0, billable: 0 } },
      { repo: 'org/unknown' },
      { repo: 'org/invalid', pricing_coverage: { priced: 3, billable: 2 } },
      { repo: 'org/fraction', pricing_coverage: { priced: 1.5, billable: 2 } },
    ];
    const normalized = normalizePreflightOverview({ repositories: rows });
    expect(normalized.repositories[0].pricing_coverage).toEqual({ priced: 0, billable: 0 });
    expect(normalized.repositories[0].last_review_at).toBe(rows[0].last_review_at);
    expect(normalized.repositories.slice(1).every(row => row.pricing_coverage?.priced === null && row.pricing_coverage.billable === null)).toBe(true);
  });

  it('preserves partial changed-resource coverage and refuses success-shaped malformed coverage', () => {
    const coverage = { changed: 2, unpriced: 1, truncated: true };
    expect(normalizePreflightReview({ coverage, run_url: 'https://github.com/org/repo/actions/runs/1' })).toMatchObject({ coverage, run_url: 'https://github.com/org/repo/actions/runs/1' });
    for (const invalid of [undefined, { changed: 1, unpriced: 2, truncated: false }, { changed: 0, unpriced: 0 }, { changed: -1, unpriced: 0, truncated: false }]) {
      expect(normalizePreflightReview({ coverage: invalid }).coverage).toBeUndefined();
    }
  });
});
