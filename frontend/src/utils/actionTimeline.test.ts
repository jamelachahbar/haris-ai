import { describe, expect, it } from 'vitest';
import type { ResourceTimelinePage } from '../api/harnessApi';
import { recordedActionEvents } from './actionTimeline';

describe('recorded action facts', () => {
  it('never dates status from creation/update or treats verification as execution', () => {
    const page = { schema_version: 1, resources: [{ resource_key: 'VM', display_resource_ids: ['VM'], entries: [
      { kind: 'proposal', record: { id: 'one', created_at: '2026-10-01T00:00:00Z', updated_at: '2026-10-10T00:00:00Z', status: 'approved' } },
      { kind: 'proposal', record: { id: 'two', status: 'rejected', updated_at: '2026-10-10T00:00:00Z' } },
      { kind: 'proposal', record: { id: 'three', status: 'verified', approvals: [{ approved_at: '2026-10-02T00:00:00Z' }], executed_at: 'bad' } },
      { kind: 'ledger', record: { id: 'measure', action_id: 'three', verified_at: '2026-10-03T00:00:00Z' } },
    ] }], invalid_resources: [] } as unknown as ResourceTimelinePage;
    const events = recordedActionEvents([page, page]);
    expect(events).toHaveLength(8);
    expect(events.filter(event => event.time !== null).map(event => event.kind)).toEqual(['Proposed', 'Approved', 'Measured']);
    expect(events.find(event => event.kind === 'Rejected')?.time).toBeNull();
    expect(events.find(event => event.kind === 'Executed')?.time).toBeNull();
  });

  it('uses authoritative v2 lifecycle events with exact actor and timestamp evidence once', () => {
    const lifecycleEvents = [
      { event_type: 'proposal_created', event_at: '2026-10-20T01:02:03.456Z', actor_id: 'creator-id', actor_name: 'Creator', data: {} },
      { event_type: 'proposal_approved', event_at: '2026-10-20T02:03:04.567Z', actor_id: 'reviewer-id', actor_name: 'Reviewer', data: {} },
      { event_type: 'approval_withdrawn', event_at: '2026-10-21T04:05:06.789Z', actor_id: 'reviewer-id', actor_name: 'Reviewer', data: { resulting_status: 'proposed' } },
      { event_type: 'reservation_handoff_completed', event_at: '2026-10-22T07:08:09.123Z', actor_id: 'owner-id', actor_name: 'Owner', data: { acknowledgement_only: true } },
    ];
    const page = { schema_version: 2, resources: [{ scope_kind: 'subscription', resource_key: '/subscriptions/sub', display_resource_ids: ['/subscriptions/sub'], entries: [
      { kind: 'proposal', scope_kind: 'subscription', events: lifecycleEvents, record: { id: 'reservation', created_at: '2000-01-01T00:00:00Z',
        approvals: [{ approved_at: '2000-01-02T00:00:00Z' }], approval_withdrawals: [{ withdrawn_at: '2000-01-03T00:00:00Z' }],
        reservation_handoff_completed_at: '2000-01-04T00:00:00Z', updated_at: '2099-01-01T00:00:00Z' } },
    ] }], invalid_resources: [] } as unknown as ResourceTimelinePage;
    const events = recordedActionEvents([page]);
    expect(events.map(event => [event.kind, event.time, event.scopeKind])).toEqual([
      ['Proposed', Date.parse('2026-10-20T01:02:03.456Z'), 'subscription'],
      ['Approved', Date.parse('2026-10-20T02:03:04.567Z'), 'subscription'],
      ['Approval withdrawn', Date.parse('2026-10-21T04:05:06.789Z'), 'subscription'],
      ['External handoff', Date.parse('2026-10-22T07:08:09.123Z'), 'subscription'],
    ]);
    expect(events.map(event => event.evidence)).toEqual(lifecycleEvents);
  });

  it('uses embedded lifecycle fields only for legacy v1 pages', () => {
    const page = { schema_version: 1, resources: [{ scope_kind: 'subscription', resource_key: '/subscriptions/sub', display_resource_ids: ['/subscriptions/sub'], entries: [
      { kind: 'proposal', record: { id: 'reservation', created_at: '2026-10-20T01:02:03.456Z',
        approval_withdrawals: [{ user_id: 'owner', withdrawn_at: '2026-10-21T04:05:06.789Z' }],
        reservation_handoff_completed_at: '2026-10-22T07:08:09.123Z', reservation_handoff_completed_by: 'owner' } },
    ] }], invalid_resources: [] } as unknown as ResourceTimelinePage;
    expect(recordedActionEvents([page]).map(event => event.kind)).toEqual(['Proposed', 'Approval withdrawn', 'External handoff']);
  });

});
