import type { ResourceTimelineEntry, ResourceTimelinePage } from '../api/harnessApi';

export type TimelineKind = 'Proposed' | 'Approved' | 'Approval withdrawn' | 'Executed' | 'External handoff' | 'Measured' | 'Rejected';
export interface RecordedActionEvent {
  key: string;
  lane: string;
  resource: string;
  scopeKind: 'resource' | 'subscription';
  action: string;
  kind: TimelineKind;
  time: number | null;
  source: ResourceTimelineEntry;
  evidence: unknown;
}

function recordedTime(value: unknown): number | null {
  if (typeof value !== 'string' || !/(Z|[+-]\d\d:\d\d)$/.test(value)) return null;
  const time = Date.parse(value);
  return Number.isFinite(time) ? time : null;
}

export function recordedActionEvents(pages: ResourceTimelinePage[]): RecordedActionEvent[] {
  const records = new Map<string, { source: ResourceTimelineEntry; resource: string; scopeKind: 'resource' | 'subscription'; schemaVersion: 1 | 2 }>();
  for (const page of pages) {
    for (const group of page.resources) for (const source of group.entries) {
      const scopeKind = page.schema_version === 2 ? source.scope_kind : group.scope_kind ?? source.scope_kind ?? 'resource';
      records.set(`${scopeKind}:${group.resource_key.toLowerCase()}:${source.kind}:${String(source.record.id)}`, {
        source, resource: group.display_resource_ids[0] ?? group.resource_key, scopeKind, schemaVersion: page.schema_version,
      });
    }
    for (const invalid of page.invalid_resources) records.set(`invalid:${invalid.entry.kind}:${String(invalid.entry.record.id)}`, {
      source: invalid.entry, resource: 'Invalid scope ID (not grouped)', scopeKind: invalid.entry.scope_kind ?? 'resource', schemaVersion: page.schema_version,
    });
  }
  const events: RecordedActionEvent[] = [];
  for (const [recordKey, { source, resource, scopeKind, schemaVersion }] of records) {
    const record = source.record;
    const action = String(source.kind === 'proposal' ? record.id : record.action_id ?? record.id);
    const lane = `${scopeKind}:${resource.toLowerCase()}:${action}`;
    const facts = new Set<string>();
    const add = (kind: TimelineKind, value: unknown, suffix: string, evidence: unknown = record) => {
      const time = recordedTime(value);
      const evidenceRecord = evidence && typeof evidence === 'object' && !Array.isArray(evidence)
        ? evidence as Record<string, unknown>
        : {};
      const actor = String(evidenceRecord.actor_id ?? evidenceRecord.actor_name ?? evidenceRecord.user_id
        ?? evidenceRecord.username ?? evidenceRecord.actor ?? evidenceRecord.withdrawn_by ?? evidenceRecord.completed_by ?? '');
      const fact = `${kind}:${time ?? 'unknown'}:${actor}`;
      if (facts.has(fact)) return;
      facts.add(fact);
      events.push({ key: `${recordKey}:${suffix}`, lane, resource, scopeKind, action, kind, time, source, evidence });
    };
    if (source.kind === 'ledger') {
      add('Measured', record.verified_at, 'measurement');
      continue;
    }

    if (schemaVersion === 2) {
      source.events.forEach((event, index) => {
        const kind: TimelineKind = event.event_type === 'proposal_created' ? 'Proposed'
          : event.event_type === 'proposal_approved' ? 'Approved'
            : event.event_type === 'approval_withdrawn' ? 'Approval withdrawn'
              : 'External handoff';
        add(kind, event.event_at, `event:${index}:${event.event_type}`, event);
      });
    } else {
      add('Proposed', record.created_at, 'created');
      if (Array.isArray(record.approvals)) record.approvals.forEach((approval, index) => {
        if (approval && typeof approval === 'object') add('Approved', (approval as Record<string, unknown>).approved_at, `approval:${index}`, approval);
      });
      if (Array.isArray(record.approval_withdrawals)) record.approval_withdrawals.forEach((withdrawal, index) => {
        if (!withdrawal || typeof withdrawal !== 'object') return;
        const fact = withdrawal as Record<string, unknown>;
        add('Approval withdrawn', fact.withdrawn_at ?? fact.created_at ?? fact.event_at, `approval-withdrawn:${index}`, withdrawal);
      });
      const handoff = record.reservation_handoff && typeof record.reservation_handoff === 'object' ? record.reservation_handoff as Record<string, unknown> : {};
      const handoffAt = record.reservation_handoff_completed_at ?? record.external_handoff_completed_at ?? handoff.completed_at;
      if (handoffAt) add('External handoff', handoffAt, 'reservation-handoff', {
        event_type: 'reservation_handoff_completed',
        event_at: handoffAt,
        actor_id: record.reservation_handoff_completed_by ?? record.external_handoff_completed_by ?? handoff.completed_by ?? null,
        actor_name: record.reservation_handoff_completed_by_name ?? null,
        data: {},
      });
    }
    if (record.executed_at) add('Executed', record.executed_at, 'executed');
    else if (['executed', 'verified'].includes(String(record.status))) add('Executed', null, 'execution-undated');
    if (record.status === 'rejected') add('Rejected', null, 'rejection-undated');
    if (schemaVersion === 1 && record.status === 'approved' && (!Array.isArray(record.approvals) || !record.approvals.length)) add('Approved', null, 'approval-undated');
  }
  return events.sort((first, second) => (first.time ?? Infinity) - (second.time ?? Infinity) || first.key.localeCompare(second.key));
}
