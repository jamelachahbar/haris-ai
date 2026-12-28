import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { FeatureLink as Link } from '../components/FeatureGate';
import { useFeatures } from '../contexts/FeatureContext';
import { Button, MessageBar, MessageBarBody, Spinner, Tooltip } from '@fluentui/react-components';
import {
  ArrowClockwise24Regular,
  ArrowDown24Regular,
  ArrowTrending24Regular,
  Money24Regular,
  ShieldCheckmark24Regular,
} from '@fluentui/react-icons';
import {
  errorMessage,
  fetchDemoModeState,
  isUnavailable,
  ledgerApi,
  actionsApi,
  type ActionProposal,
  type DemoModeState,
  type LedgerSummary,
  type ResourceTimelineEntry,
  type ResourceTimelineGroup,
  type ResourceTimelinePage,
} from '../api/harnessApi';
import './Panels.css';
import './HarnessPanels.css';
import './ActionCenter.css';
import './SavingsLedger.css';
import { useAuth } from '../contexts/AuthContext';

function formatCurrency(value: number | undefined, currency: string): string {
  const amount = typeof value === 'number' ? value : 0;
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency',
      currency,
      maximumFractionDigits: 0,
    }).format(amount);
  } catch {
    return `${currency} ${amount.toFixed(0)}`;
  }
}

function formatCurrencyUnit(currency: string): string {
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency',
      currency,
      maximumFractionDigits: 0,
    }).resolvedOptions().currency || currency.toUpperCase();
  } catch {
    return currency.toUpperCase();
  }
}

function lastArmSegment(value?: string): string {
  if (!value) return '—';
  const parts = value.split('/').filter(Boolean);
  return parts[parts.length - 1] || value;
}

function formatDate(value?: string): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString();
}

function evidenceStatusLabel(status?: string): string {
  switch (status) {
    case 'attributed': return 'Qualified observed comparison';
    case 'conflict': return 'Conflict · excluded';
    case 'provisional': return 'Provisional · excluded';
    case 'simulated': return 'Simulated';
    default: return 'Legacy / not evaluated';
  }
}

function summaryProvenanceState(summary: LedgerSummary | null): DemoModeState {
  if (!summary) return 'unknown';
  if (summary.items.some(item => item.verification_method?.startsWith('demo'))) return 'demo';
  const provenance = [
    summary.provenance,
    ...summary.items.map(item => item.provenance),
    ...(summary.estimate_proposals ?? []).map(proposal => proposal.savings_provenance),
  ].filter((value): value is Record<string, unknown> => Boolean(value));
  const provenanceText = provenance
    .flatMap(value => ['source', 'mode', 'dataset', 'provider'].map(key => value[key]))
    .filter((value): value is string => typeof value === 'string' && value.length > 0)
    .join(' ')
    .toLowerCase();
  if (/(demo|synthetic|simulat)/.test(provenanceText)) return 'demo';
  if (/(^|[\s_-])(live|production)(?=$|[\s_-])/.test(provenanceText)) return 'live';
  return 'unknown';
}

function timelineEntryKey(entry: ResourceTimelineEntry): string {
  return `${entry.kind}:${typeof entry.record.id === 'string' ? entry.record.id : JSON.stringify(entry.record)}`;
}

function mergeTimelinePages(pages: ResourceTimelinePage[]) {
  const groups = new Map<string, ResourceTimelineGroup>();
  const invalid = new Map<string, ResourceTimelinePage['invalid_resources'][number]>();
  for (const page of pages) {
    for (const group of page.resources) {
      const key = `${group.scope_kind ?? 'resource'}:${group.resource_key.toLowerCase()}`;
      const previous = groups.get(key);
      const entries = new Map((previous?.entries ?? []).map(entry => [timelineEntryKey(entry), entry]));
      for (const entry of group.entries) entries.set(timelineEntryKey(entry), entry);
      groups.set(key, { ...group,
        display_resource_ids: [...new Set([...(previous?.display_resource_ids ?? []), ...group.display_resource_ids])],
        entries: [...entries.values()] });
    }
    for (const entry of page.invalid_resources) invalid.set(timelineEntryKey(entry.entry), entry);
  }
  return { resources: [...groups.values()], invalid: [...invalid.values()] };
}

function knownTimelineTime(entry: ResourceTimelineEntry): number | null {
  const timestamp = entry.timestamp_state === 'known' && entry.event_at ? Date.parse(entry.event_at) : NaN;
  return Number.isFinite(timestamp) ? timestamp : null;
}

function TimelineEntry({ entry }: { entry: ResourceTimelineEntry }) {
  const actionId = entry.kind === 'proposal' ? entry.record.id : entry.record.action_id;
  const financialFields = ['estimated_monthly_savings_usd', 'estimated_monthly_savings', 'realized_monthly_savings_usd', 'realized_monthly_savings'];
  return <li className="ledger-timeline-entry">
    <div><strong>{entry.kind === 'proposal' ? 'Proposal' : 'Measurement'}</strong>{' '}
      {typeof actionId === 'string' && <Link to={`/actions?proposal=${encodeURIComponent(actionId)}`}>{actionId}</Link>}
    </div>
    <div>{knownTimelineTime(entry) !== null ? <time dateTime={entry.event_at!}>{new Date(entry.event_at!).toLocaleString()}</time> : `Timestamp ${entry.timestamp_state === 'missing' ? 'missing' : 'invalid'}`}</div>
    <div>Execution: {entry.execution_state.replace(/_/g, ' ')}. Linked action: {entry.linked_action_state === 'unresolved' ? 'Not resolved' : entry.linked_action_state.replace(/_/g, ' ')}.</div>
    {financialFields.filter(field => entry.record[field] !== undefined && entry.record[field] !== null).map(field => <div key={field}>
      {field.startsWith('estimated') ? 'Raw estimated monthly savings' : 'Raw observed monthly delta'} ({field}): {String(entry.record[field])}{' '}{String(entry.record.currency ?? (field.endsWith('_usd') ? 'USD' : 'currency unknown'))}
    </div>)}
    {entry.conflicts.length > 0 && <ul className="ledger-timeline-references" aria-label="Conflict references">
      {entry.conflicts.map(reference => <li key={reference.action_id}>
        <Link to={`/actions?proposal=${encodeURIComponent(reference.action_id)}`}>{reference.action_id}</Link>: {reference.resolution === 'available' ? 'Available' : 'Not resolved'}
        {reference.reason && ` (${reference.reason.replace(/_/g, ' ')})`}
      </li>)}
    </ul>}
    <details><summary>Original record</summary><pre>{JSON.stringify(entry.record, null, 2)}</pre></details>
  </li>;
}

function ResourceTimeline({ pages, loading, error, loadMore }: {
  pages: ResourceTimelinePage[]; loading: boolean; error: string | null; loadMore: () => void;
}) {
  const { resources, invalid } = mergeTimelinePages(pages);
  const cursor = pages.at(-1)?.next_cursor;
  const coverage = pages[0]?.visibility_scope === 'owner_only'
    ? 'Owner-only coverage of tenantless records; tenant-scoped records excluded'
    : pages[0]?.visibility_scope === 'owner_and_tenant'
      ? 'Owner-visible coverage within your tenant only'
      : 'Coverage not yet available';
  return <section className="ledger-timeline" aria-label="Resource timeline">
    <h2 className="harness-card-title">Resource timeline</h2>
    <p>{coverage}; partial, not resource-wide, even after all pages are loaded. Resource incarnation: unknown. Attribution: not evaluated. Conflict detection covers each page and referenced actions only.</p>
    {error && <MessageBar intent="warning"><MessageBarBody>Resource timeline partially available: {error} Existing savings measurements are unchanged.</MessageBarBody></MessageBar>}
    {pages.length > 0 && <p>{pages.length} page(s) loaded; {pages.reduce((count, page) => count + page.scanned_count, 0)} records scanned; {pages.reduce((count, page) => count + page.excluded_unscoped_count, 0)} unscoped records excluded.</p>}
    {resources.map(group => {
      const known = group.entries.filter(entry => knownTimelineTime(entry) !== null).sort((first, second) => knownTimelineTime(first)! - knownTimelineTime(second)!);
      const unknown = group.entries.filter(entry => knownTimelineTime(entry) === null);
      return <article key={group.resource_key} className="ledger-timeline-resource">
        <h3>{lastArmSegment(group.display_resource_ids[0] ?? group.resource_key)}</h3>
        <p>Scope: {group.scope_kind === 'subscription' ? 'Subscription' : 'Resource'}. Incarnation: unknown. Partial owner-visible {group.scope_kind === 'subscription' ? 'subscription' : 'resource'} history.</p>
        <ul className="ledger-timeline-identities" aria-label="Resource IDs">{group.display_resource_ids.map(id => <li key={id}>{id}</li>)}</ul>
        {known.length > 0 && <><h4>Known event times</h4><ol aria-label="Known event times">{known.map(entry => <TimelineEntry key={timelineEntryKey(entry)} entry={entry} />)}</ol></>}
        {unknown.length > 0 && <><h4>Unknown event times (no inferred order)</h4><ul aria-label="Unknown event times">{unknown.map(entry => <TimelineEntry key={timelineEntryKey(entry)} entry={entry} />)}</ul></>}
      </article>;
    })}
    {invalid.length > 0 && <div className="ledger-timeline-invalid"><h3>Invalid scope IDs</h3><p>Records that could not be assigned to a supported resource or subscription scope.</p><ul>{invalid.map(item => <TimelineEntry key={timelineEntryKey(item.entry)} entry={item.entry} />)}</ul></div>}
    {!loading && pages.length > 0 && resources.length === 0 && invalid.length === 0 && <p>No resource entries in the loaded pages.</p>}
    {loading && <Spinner size="small" label="Loading resource timeline..." />}
    {cursor && <Button icon={<ArrowDown24Regular />} onClick={loadMore} disabled={loading}>Load more</Button>}
    {!loading && pages.length > 0 && !cursor && <p>End of owner-visible pages. Resource-wide completeness remains unknown.</p>}
  </section>;
}

export default function SavingsLedgerPanel() {
  const { user, signedInWithEntra } = useAuth();
  const identity = JSON.stringify([user?.user_id, user?.tenant_id, user?.username, signedInWithEntra]);
  return <SavingsLedgerContent key={identity} />;
}

function SavingsLedgerContent() {
  const { features } = useFeatures();
  const [summary, setSummary] = useState<LedgerSummary | null>(null);
  const [proposals, setProposals] = useState<ActionProposal[]>([]);
  const [proposalLoadError, setProposalLoadError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [demoMode, setDemoMode] = useState<DemoModeState | 'checking'>('checking');
  const [timelinePages, setTimelinePages] = useState<ResourceTimelinePage[]>([]);
  const [timelineLoading, setTimelineLoading] = useState(false);
  const [timelineError, setTimelineError] = useState<string | null>(null);
  const timelineGeneration = useRef(0);
  const timelineBusy = useRef(false);
  const timelineCursors = useRef(new Set<string>());
  const timelineScope = useRef<ResourceTimelinePage | null>(null);

  const loadTimeline = useCallback(async (cursor?: string, reset = false) => {
    if (reset) {
      timelineGeneration.current += 1;
      timelineBusy.current = false;
      timelineCursors.current.clear();
      timelineScope.current = null;
      setTimelinePages([]);
    }
    if (timelineBusy.current) return;
    const generation = timelineGeneration.current;
    timelineBusy.current = true;
    setTimelineLoading(true);
    setTimelineError(null);
    try {
      const page = await ledgerApi.resourceTimeline(cursor);
      if (generation !== timelineGeneration.current) return;
      const validScope = typeof page.owner_id === 'string' && page.owner_id.length > 0 &&
        ((page.visibility_scope === 'owner_only' && page.tenant_id === null) ||
          (page.visibility_scope === 'owner_and_tenant' && typeof page.tenant_id === 'string' && page.tenant_id.length > 0));
      if (!validScope) throw new Error('Timeline response has missing or invalid visibility scope.');
      const scope = timelineScope.current;
      if (scope && (scope.owner_id !== page.owner_id || scope.tenant_id !== page.tenant_id || scope.visibility_scope !== page.visibility_scope)) {
        throw new Error('Timeline visibility scope changed between pages. Refresh to reload coverage.');
      }
      timelineScope.current = page;
      const pageKey = cursor ?? '';
      if (!timelineCursors.current.has(pageKey)) {
        timelineCursors.current.add(pageKey);
        setTimelinePages(previous => [...previous, page]);
      }
    } catch (err) {
      if (generation === timelineGeneration.current) setTimelineError(errorMessage(err));
    } finally {
      if (generation === timelineGeneration.current) {
        timelineBusy.current = false;
        setTimelineLoading(false);
      }
    }
  }, []);

  const refresh = useCallback(async () => {
    void loadTimeline(undefined, true);
    setLoading(true);
    setUnavailable(false);
    setError(null);
    setProposalLoadError(null);
    try {
      setSummary(await ledgerApi.summary());
      try {
        setProposals(features.action_center ? await actionsApi.list() : []);
      } catch (err) {
        setProposals([]);
        setProposalLoadError(errorMessage(err));
      }
    } catch (err) {
      if (isUnavailable(err)) {
        setUnavailable(true);
        setSummary(null);
      } else {
        setError(errorMessage(err));
      }
    } finally {
      setLoading(false);
    }
  }, [loadTimeline, features.action_center]);

  useEffect(() => {
    void refresh();
    return () => { timelineGeneration.current += 1; };
  }, [refresh]);

  useEffect(() => {
    let alive = true;
    void fetchDemoModeState().then((state) => {
      if (alive) setDemoMode(state);
    });
    return () => {
      alive = false;
    };
  }, []);

  const currency = summary?.currency ?? 'USD';
  const currencyUnit = formatCurrencyUnit(currency);
  const summaryComplete = summary?.summary_complete === true;
  const awaitingVerification = proposals.filter(proposal => proposal.status === 'executed' && !proposal.dismissed_at && !proposal.superseded_by);
  const proposalListComplete = Boolean(
    summaryComplete &&
    !proposalLoadError &&
    typeof summary?.proposal_count === 'number' &&
    summary.proposal_count === proposals.length,
  );
  const provenanceState = summaryProvenanceState(summary);
  const effectiveDemoMode = provenanceState === 'demo' || demoMode === 'demo'
    ? 'demo'
    : provenanceState === 'live' || demoMode === 'live'
      ? 'live'
      : demoMode;
  const recentItems = useMemo(() => {
    if (!summary) return [];
    return [...summary.items]
      .sort((left, right) => {
        const leftTime = left.verified_at ? Date.parse(left.verified_at) : 0;
        const rightTime = right.verified_at ? Date.parse(right.verified_at) : 0;
        return rightTime - leftTime;
      })
      .slice(0, 5);
  }, [summary]);

  const hasMeaningfulBaseline = Boolean(summary && summary.estimated_monthly_savings > 0);
  const realizationRate = summary && hasMeaningfulBaseline
    ? (summary.realized_monthly_savings / summary.estimated_monthly_savings) * 100
    : null;
  const adverseOutcome = Boolean(summary && summary.realized_monthly_savings < 0);
  const realizationFill = adverseOutcome
    ? 100
    : realizationRate === null
      ? 0
      : Math.max(0, Math.min(100, realizationRate));
  const realizationText = adverseOutcome
    ? 'Cost increase'
    : realizationRate === null
      ? 'Baseline unavailable'
      : `${Math.round(realizationRate)}%`;
  const realizationDetail = adverseOutcome ? 'observed' : realizationRate === null ? 'no baseline' : 'realized';
  const realizationAriaLabel = adverseOutcome
    ? `Observed cost increase of ${formatCurrency(Math.abs(summary?.realized_monthly_savings ?? 0), currency)} per month`
    : realizationRate === null
      ? `Savings realization baseline unavailable. Qualified observed result is ${formatCurrency(summary?.realized_monthly_savings, currency)} per month.`
      : `Savings realization is ${Math.round(realizationRate)} percent. Donut fill is capped at ${Math.round(realizationFill)} percent.`;

  return (
    <div className="panel-page savings-ledger-page">
      <div className="panel-header panel-header--inline">
        <div className="ledger-header-copy">
          <h1>Savings Ledger</h1>
        </div>
        <Tooltip content="Refresh savings ledger" relationship="label">
          <Button icon={<ArrowClockwise24Regular />} onClick={() => void refresh()} disabled={loading}>
            Refresh
          </Button>
        </Tooltip>
      </div>

      {effectiveDemoMode === 'demo' && (
        <MessageBar intent="warning">
          <MessageBarBody>
            Demo mode: observed cost deltas below are simulated from synthetic cost data — not real Azure billing.
          </MessageBarBody>
        </MessageBar>
      )}
      {effectiveDemoMode === 'unknown' && (
        <MessageBar intent="warning">
          <MessageBarBody>
            Data provenance could not be verified. Treat observed cost deltas as unconfirmed until the backend reports demo mode or evidence provenance.
          </MessageBarBody>
        </MessageBar>
      )}

      {loading && (
        <div className="panel-card panel-empty">
          <Spinner label="Loading savings ledger..." />
        </div>
      )}

      {!loading && unavailable && (
        <div className="panel-card panel-empty">Savings Ledger isn't enabled on this backend yet.</div>
      )}

      {!loading && error && <div className="panel-error">{error}</div>}

      {!loading && !unavailable && !error && summary && (
        <>
          {summaryComplete && <div className="ledger-summary-band" role="group" aria-label="Savings summary">
            {features.action_center && <div className="panel-stat ledger-stat--primary">
              <div className="ledger-stat-heading"><span className="panel-stat__label">Estimated monthly opportunity</span><ArrowTrending24Regular aria-hidden="true" /></div>
              <div className="panel-stat__value">{formatCurrency(summary.estimated_monthly_savings, currency)}</div>
              <div className="ledger-stat-note">Eligible proposal scenario</div>
            </div>}
            <div className="panel-stat">
              <div className="ledger-stat-heading"><span className="panel-stat__label">Qualified observed delta</span><Money24Regular aria-hidden="true" /></div>
              <div className="panel-stat__value" style={{ color: adverseOutcome ? 'var(--colorPaletteRedForeground1)' : undefined }}>{formatCurrency(summary.realized_monthly_savings, currency)}</div>
              <div className="ledger-stat-note">{adverseOutcome ? '30-day cost increase' : '30-day run-rate'}</div>
            </div>
            {typeof summary.verified_action_count === 'number' && <div className="panel-stat">
              <div className="ledger-stat-heading"><span className="panel-stat__label">Measured actions</span><ShieldCheckmark24Regular aria-hidden="true" /></div>
              <div className="panel-stat__value">{summary.verified_action_count}</div>
              <div className="ledger-stat-note">Qualified observations</div>
            </div>}
          </div>}

          {(timelineError || !summaryComplete || Boolean(summary.attribution_conflict_count || summary.provisional_entry_count) || proposalLoadError ||
            awaitingVerification.length > 0 || (!proposalLoadError && !proposalListComplete) || summary.items_status === 'partial') && (
            <MessageBar intent="warning" className="ledger-alert"><MessageBarBody><ul>
              {!summaryComplete && <li>{summary.summary_complete === false
                ? `Portfolio totals are unavailable because the summary reached the ${summary.summary_record_limit_per_type ?? 500}-record limit for proposals or measurements. Details include returned records only.`
                : 'Portfolio totals are unavailable because the backend did not report summary completeness. Details include returned records only.'}</li>}
              {Boolean(summary.attribution_conflict_count || summary.provisional_entry_count) && <li>{summary.attribution_conflict_count ?? 0} overlapping measurements and {summary.provisional_entry_count ?? 0} provisional measurements are excluded from qualified totals. Do not sum overlapping deltas.</li>}
              {proposalLoadError && <li>Current proposal status and awaiting-verification count could not be loaded. Measurements remain available.</li>}
              {awaitingVerification.length > 0 && <li>{proposalListComplete ? awaitingVerification.length : `At least ${awaitingVerification.length}`} executed action{awaitingVerification.length === 1 ? '' : 's'} awaiting measurement.{!proposalListComplete && ' The proposal list is partial or capped, so the total is not known.'}</li>}
              {!proposalLoadError && awaitingVerification.length === 0 && !proposalListComplete && <li>Awaiting-verification count is unavailable because the current proposal list is partial or capped.</li>}
              {timelineError && <li>Resource timeline partially available: {timelineError} Existing savings measurements are unchanged.</li>}
              {summary.items_status === 'partial' && <li>Ledger entries are partially available: {summary.items_error || 'entry retrieval failed'}. Summary totals remain available, but an empty detail list is not evidence that no measurements exist.</li>}
            </ul></MessageBarBody></MessageBar>
          )}

          {summaryComplete && <section className={`ledger-visual${adverseOutcome ? ' ledger-visual--adverse' : ''}`} aria-label="Savings realization">
            <div className="ledger-visual-copy">
              <div className="ledger-chart-heading"><span className="ledger-eyebrow">Performance</span><h2>Savings realization</h2><p>{currencyUnit} qualified monthly comparison</p></div>
              <div className="ledger-gauge-values"><span>{features.action_center ? 'Estimated baseline' : 'Estimate unavailable'}</span><span>Qualified observed result</span></div>
            </div>
            <div className={`ledger-donut${adverseOutcome ? ' ledger-donut--adverse' : realizationRate === null ? ' ledger-donut--empty' : ''}`} role="img" aria-label={realizationAriaLabel}>
              <svg viewBox="0 0 120 120" aria-hidden="true" focusable="false">
                <circle className="ledger-donut-track" cx="60" cy="60" r="50" pathLength="100" />
                <circle className="ledger-donut-value" cx="60" cy="60" r="50" pathLength="100" style={{ strokeDasharray: `${realizationFill} 100` }} />
              </svg>
              <div className="ledger-donut-label"><strong>{realizationText}</strong><span>{realizationDetail}</span></div>
            </div>
          </section>}

          <section className="ledger-results" aria-labelledby="ledger-results-title">
            <div className="ledger-results-heading">
              <div><span className="ledger-eyebrow">Latest evidence</span><h2 id="ledger-results-title">{summaryComplete ? 'Recent measured results' : 'Returned measurement records'}</h2></div>
              {typeof summary.unique_measured_resource_count === 'number' && <span>{summary.verified_action_count ?? summary.items.length} measured actions across {summary.unique_measured_resource_count} unique resources</span>}
              {summary.items.length > 0 && <Link to="/actions">Review proposals in Action Center</Link>}
            </div>
            {summary.items.length === 0 && summary.items_status === 'available' ? <div className="panel-empty">
              <div><strong>No verified results yet</strong><p>Measured outcomes appear after an executed action is explicitly verified.</p></div>
              <Link to="/actions">Open Action Center</Link>
            </div> : summary.items.length === 0 ? <div className="panel-empty" role="status">
              <div><strong>Verified result details unavailable</strong><p>Measurement details could not be loaded. Summary totals above remain available.</p></div>
            </div> : <div className="ledger-result-list" role="list">
              {recentItems.map(item => <article className="ledger-result-card" role="listitem" key={item.id || item.action_id || item.target}>
                <div className="ledger-result-main"><span className="ledger-result-target" title={item.target}>{lastArmSegment(item.target)}</span><span className="ledger-row-badge">{evidenceStatusLabel(item.attribution_status)}</span></div>
                <strong className="ledger-result-value" style={{ color: item.realized_monthly_savings < 0 ? 'var(--colorPaletteRedForeground1)' : undefined }}>
                  {formatCurrency(item.realized_monthly_savings, currency)}<span>{item.realized_monthly_savings < 0 ? ' Observed cost increase' : ' observed / month'}</span>
                </strong>
                <span className="ledger-result-date">{formatDate(item.verified_at)}</span>
                <Link to={`/actions?proposal=${encodeURIComponent(item.action_id || item.id)}`}>View action</Link>
              </article>)}
            </div>}
          </section>

          <details className="ledger-disclosure ledger-technical ledger-evidence">
            <summary>Evidence, scope &amp; methodology</summary>
            <div className="ledger-evidence-content">
              {summary.items.length > 0 && <section aria-labelledby="ledger-raw-measurements-title">
                <h2 id="ledger-raw-measurements-title">Raw measurement records</h2>
                <div className="harness-table-wrap ledger-history-scroll" tabIndex={0} role="region" aria-label="Measurement history">
                  <table className="panel-table ledger-measurements" aria-label="Cost measurements">
                  <thead>
                    <tr>
                      <th>Target</th>
                      <th>Action ID</th>
                      <th className="harness-number">Estimated</th>
                      <th className="harness-number">Observed monthly delta</th>
                      <th>Evidence status</th>
                      <th className="harness-number">Difference vs estimate</th>
                      <th>Method</th>
                      <th className="harness-number">Window days</th>
                      <th>Measured</th>
                    </tr>
                  </thead>
                  <tbody>
                    {summary.items.map((item) => {
                      const delta = item.realized_monthly_savings - item.estimated_monthly_savings;
                      return (
                        <tr key={item.id || item.action_id || item.target}>
                          <td data-label="Target" className="harness-target" title={item.target}>
                            {lastArmSegment(item.target)}
                          </td>
                          <td data-label="Action ID" className="harness-monospace">{item.action_id || '—'}</td>
                          <td data-label="Estimated" className="harness-number">{formatCurrency(item.estimated_monthly_savings, currency)}</td>
                          <td data-label="Observed monthly delta" className="harness-number ledger-observed-cell" style={{ color: item.realized_monthly_savings < 0 ? 'var(--colorPaletteRedForeground1)' : undefined }}>
                            {formatCurrency(item.realized_monthly_savings, currency)}
                            {item.realized_monthly_savings < 0 && <span className="ledger-row-inline-note">Cost increase</span>}
                          </td>
                          <td data-label="Evidence status" className="ledger-evidence-cell">
                            <div className="ledger-row-status">
                              <span className="ledger-row-badge">{evidenceStatusLabel(item.attribution_status)}</span>
                              {Boolean(item.conflicting_action_ids?.length) && <span className="ledger-row-meta">Conflicts: {item.conflicting_action_ids?.join(', ')}</span>}
                            </div>
                            <details className="ledger-row-details">
                              <summary>Evidence windows</summary>
                              <div>{item.target}</div>
                              <div>Before: {String(item.raw.before_start ?? 'Unknown')} to {String(item.raw.before_end ?? 'Unknown')}</div>
                              <div>After: {String(item.raw.after_start ?? 'Unknown')} to {String(item.raw.after_end ?? 'Unknown')}</div>
                            </details>
                          </td>
                          <td data-label="Difference vs estimate" className="harness-number">{formatCurrency(delta, currency)}</td>
                          <td data-label="Method" className="ledger-method-cell">
                            {item.verification_method?.startsWith('demo') ? (
                              <span className="action-sim-chip" title={item.verification_method}>
                                Simulated (demo)
                              </span>
                            ) : (
                              <span className="ledger-method-text">{item.verification_method || '—'}</span>
                            )}
                          </td>
                          <td data-label="Window days" className="harness-number">{item.verification_window_days ?? '—'}</td>
                          <td data-label="Measured">{formatDate(item.verified_at)}</td>
                        </tr>
                      );
                    })}
                  </tbody>
                  </table>
                </div>
              </section>}
              <ResourceTimeline pages={timelinePages} loading={timelineLoading} error={timelineError}
                loadMore={() => void loadTimeline(timelinePages.at(-1)?.next_cursor ?? undefined)} />
              <section className="ledger-about" aria-labelledby="ledger-methodology-title">
                <h2 id="ledger-methodology-title">How figures are calculated</h2>
                <dl>
                  <div><dt>Estimated opportunity</dt><dd>Current eligible proposals; one selected scenario per resource. Alternatives and compatible interventions are not automatically additive.</dd></div>
                  <div><dt>Qualified observed run-rate delta</dt><dd>Before/after daily cost comparison extrapolated to 30 days. It is not invoice-reconciled savings or proof that an action caused the change.</dd></div>
                  <div><dt>Included measurements</dt><dd>Only measurements meeting current qualification rules contribute to the aggregate. Conflicted, provisional, and simulated records remain visible in evidence.</dd></div>
                  <div><dt>Coverage</dt><dd>Portfolio totals appear only when the backend confirms summary coverage. Resource history remains owner-visible and partial, not a complete account of resource changes.</dd></div>
                </dl>
              </section>
            </div>
          </details>
        </>
      )}
    </div>
  );
}
