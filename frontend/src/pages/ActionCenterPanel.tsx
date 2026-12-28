import { memo, useCallback, useEffect, useMemo, useRef, useState, type ChangeEvent } from 'react';
import { useSearchParams } from 'react-router-dom';
import {
  Button,
  Input,
  MessageBar,
  MessageBarBody,
  MessageBarTitle,
  Spinner,
  Textarea,
  Tooltip,
} from '@fluentui/react-components';
import {
  Add24Regular,
  ArrowClockwise24Regular,
  CheckmarkCircle24Regular,
  PlayCircle24Regular,
  ShieldCheckmark24Regular,
  Wallet24Regular,
  Layer24Regular,
} from '@fluentui/react-icons';
import {
  actionsApi,
  NON_EXECUTABLE_TYPES,
  actionErrorMessage,
  errorMessage,
  existingRetryId,
  fetchDemoMode,
  isUnavailable,
  type ActionPreflight,
  type ActionProposal,
} from '../api/harnessApi';
import CreateProposalForm from './CreateProposalForm';
import ActionCenterTimeMachine from './ActionCenterTimeMachine';
import PayloadRecoveryForm from './PayloadRecoveryForm';
import FilteredActionRows from '../components/FilteredActionRows';
import {
  canCurrentUserApprove,
  canExecute,
  canPreflightVmResize,
  isCurrentPreflightRequest,
  recoveryMode,
  RECOVERY_TEXT,
  wasRejectedForVmResizeAuthorization,
} from '../utils/actionRecovery';
import {
  actionFailureDetailRows,
  actionFailureDetailsFromError,
  formatActionFailureDetails,
  normalizeActionFailureDetails,
  summarizeActionFailure,
  type ActionFailureDetails,
} from '../utils/actionFailure';
import {
  approvalOutcomeMessage,
  canDismissAction,
  canRetryAction,
  estimatedSavingsTotals,
  filterActionProposals,
  isReconciliationAcknowledgement,
} from '../utils/actionCenter';
import './Panels.css';
import '../components/ActionConfirmation.css';
import { useAuth } from '../contexts/AuthContext';
import './ActionCenter.css';

type ActionCenterView = 'active' | 'approval_queue' | 'history' | 'all';
type ProposalStatusFilter = 'all' | 'dismissed' | 'proposed' | 'approved' | 'executing' | 'executed' | 'verified' | 'rejected' | 'failed' | 'reconciliation_required' | 'rolled_back' | 'handoff_completed';

const STATUS_FILTERS: Array<{ value: ProposalStatusFilter; label: string }> = [
  { value: 'all', label: 'All statuses' },
  { value: 'proposed', label: 'Proposed' },
  { value: 'approved', label: 'Approved' },
  { value: 'executing', label: 'Executing' },
  { value: 'executed', label: 'Executed' },
  { value: 'verified', label: 'Verified' },
  { value: 'rejected', label: 'Rejected' },
  { value: 'failed', label: 'Failed' },
  { value: 'reconciliation_required', label: 'Reconciliation required' },
  { value: 'rolled_back', label: 'Rolled back' },
  { value: 'handoff_completed', label: 'Handoff completed' },
  { value: 'dismissed', label: 'Dismissed' },
];
type ActionKind = 'approve' | 'reject' | 'execute' | 'verify';
type BusyAction = ActionKind | 'dismiss' | 'retry' | 'withdraw_approval' | 'complete_handoff';
type Notice = {
  kind: 'success' | 'error' | 'info';
  title: string;
  text: string;
  failure?: ActionFailureDetails | null;
};


function sameActor(value: unknown, candidates: string[]): boolean {
  return typeof value === 'string' && candidates.includes(value.trim().toLowerCase());
}

function currentActorApproved(proposal: ActionProposal, user: Record<string, unknown> | null): boolean {
  if (!user) return false;
  const candidates = [user.user_id, user.username].filter((value): value is string => typeof value === 'string' && Boolean(value.trim())).map(value => value.trim().toLowerCase());
  return candidates.length > 0 && Boolean(proposal.approvals?.some(approval =>
    sameActor(approval.user_id, candidates) || sameActor(approval.username, candidates)));
}

function reservationHandoffComplete(proposal: ActionProposal): boolean {
  if (proposal.reservation_handoff_completed_at) return true;
  const raw = proposal.raw;
  if (typeof raw.external_handoff_completed_at === 'string' || typeof (raw.reservation_handoff as Record<string, unknown> | undefined)?.completed_at === 'string') return true;
  for (const key of ['audit', 'audit_log', 'audit_events', 'timeline', 'timeline_events', 'lifecycle_events', 'events']) {
    const facts = raw[key];
    if (!Array.isArray(facts)) continue;
    if (facts.some(value => {
      if (!value || typeof value !== 'object') return false;
      const fact = value as Record<string, unknown>;
      const kind = String(fact.event_type ?? fact.type ?? fact.kind ?? '').toLowerCase().replace(/[ -]+/g, '_');
      return ['reservation_handoff_completed', 'external_handoff_completed'].includes(kind);
    })) return true;
  }
  return false;
}

function subscriptionId(proposal: ActionProposal): string | null {
  const candidates = [proposal.target, proposal.proposed.subscription_id, proposal.current.subscription_id];
  for (const candidate of candidates) {
    if (typeof candidate !== 'string') continue;
    const armMatch = candidate.match(/(?:^|\/)subscriptions\/([^/?#]+)/i);
    const value = armMatch?.[1] ?? (/^[0-9a-f-]{36}$/i.test(candidate.trim()) ? candidate.trim() : null);
    if (value) return value;
  }
  return null;
}

function humanize(value: string): string {
  return value
    .replace(/[_-]+/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/\b\w/g, (c) => c.toUpperCase());
}

function shortTarget(target: string): string {
  const clean = target.split('?')[0].replace(/\/+$/, '');
  const parts = clean.split('/').filter(Boolean);
  return parts[parts.length - 1] || target || 'Unknown target';
}

function formatCurrency(value: number, currency: string, currencyDisplay: 'symbol' | 'code' = 'symbol'): string {
  try {
    return new Intl.NumberFormat(undefined, {
      style: 'currency',
      currency: currency || 'USD',
      currencyDisplay,
      maximumFractionDigits: 0,
    }).format(value);
  } catch {
    return `${currency || 'USD'} ${Math.round(value).toLocaleString()}`;
  }
}

function formatDate(value?: string | null): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString();
}

function stringify(value: unknown): string {
  if (value === null || value === undefined) return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function prettyJson(value: unknown): string {
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return stringify(value);
  }
}

function badgeClass(prefix: string, value: string): string {
  return `action-badge action-badge--${prefix}-${value.toLowerCase().replace(/[^a-z0-9]+/g, '-')}`;
}

function Badge({ label, className, title }: { label: string; className: string; title?: string }) {
  return (
    <span className={className} title={title}>
      {label}
    </span>
  );
}

function KeyValueList({ label, values }: { label: string; values: Record<string, unknown> }) {
  const entries = Object.entries(values);
  return (
    <div className="confirmation-params action-detail-section">
      <span className="params-label">{label}</span>
      {typeof values.description === 'string' && <p className="action-change-description">{values.description}</p>}
      <div className="params-list">
        {entries.length === 0 ? (
          <div className="param-item">
            <span className="param-value">—</span>
          </div>
        ) : (
          entries.filter(([key]) => key !== 'description').slice(0, 4).map(([key, value]) => (
            <div className="param-item" key={key}>
              <span className="param-key">{humanize(key)}</span>
              <span className="param-value">{value && typeof value === 'object' ? `${Array.isArray(value) ? value.length : Object.keys(value).length} ${key === 'tags' ? 'tags' : 'entries'}` : stringify(value)}</span>
            </div>
          ))
        )}
      </div>
      {entries.filter(([key]) => key !== 'description').length > 4 && <span className="action-change-more">Additional fields in original evidence</span>}
    </div>
  );
}

function DetailJson({ title, value }: { title: string; value?: Record<string, unknown> | null }) {
  if (!value || Object.keys(value).length === 0) return null;
  return (
    <div className="action-detail-section">
      <span className="params-label">{title}</span>
      <pre className="action-json">{prettyJson(value)}</pre>
    </div>
  );
}

function failureTitleFor(action: BusyAction | ActionKind): string {
  switch (action) {
    case 'approve':
      return 'Approval failed';
    case 'reject':
      return 'Rejection failed';
    case 'execute':
      return 'Execution failed';
    case 'verify':
      return 'Verification failed';
    case 'dismiss':
      return 'Dismissal failed';
    case 'retry':
      return 'Retry failed';
    case 'withdraw_approval':
      return 'Approval withdrawal failed';
    case 'complete_handoff':
      return 'Handoff acknowledgement failed';
    default:
      return 'Action failed';
  }
}

function successText(kind: ActionKind, proposal: ActionProposal): string {
  const actionName = humanize(proposal.type);
  const target = shortTarget(proposal.target);
  if (kind === 'approve') return `Approved ${actionName} for ${target}.`;
  if (kind === 'reject') return `Rejected ${actionName} for ${target}.`;
  if (kind === 'execute') return `Executed ${actionName} for ${target}.`;
  return `Verified ${actionName} for ${target}.`;
}

function noticeFromError(title: string, err: unknown): Notice {
  const failure = actionFailureDetailsFromError(err);
  const summary = summarizeActionFailure(failure);
  return {
    kind: 'error',
    title,
    text: summary?.summary || actionErrorMessage(err),
    failure,
  };
}

function failureFromProposal(proposal: ActionProposal): ActionFailureDetails | null {
  if (!proposal.execution_failure && !proposal.execution_error) return null;
  return normalizeActionFailureDetails({
    ...(proposal.execution_failure ?? {}),
    message: proposal.execution_failure?.message || proposal.execution_error || undefined,
    execution_attempt_id: proposal.execution_failure?.execution_attempt_id || proposal.execution_attempt_id,
  });
}

function FailurePanel({ details }: { details?: ActionFailureDetails | null }) {
  const summary = summarizeActionFailure(details);
  const rows = actionFailureDetailRows(details);
  if (!summary && rows.length === 0) return null;
  const copyDetails = () => {
    if (!details) return;
    void navigator.clipboard?.writeText(formatActionFailureDetails(details));
  };
  return (
    <div className="action-failure-panel">
      {summary && (
        <>
          <div className="action-failure-panel__summary">{summary.summary}</div>
          <div className="action-failure-panel__next">
            <strong>Next step:</strong> {summary.nextStep}
          </div>
        </>
      )}
      {rows.length > 0 && (
        <details className="action-failure-panel__details">
          <summary>Azure details</summary>
          <dl>
            {rows.map(([label, value]) => (
              <div key={label}>
                <dt>{label}</dt>
                <dd>{value}</dd>
              </div>
            ))}
          </dl>
          <button type="button" className="inline-btn" onClick={copyDetails}>
            Copy details
          </button>
        </details>
      )}
    </div>
  );
}

function TagDiff({ result }: { result?: Record<string, unknown> | null }) {
  const before = result?.before_tags;
  const after = result?.after_tags;
  if (!before || !after || typeof before !== 'object' || typeof after !== 'object') return null;
  const beforeTags = before as Record<string, unknown>;
  const afterTags = after as Record<string, unknown>;
  const keys = Array.from(new Set([...Object.keys(beforeTags), ...Object.keys(afterTags)])).sort();
  if (keys.length === 0) return null;
  return (
    <div className="action-detail-section action-tag-diff">
      <span className="params-label">Tag changes</span>
      <div className="action-tag-diff__table" role="table" aria-label="Before and after tag changes">
        <div role="row" className="action-tag-diff__header">
          <span role="columnheader">Tag</span>
          <span role="columnheader">Before</span>
          <span role="columnheader">After</span>
        </div>
        {keys.map((key) => (
          <div role="row" className="action-tag-diff__row" key={key}>
            <span role="cell">{key}</span>
            <span role="cell">{stringify(beforeTags[key])}</span>
            <span role="cell">{stringify(afterTags[key])}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

const ActionRow = memo(function ActionRow({
  proposal,
  selected,
  onSelect,
}: {
  proposal: ActionProposal;
  selected: boolean;
  onSelect: (id: string) => void;
}) {
  const target = shortTarget(proposal.target);
  return (
    <button
      type="button"
      className={`panel-list__row action-row${selected ? ' action-row--selected' : ''}`}
      onClick={() => onSelect(proposal.id)}
      aria-current={selected ? 'true' : undefined}
    >
      <div className="panel-list__row-head">
        <Layer24Regular className="action-row__icon" aria-hidden="true" />
        <div className="panel-list__row-title">
          {humanize(proposal.type)}
          <span className="action-row__target" title={proposal.target}>
            {target}
          </span>
        </div>
        <Badge label={proposal.status} className={badgeClass('status', proposal.status)} />
        {proposal.dismissed_at && (
          <Badge label="Hidden from estimate" className={badgeClass('status', 'dismissed')} />
        )}
      </div>
      <div className="panel-list__row-body action-row__body">
        <Badge label={`${humanize(proposal.risk)} risk`} className={badgeClass('risk', proposal.risk)} />
        <span className="action-row__savings">
          {formatCurrency(proposal.estimated_monthly_savings, proposal.currency)}/mo
        </span>
      </div>
    </button>
  );
});

export default function ActionCenterPanel() {
  const { user, signedInWithEntra } = useAuth();
  const identity = JSON.stringify([user?.user_id, user?.tenant_id, user?.username, signedInWithEntra]);
  return <ActionCenterContent key={identity} />;
}

function ActionCenterContent() {
  const { user } = useAuth();
  const [searchParams] = useSearchParams();
  const linkedProposalId = searchParams.get('proposal');
  const [items, setItems] = useState<ActionProposal[]>([]);
  const [approvalQueueItems, setApprovalQueueItems] = useState<ActionProposal[]>([]);
  const [selectedId, setSelectedId] = useState<string | null>(linkedProposalId);
  const [view, setView] = useState<ActionCenterView>('active');
  const [statusFilter, setStatusFilter] = useState<ProposalStatusFilter>('all');
  const [proposalSearch, setProposalSearch] = useState('');
  const [approvalQueueLoading, setApprovalQueueLoading] = useState(false);
  const [approvalQueueError, setApprovalQueueError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [unavailable, setUnavailable] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<Notice | null>(null);
  const [busyAction, setBusyAction] = useState<BusyAction | null>(null);
  const [rejectReason, setRejectReason] = useState('');
  const [dismissReason, setDismissReason] = useState('');
  const [confirmExecute, setConfirmExecute] = useState(false);
  const [preflightResult, setPreflightResult] = useState<{
    actionId: string;
    result: ActionPreflight;
  } | null>(null);
  const [preflightError, setPreflightError] = useState<{
    actionId: string;
    message: string;
  } | null>(null);
  const [preflightBusy, setPreflightBusy] = useState(false);
  const [verifyWindowDays, setVerifyWindowDays] = useState(7);
  const [showCreate, setShowCreate] = useState(false);
  const [demoMode, setDemoMode] = useState(false);
  const [timelineRefreshVersion, setTimelineRefreshVersion] = useState(0);
  const [workspace, setWorkspace] = useState<'review' | 'timeline'>('review');
  const mountedRef = useRef(true);
  const readVersionRef = useRef(0);
  const navigationVersionRef = useRef(0);
  const preflightRequestIdRef = useRef(0);
  const viewRef = useRef(view);
  viewRef.current = view;
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      readVersionRef.current += 1;
      preflightRequestIdRef.current += 1;
    };
  }, []);

  const invalidateReads = useCallback(() => {
    readVersionRef.current += 1;
    setLoading(false);
    setApprovalQueueLoading(false);
  }, []);

  const recordedMutation = useCallback(() => {
    invalidateReads();
    setTimelineRefreshVersion(version => version + 1);
  }, [invalidateReads]);

  useEffect(() => {
    let alive = true;
    void fetchDemoMode().then((on) => {
      if (alive) setDemoMode(on);
    });
    return () => {
      alive = false;
    };
  }, []);

  const isApprovalQueue = view === 'approval_queue';
  const visibleItems = useMemo(
    () => {
      const inView = isApprovalQueue ? approvalQueueItems : filterActionProposals(items, view);
      const proposals = statusFilter === 'all' ? inView : filterActionProposals(inView, statusFilter);
      const query = proposalSearch.trim().toLowerCase();
      return query ? proposals.filter(proposal =>
        [humanize(proposal.type), proposal.target, proposal.environment, proposal.status].some(value => value?.toLowerCase().includes(query))) : proposals;
    },
    [approvalQueueItems, isApprovalQueue, items, view, statusFilter, proposalSearch],
  );
  const selected = useMemo(
    () => visibleItems.find((item) => item.id === selectedId) ?? visibleItems[0] ?? null,
    [visibleItems, selectedId],
  );
  const selectedActionIdRef = useRef<string | null>(selected?.id ?? null);
  selectedActionIdRef.current = selected?.id ?? null;

  const selectedSimulated = useMemo(() => {
    if (!selected) return false;
    if (demoMode) return true;
    const provenance = selected.raw.estimated_savings as { provenance?: { simulated?: unknown } } | undefined;
    return (
      selected.execution_result?.mode === 'demo' ||
      selected.dry_run_result?.mode === 'demo' ||
      selected.raw.blast_radius_source === 'demo' ||
      provenance?.provenance?.simulated === true
    );
  }, [selected, demoMode]);

  const selectedFailure = useMemo(() => (selected ? failureFromProposal(selected) : null), [selected]);
  const selectedHandoffComplete = selected ? reservationHandoffComplete(selected) : false;
  const selectedSubscriptionId = selected ? subscriptionId(selected) : null;
  const canWithdrawSelectedApproval = Boolean(selected && ['proposed', 'approved'].includes(selected.status)
    && currentActorApproved(selected, user)
    && (selected.type !== 'buy_reservation' || !selectedHandoffComplete));

  const stats = useMemo(() => {
    return {
      pending: items.filter((item) => item.status === 'proposed' && !item.dismissed_at && !item.payload_issue).length,
      savings: estimatedSavingsTotals(items),
    };
  }, [items]);
  const awaitingApprovalCount = isApprovalQueue
    ? approvalQueueItems.filter(proposal => proposal.status === 'proposed').length
    : stats.pending;

  const loadProposals = useCallback(async (fromApprovalQueue = false): Promise<ActionProposal[] | null> => {
    const requestId = ++readVersionRef.current;
    const navigation = navigationVersionRef.current;
    const current = () => mountedRef.current && requestId === readVersionRef.current &&
      (!fromApprovalQueue || navigation === navigationVersionRef.current);
    setLoading(!fromApprovalQueue);
    setApprovalQueueLoading(fromApprovalQueue);
    if (fromApprovalQueue) setApprovalQueueError(null);
    else { setError(null); setUnavailable(false); }
    try {
      const [proposals, ownerProposals] = await Promise.all([
        fromApprovalQueue ? actionsApi.approvalQueue() : Promise.resolve([]),
        actionsApi.list(),
      ]);
      if (!current()) return null;
      setItems(ownerProposals);
      if (!fromApprovalQueue) return ownerProposals;
      const ownProposals = ownerProposals.filter(proposal => canCurrentUserApprove(proposal, false) &&
        !proposal.dismissed_at && !['deny', 'denied', 'blocked'].includes(proposal.policy_decision));
      const combined = [...proposals, ...ownProposals.filter(proposal => !proposals.some(item => item.id === proposal.id))];
      setApprovalQueueItems(combined);
      return combined;
    } catch (err) {
      if (!current()) return null;
      const message = `Proposal refresh failed: ${errorMessage(err)} Use Refresh to retry.`;
      if (fromApprovalQueue) setApprovalQueueError(message);
      else {
        setError(message);
        if (isUnavailable(err)) setUnavailable(true);
      }
      return null;
    } finally {
      if (current()) {
        setLoading(false);
        setApprovalQueueLoading(false);
      }
    }
  }, []);
  const loadApprovalQueue = useCallback(() => loadProposals(true), [loadProposals]);

  const replaceItem = useCallback((updated: ActionProposal, fromApprovalQueue = false) => {
    if (fromApprovalQueue) {
      setApprovalQueueItems((current) => current.map((item) => (item.id === updated.id ? updated : item)));
    }
    setItems((current) => current.map((item) => (item.id === updated.id ? updated : item)));
  }, []);

  const refreshAfterFailedMutation = useCallback(async (fromApprovalQueue = false) => {
    await loadProposals(fromApprovalQueue);
  }, [loadProposals]);

  const refresh = useCallback(async () => {
    const navigation = navigationVersionRef.current;
    setNotice(null);
    const proposals = await loadProposals(!linkedProposalId && viewRef.current === 'approval_queue');
    if (!proposals || !mountedRef.current || navigation !== navigationVersionRef.current) return;

    if (linkedProposalId) {
      const ownerProposal = proposals?.find((item) => item.id === linkedProposalId);
      if (ownerProposal) {
        setView('all');
        setStatusFilter('all');
        setProposalSearch('');
        setSelectedId(ownerProposal.id);
      } else {
        const queue = await loadApprovalQueue();
        if (!queue || !mountedRef.current || navigation !== navigationVersionRef.current) return;
        const linkedProposal = queue?.find((item) => item.id === linkedProposalId);
        if (linkedProposal) {
          setView('approval_queue');
          setStatusFilter('all');
          setSelectedId(linkedProposal.id);
        } else {
          setView('all');
          setStatusFilter('all');
          setSelectedId(null);
          setNotice({
            kind: 'info',
            title: 'Proposal unavailable',
            text: 'This proposal is unavailable or you are not eligible to approve it.',
          });
        }
      }
    }
  }, [linkedProposalId, loadApprovalQueue, loadProposals]);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    setRejectReason('');
    setDismissReason('');
    setConfirmExecute(false);
    preflightRequestIdRef.current += 1;
    setPreflightResult(null);
    setPreflightError(null);
    setPreflightBusy(false);
  }, [selected?.id]);

  const runPreflight = useCallback(async () => {
    if (!selected || selected.type !== 'vm_resize') return;
    const actionId = selected.id;
    const requestId = ++preflightRequestIdRef.current;
    setPreflightResult(null);
    setPreflightError(null);
    setPreflightBusy(true);
    try {
      const result = await actionsApi.preflight(actionId);
      if (
        isCurrentPreflightRequest(
          requestId,
          actionId,
          preflightRequestIdRef.current,
          selectedActionIdRef.current,
        )
      ) {
        setPreflightResult({ actionId, result });
      }
    } catch (err) {
      if (
        isCurrentPreflightRequest(
          requestId,
          actionId,
          preflightRequestIdRef.current,
          selectedActionIdRef.current,
        )
      ) {
        setPreflightError({ actionId, message: errorMessage(err) });
      }
    } finally {
      if (requestId === preflightRequestIdRef.current) setPreflightBusy(false);
    }
  }, [selected]);

  const runAction = useCallback(
    async (kind: ActionKind) => {
      if (!selected) return;
      const navigation = navigationVersionRef.current;
      invalidateReads();
      setBusyAction(kind);
      setNotice(null);
      try {
        let updated: ActionProposal;
        if (kind === 'approve') updated = await actionsApi.approve(selected.id);
        else if (kind === 'reject') updated = await actionsApi.reject(selected.id, rejectReason.trim());
        else if (kind === 'execute') updated = await actionsApi.execute(selected.id);
        else updated = await actionsApi.verify(selected.id, verifyWindowDays);

        if (!mountedRef.current) return;
        recordedMutation();
        replaceItem(updated, isApprovalQueue);
        if (kind === 'approve' && viewRef.current === 'approval_queue') {
          await loadApprovalQueue();
        }
        if (!mountedRef.current) return;
        if (selectedActionIdRef.current === selected.id) {
          setRejectReason('');
          setConfirmExecute(false);
        }
        setNotice({
          kind: 'success',
          title: 'Success',
          text: kind === 'approve' ? approvalOutcomeMessage(updated) : successText(kind, updated),
        });
      } catch (err) {
        if (!mountedRef.current) return;
        if (selectedActionIdRef.current === selected.id) setConfirmExecute(false);
        setNotice(noticeFromError(failureTitleFor(kind), err));
        if (navigation === navigationVersionRef.current) await refreshAfterFailedMutation(isApprovalQueue);
      } finally {
        if (mountedRef.current) setBusyAction(null);
      }
    },
    [invalidateReads, isApprovalQueue, loadApprovalQueue, recordedMutation, refreshAfterFailedMutation, rejectReason, replaceItem, selected, verifyWindowDays],
  );

  const runLifecycleAction = useCallback(async (kind: 'withdraw_approval' | 'complete_handoff') => {
    if (!selected) return;
    const actionId = selected.id;
    const navigation = navigationVersionRef.current;
    invalidateReads();
    setBusyAction(kind);
    setNotice(null);
    try {
      const updated = kind === 'withdraw_approval'
        ? await actionsApi.withdrawMyApproval(actionId)
        : await actionsApi.completeReservationHandoff(actionId);
      if (!mountedRef.current) return;
      recordedMutation();
      replaceItem(updated, isApprovalQueue);
      setNotice({
        kind: 'success',
        title: 'Success',
        text: kind === 'withdraw_approval'
          ? 'Your approval was withdrawn. The proposal was not executed.'
          : 'External reservation handoff marked complete. This acknowledgement does not mean Haris purchased or executed a reservation.',
      });
      if (navigation === navigationVersionRef.current) await loadProposals(isApprovalQueue);
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice(noticeFromError(failureTitleFor(kind), err));
      if (navigation === navigationVersionRef.current) await refreshAfterFailedMutation(isApprovalQueue);
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, [invalidateReads, isApprovalQueue, loadProposals, recordedMutation, refreshAfterFailedMutation, replaceItem, selected]);

  const onViewChange = useCallback((nextView: ActionCenterView) => {
    navigationVersionRef.current += 1;
    const needsReload = loading || approvalQueueLoading;
    invalidateReads();
    viewRef.current = nextView;
    setView(nextView);
    setStatusFilter('all');
    setShowCreate(false);
    setProposalSearch('');
    setConfirmExecute(false);
    setSelectedId(null);
    if (nextView === 'approval_queue') {
      setApprovalQueueItems([]);
      void loadApprovalQueue();
    } else if (needsReload) void loadProposals();
  }, [approvalQueueLoading, invalidateReads, loadApprovalQueue, loadProposals, loading]);

  const onStatusFilterChange = useCallback((nextFilter: ProposalStatusFilter) => {
    navigationVersionRef.current += 1;
    setStatusFilter(nextFilter);
    setShowCreate(false);
    setProposalSearch('');
    setConfirmExecute(false);
    setSelectedId(null);
  }, []);

  const revealProposal = useCallback((proposal: ActionProposal) => {
    invalidateReads();
    navigationVersionRef.current += 1;
    const nextView = filterActionProposals([proposal], 'active').length ? 'active' : 'all';
    viewRef.current = nextView;
    setView(nextView);
    setWorkspace('review');
    setStatusFilter('all');
    setProposalSearch('');
    setShowCreate(false);
    setConfirmExecute(false);
    setItems(current => [proposal, ...current.filter(item => item.id !== proposal.id)]);
    setSelectedId(proposal.id);
  }, [invalidateReads]);

  const onCreated = useCallback(
    (created: ActionProposal, navigation: number) => {
      if (!mountedRef.current) return;
      recordedMutation();
      setItems(current => [created, ...current.filter(item => item.id !== created.id)]);
      if (navigation === navigationVersionRef.current) revealProposal(created);
      setNotice({
        kind: 'success',
        title: 'Success',
        text: `Proposal created with status "${created.status}" (policy: ${created.policy_decision}). Review it below — nothing has been approved or executed.`,
      });
    },
    [recordedMutation, revealProposal],
  );

  const showProposal = useCallback(async (id: string) => {
    const navigation = navigationVersionRef.current;
    const selection = selectedActionIdRef.current;
    const proposal = await actionsApi.get(id);
    if (!mountedRef.current || navigation !== navigationVersionRef.current || selection !== selectedActionIdRef.current) return;
    revealProposal(proposal);
    return proposal;
  }, [revealProposal]);

  const openReplacement = useCallback(
    async (id: string, text: string) => {
      try {
        if (!await showProposal(id)) return;
        setNotice({ kind: 'success', title: 'Success', text });
      } catch (err) {
        if (mountedRef.current) setNotice(noticeFromError('Proposal lookup failed', err));
      }
    },
    [showProposal],
  );

  const dismissSelected = useCallback(async () => {
    if (!selected || !canDismissAction(selected)) return;
    invalidateReads();
    setBusyAction('dismiss');
    setNotice(null);
    try {
      const dismissed = await actionsApi.dismiss(selected.id, dismissReason.trim() || undefined);
      if (!mountedRef.current) return;
      recordedMutation();
      replaceItem(dismissed);
      setNotice({
        kind: 'success',
        title: 'Success',
        text: isReconciliationAcknowledgement(dismissed)
          ? 'Acknowledged and hidden from the estimate. Reconciliation-required status and execution evidence remain unchanged.'
          : 'Proposal hidden from the estimate. Original status and execution evidence remain unchanged.',
      });
      setDismissReason('');
    } catch (err) {
      if (!mountedRef.current) return;
      setNotice(noticeFromError(failureTitleFor('dismiss'), err));
      await refreshAfterFailedMutation();
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, [dismissReason, invalidateReads, recordedMutation, refreshAfterFailedMutation, replaceItem, selected]);

  const createRetry = useCallback(async () => {
    if (!selected || !canRetryAction(selected)) return;
    const navigation = navigationVersionRef.current;
    invalidateReads();
    setBusyAction('retry');
    setNotice(null);
    try {
      const retry = await actionsApi.retry(selected.id);
      if (!mountedRef.current) return;
      recordedMutation();
      setItems((current) => [
        retry,
        ...current
          .filter((item) => item.id !== retry.id)
          .map((item) => (item.id === selected.id ? { ...item, retried_by: retry.id } : item)),
      ]);
      if (navigation === navigationVersionRef.current && selectedActionIdRef.current === selected.id) revealProposal(retry);
      setNotice({
        kind: 'success',
        title: 'Success',
        text: 'New retry proposal created with fresh policy evaluation and approval. Nothing was executed.',
      });
    } catch (err) {
      if (!mountedRef.current) return;
      const retryId = existingRetryId(err);
      if (retryId) {
        await openReplacement(retryId, 'A retry proposal already exists; showing it instead of creating another.');
      } else {
        setNotice(noticeFromError(failureTitleFor('retry'), err));
        await refreshAfterFailedMutation();
      }
    } finally {
      if (mountedRef.current) setBusyAction(null);
    }
  }, [invalidateReads, openReplacement, recordedMutation, refreshAfterFailedMutation, revealProposal, selected]);

  const onReplaced = useCallback(
    (replacement: ActionProposal, sourceId: string, navigation: number) => {
      if (!mountedRef.current) return;
      recordedMutation();
      setItems((current) => [
        replacement,
        ...current
          .filter((item) => item.id !== replacement.id)
          .map((item) => (item.id === sourceId ? { ...item, superseded_by: replacement.id } : item)),
      ]);
      if (navigation === navigationVersionRef.current && selectedActionIdRef.current === sourceId) revealProposal(replacement);
      setNotice({
        kind: 'success',
        title: 'Success',
        text: 'Corrected proposal created. Review and approve it before execution; the original proposal was not changed.',
      });
    },
    [recordedMutation, revealProposal],
  );

  const onVerifyDaysChange = useCallback((event: ChangeEvent<HTMLInputElement>) => {
    const next = Number(event.target.value);
    if (Number.isFinite(next)) setVerifyWindowDays(Math.min(90, Math.max(1, next)));
  }, []);

  const rejectionValid = rejectReason.trim().length >= 1 && rejectReason.trim().length <= 2000;
  const navigationVersion = navigationVersionRef.current;
  const viewLoading = loading || (isApprovalQueue && approvalQueueLoading);
  const viewError = isApprovalQueue ? approvalQueueError : error;
  const viewUnavailable = !isApprovalQueue && unavailable;
  const renderActionRow = useCallback(
    (proposal: ActionProposal) => (
      <ActionRow
        key={proposal.id}
        proposal={proposal}
        selected={proposal.id === selected?.id}
        onSelect={setSelectedId}
      />
    ),
    [selected?.id],
  );
  const proposalFilters = (
    <div className="action-list-tools">
      <Input className="action-proposal-search" value={proposalSearch}
        onChange={(_, data) => setProposalSearch(data.value)}
        placeholder="Search resources or actions..." aria-label="Search action proposals" />
      <label className="action-filter">
        <span>Status</span>
        <select value={statusFilter} disabled={isApprovalQueue} onChange={event => onStatusFilterChange(event.target.value as ProposalStatusFilter)} aria-label="Filter proposals in this view by status">
          {STATUS_FILTERS.map((status) => (
            <option key={status.value} value={status.value}>{status.label}</option>
          ))}
        </select>
      </label>
    </div>
  );

  return (
    <div className="panel-page action-center-page">
      <div className="panel-header panel-header--inline">
        <div>
          <h1>Action Center</h1>
          <p>Turn savings opportunities into carefully reviewed actions.</p>
        </div>
        <span className="panel-live-chip">
          <span className="panel-live-chip__dot" />
          Human approval required
        </span>
      </div>

      <div className="action-workspace-switch" role="group" aria-label="Action Center workspace">
        <Button appearance={workspace === 'review' ? 'primary' : 'subtle'} aria-pressed={workspace === 'review'} aria-controls="action-review-workspace" onClick={() => setWorkspace('review')}>Review actions</Button>
        <Button appearance={workspace === 'timeline' ? 'primary' : 'subtle'} aria-pressed={workspace === 'timeline'} aria-controls="action-history-workspace" onClick={() => setWorkspace('timeline')}>Action history</Button>
      </div>
      <div id="action-review-workspace" className="action-workspace" hidden={workspace !== 'review'}>
      <div className="action-summary-band" aria-label="Action Center summary">
        <div className="action-summary-item">
          <span className="action-summary-label"><ShieldCheckmark24Regular aria-hidden="true" /> Awaiting approval</span>
          <strong>{awaitingApprovalCount}<small> proposal{awaitingApprovalCount === 1 ? '' : 's'}</small></strong>
          <span className="action-summary-caption">{isApprovalQueue ? 'Available for your review' : 'Pending owner proposals'}</span>
        </div>
        <div className="action-summary-item">
          <span className="action-summary-label"><Wallet24Regular aria-hidden="true" /> Eligible estimated savings</span>
          <strong className="action-summary-savings">{stats.savings.size
            ? [...stats.savings].map(([currency, amount]) => formatCurrency(amount, currency, 'code')).join('; ')
            : 'No eligible estimates'}{stats.savings.size > 0 && <small> / month</small>}</strong>
          <span className="action-summary-caption">Eligible owner proposals only</span>
        </div>
        <div className="action-summary-item">
          <span className="action-summary-label"><ShieldCheckmark24Regular aria-hidden="true" /> Approval policy</span>
          <strong className="action-summary-policy">Review before execution</strong>
          <span className="action-summary-caption">Requirements shown per proposal</span>
        </div>
      </div>

      <div className="panel-toolbar action-center-toolbar">
        <div className="action-primary-views" role="group" aria-label="Proposal views">
          {(['active', 'approval_queue', 'all', 'history'] as const).map(viewOption => (
            <Button key={viewOption} appearance={view === viewOption ? 'primary' : 'subtle'}
              aria-pressed={view === viewOption}
              onClick={() => onViewChange(viewOption)}>
              {viewOption === 'active' ? 'Active' : viewOption === 'approval_queue' ? 'Needs my approval' : viewOption === 'all' ? 'All proposals' : 'History'}
            </Button>
          ))}
        </div>
        <div className="action-toolbar-buttons">
          {!isApprovalQueue && (
            <Button
              appearance="primary"
              icon={<Add24Regular />}
              onClick={() => setShowCreate((v) => !v)}
              disabled={unavailable}
              aria-expanded={showCreate}
              aria-label="Create a new action proposal"
            >
              New proposal
            </Button>
          )}
          <Tooltip content="Refresh proposals" relationship="label">
            <Button
              icon={<ArrowClockwise24Regular />}
              onClick={() => void refresh()}
              disabled={loading}
              aria-label="Refresh action proposals"
            >
              Refresh
            </Button>
          </Tooltip>
        </div>
      </div>

      {isApprovalQueue && (
        <MessageBar intent="info">
          <MessageBarBody>
            Read-only view except for recording your approval. Only the proposal owner can run the action or manage recovery.
          </MessageBarBody>
        </MessageBar>
      )}

      {!isApprovalQueue && showCreate && (
        <CreateProposalForm demoMode={demoMode} onCreated={created => onCreated(created, navigationVersion)} onCancel={() => setShowCreate(false)} />
      )}

      {notice && (
        <MessageBar intent={notice.kind} layout="multiline" className="action-global-notice">
          <MessageBarBody>
            <MessageBarTitle>{notice.title}</MessageBarTitle>
            <span className="action-notice-line">{notice.text}</span>
            {notice.kind === 'error' && <FailurePanel details={notice.failure} />}
          </MessageBarBody>
        </MessageBar>
      )}

      {viewLoading && (
        <div className="panel-card panel-empty">
          <Spinner label={isApprovalQueue ? 'Loading proposals needing your approval...' : 'Loading action proposals...'} />
        </div>
      )}

      {!viewLoading && viewUnavailable && (
        <div className="panel-card panel-empty">Action Center isn't enabled on this backend yet</div>
      )}

      {!viewLoading && viewError && (
        <div className="panel-error">
          {viewError}
          <button
            type="button"
            className="inline-btn"
            onClick={() => isApprovalQueue ? void loadApprovalQueue() : void refresh()}
          >
            Retry
          </button>
        </div>
      )}

      {!viewLoading && !viewUnavailable && !viewError && visibleItems.length === 0 && (
        <div className="action-empty-results">
          {proposalFilters}
          <div className="panel-card panel-empty">
            {proposalSearch.trim() ? 'No proposals match your search.' : isApprovalQueue
              ? 'No proposals currently need your approval.'
              : items.length === 0
                ? 'No proposals yet — ask Haris to find savings or create one with “New proposal”'
                : view === 'active'
              ? 'No active proposals. Open History to review completed, failed, or dismissed actions.'
              : 'No proposals match this filter.'}
          </div>
        </div>
      )}

      {!viewLoading && !viewUnavailable && visibleItems.length > 0 && (
        <div className="action-center-layout">
          <div className="panel-card action-list-card">
            <div className="action-list-heading"><h2>Proposals</h2><span>{visibleItems.length} actions</span></div>
            {proposalFilters}
            <div className="panel-list action-proposal-scroll" role="region" aria-label="Scrollable proposals" tabIndex={0}>
              <FilteredActionRows
                items={visibleItems}
                filter="all"
                renderRow={renderActionRow}
              />
            </div>
          </div>

          {selected && (
            <div className="panel-card action-detail-card" role="region" aria-label="Selected proposal details" tabIndex={0}>
              <div className="action-detail-eyebrow"><Badge label={humanize(selected.status)} className={badgeClass('status', selected.status)} /><span>{humanize(selected.environment || 'Environment unknown')}</span></div>
              <div className="panel-list__row-head action-detail-heading">
                <div>
                  <div className="panel-list__row-title">{humanize(selected.type)}</div>
                  <div className="panel-list__row-meta" title={selected.target}>
                    {shortTarget(selected.target)}
                  </div>
                </div>
                <div className="action-detail-estimate"><strong>{formatCurrency(selected.estimated_monthly_savings, selected.currency)}</strong><span>Estimated savings / month</span></div>
                {selected.dismissed_at && (
                  <Badge label="Hidden from estimate" className={badgeClass('status', 'dismissed')} />
                )}
              </div>

              <div className="action-detail-badges">
                <Badge label={`${humanize(selected.risk)} risk`} className={badgeClass('risk', selected.risk)} />
                <Badge
                  label={selected.policy_decision === 'require_approval' ? 'Approval required' : humanize(selected.policy_decision)}
                  className={badgeClass('policy', selected.policy_decision)}
                />
                {selectedSimulated && <span className="action-sim-chip">Simulated (demo)</span>}
              </div>

              {selectedSimulated && (
                <MessageBar intent="info">
                  <MessageBarBody>
                    Demo mode: execution is simulated (no Azure resource is changed) and verified savings are
                    computed from synthetic cost data.
                  </MessageBarBody>
                </MessageBar>
              )}

              <h2 className="action-section-heading">What will change</h2>
              <div className="action-diff-grid">
                <KeyValueList label="Current" values={selected.current} />
                <KeyValueList label="Proposed" values={selected.proposed} />
              </div>

              <h2 className="action-section-heading">Impact &amp; safeguards</h2>
              <div className="action-detail-section">
                <span className="params-label">Blast radius</span>
                {selected.blast_radius.length === 0 ? (
                  <div className="panel-list__row-body">Resource impact not listed. Verify the target and scope before approval.</div>
                ) : (
                  <ul className="action-resource-list">
                    {selected.blast_radius.map((item) => (
                      <li key={item.resource_id}>
                        <strong>{item.name || shortTarget(item.resource_id)}</strong>
                        <span>{item.resource_type || 'resource'}</span>
                        <code title={item.resource_id}>{item.resource_id}</code>
                      </li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="action-approval-summary"><ShieldCheckmark24Regular aria-hidden="true" /><span>{selected.approvals_required ?? 1} human approval{(selected.approvals_required ?? 1) === 1 ? '' : 's'} required</span><strong>{selected.approvals?.length ?? 0} / {selected.approvals_required ?? 1}</strong></div>
              <details className="action-evidence-disclosure" key={selected.id}><summary>Original evidence, policy and history</summary>
              <div className="action-detail-section"><span className="params-label">Target resource</span><code className="action-evidence-identity">{selected.target}</code><span className="params-label">Action ID</span><code className="action-evidence-identity">{selected.id}</code></div>
              <DetailJson title="Current payload" value={selected.current} />
              <DetailJson title="Proposed payload" value={selected.proposed} />
              <div className="action-detail-section">
                <span className="params-label">Policy reasons</span>
                {selected.policy_reasons.length === 0 ? (
                  <div className="panel-list__row-body">No policy reasons returned.</div>
                ) : (
                  <ul className="action-reasons">
                    {selected.policy_reasons.map((reason) => (
                      <li key={reason}>{reason}</li>
                    ))}
                  </ul>
                )}
              </div>

              <div className="action-detail-section action-meta-grid">
                <div>
                  <span className="params-label">Approvals</span>
                  <div className="panel-list__row-body">
                    {selected.approvals?.length ?? 0}/{selected.approvals_required ?? 1}
                  </div>
                </div>
                <div>
                  <span className="params-label">Created</span>
                  <div className="panel-list__row-body">{formatDate(selected.created_at)}</div>
                </div>
                <div>
                  <span className="params-label">Executed</span>
                  <div className="panel-list__row-body">{formatDate(selected.executed_at)}</div>
                </div>
                {selected.execution_identity && (
                  <div>
                    <span className="params-label">Execution identity</span>
                    <div className="panel-list__row-body">
                      {selected.execution_identity === 'obo'
                        ? `${selected.executed_at ? 'Ran as' : 'Attempted as'} ${selected.executed_as?.upn || selected.executed_as?.oid || 'Entra user'}`
                        : `${selected.executed_at ? 'Ran as' : 'Attempted as'} managed identity (legacy opt-in)`}
                    </div>
                  </div>
                )}
                <div>
                  <span className="params-label">Verified</span>
                  <div className="panel-list__row-body">{formatDate(selected.verified_at)}</div>
                </div>
              </div>

              <DetailJson title="Dry run result" value={selected.dry_run_result} />
              <DetailJson title="Execution result" value={selected.execution_result} />
              </details>
              {selected.type === 'set_tag' && <TagDiff result={selected.execution_result} />}
              {selectedFailure && (
                <MessageBar intent="error">
                  <MessageBarBody>
                    <MessageBarTitle>{summarizeActionFailure(selectedFailure)?.title || 'Execution failed'}</MessageBarTitle>
                    <FailurePanel details={selectedFailure} />
                  </MessageBarBody>
                </MessageBar>
              )}

              {!isApprovalQueue && selected.type === 'vm_resize' && (
                <div className="action-detail-section action-preflight">
                  <MessageBar intent="warning" className="action-preflight__notice">
                    <MessageBarBody>
                      <MessageBarTitle>Resize preflight is read-only, not a dry-run</MessageBarTitle>
                      No resize is submitted. Write success, quota and capacity are not guaranteed.
                      <details className="action-preflight-limitations"><summary>Preflight limitations</summary>
                      In live mode, preflight reads VM state and regional SKU restrictions; in demo
                      mode, it makes no Azure calls. When Microsoft sign-in and OBO are configured,
                      it checks your reported Azure permissions on the exact target. This is not
                      a guarantee of write success, quota headroom, or current capacity; it does not
                      submit a resize, deallocate the VM, or run ARM what-if.
                      </details>
                    </MessageBarBody>
                  </MessageBar>
                  {canPreflightVmResize(selected) ? (
                    <button
                      type="button"
                      className="inline-btn"
                      onClick={() => void runPreflight()}
                      disabled={preflightBusy || busyAction !== null}
                      aria-label="Run read-only VM resize preflight"
                    >
                      {preflightBusy ? 'Checking read-only state...' : 'Check read-only resize preflight'}
                    </button>
                  ) : (
                    <div className="panel-list__row-body">
                      VM state reads are available after approval or for previously submitted actions.
                    </div>
                  )}
                  {preflightError?.actionId === selected.id && (
                    <MessageBar intent="error">
                      <MessageBarBody>
                        <MessageBarTitle>Preflight could not complete</MessageBarTitle>
                        {preflightError.message}
                      </MessageBarBody>
                    </MessageBar>
                  )}
                  {preflightResult?.actionId === selected.id && (
                    <div className="action-detail-section">
                      <span className="params-label">Read-only preflight result</span>
                      <pre className="action-json">{prettyJson(preflightResult.result)}</pre>
                    </div>
                  )}
                </div>
              )}

              {!isApprovalQueue && wasRejectedForVmResizeAuthorization(selected) && (
                <MessageBar intent="error">
                  <MessageBarBody>
                    <MessageBarTitle>Azure rejected this resize for authorization</MessageBarTitle>
                    Do not replay this failed record. The backend identity needs{' '}
                    <code>Microsoft.Compute/virtualMachines/write</code> on this exact VM scope:{' '}
                    <code>{selected.target}</code>. This is general VM model-write permission, not a
                    resize-only role. Permission may have been granted since the failed attempt;
                    create a retry proposal. It may fail if the required permission is still absent.
                    This historical failure does not establish current authorization.
                  </MessageBarBody>
                </MessageBar>
              )}

              {selected.rejection_reason && (
                <MessageBar intent="warning">
                  <MessageBarBody>
                    <MessageBarTitle>Rejected</MessageBarTitle>
                    {selected.rejection_reason}
                  </MessageBarBody>
                </MessageBar>
              )}

              {selected.dismissed_at && (
                <MessageBar intent="info">
                  <MessageBarBody>
                    <MessageBarTitle>Hidden from estimate</MessageBarTitle>
                    Status remains {selected.status}; execution evidence was not changed.
                    {selected.dismissal_reason ? ` Reason: ${selected.dismissal_reason}` : ''}
                  </MessageBarBody>
                </MessageBar>
              )}

              {selected.retry_of && (
                <MessageBar intent="info">
                  <MessageBarBody>
                    <MessageBarTitle>Retry proposal</MessageBarTitle>
                    This is a new proposal cloned from the failed action. It has fresh policy
                    evaluation and requires new approval.
                  </MessageBarBody>
                </MessageBar>
              )}

              {!isApprovalQueue && selected.retried_by && (
                <div className="action-recovery-superseded">
                  <span className="panel-list__row-body">A retry proposal already exists.</span>
                  <button
                    type="button"
                    className="inline-btn"
                    onClick={() => void openReplacement(selected.retried_by as string, 'Showing the existing retry proposal.')}
                  >
                    Open retry proposal
                  </button>
                </div>
              )}

              {!isApprovalQueue && selected.payload_issue && (
                <div className="action-detail-section action-recovery">
                  <MessageBar intent="warning">
                    <MessageBarBody>
                      <MessageBarTitle>This stored proposal cannot execute</MessageBarTitle>
                      {selected.payload_issue}. Approval and execution are disabled for it.
                    </MessageBarBody>
                  </MessageBar>
                  {recoveryMode(selected) === 'superseded' && (
                    <div className="action-recovery-superseded">
                      <span className="panel-list__row-body">A corrected proposal already replaces this one.</span>
                      <button
                        type="button"
                        className="inline-btn"
                        onClick={() =>
                          void openReplacement(selected.superseded_by as string, 'Showing the corrected proposal.')
                        }
                      >
                        Open corrected proposal
                      </button>
                    </div>
                  )}
                  {recoveryMode(selected) === 'replace' && (
                    <PayloadRecoveryForm
                      key={selected.id}
                      source={selected}
                      onReplaced={(replacement) => onReplaced(replacement, selected.id, navigationVersion)}
                      onExistingReplacement={(id) =>
                        void openReplacement(id, 'A corrected proposal already exists; showing it instead of creating another.')
                      }
                    />
                  )}
                  {recoveryMode(selected) === 'reconcile' && (
                    <MessageBar intent="error">
                      <MessageBarBody>
                        <MessageBarTitle>Reconcile before any follow-up</MessageBarTitle>
                        {RECOVERY_TEXT.reconcile}
                      </MessageBarBody>
                    </MessageBar>
                  )}
                  {recoveryMode(selected) === 'new_proposal' && (
                    <div className="panel-list__row-body">{RECOVERY_TEXT.new_proposal}</div>
                  )}
                </div>
              )}

              {!isApprovalQueue && canRetryAction(selected) && !selected.retried_by && (
                <div className="action-recovery">
                  <MessageBar intent="warning">
                    <MessageBarBody>
                      <MessageBarTitle>Execution was definitively rejected</MessageBarTitle>
                      Create a new proposal only after fixing any provider authorization issue.
                      This creates no Azure operation and requires fresh approval.
                    </MessageBarBody>
                  </MessageBar>
                  <button
                    type="button"
                    className="inline-btn"
                    onClick={() => void createRetry()}
                    disabled={busyAction !== null}
                  >
                    {busyAction === 'retry' ? 'Creating retry proposal...' : 'Create retry proposal'}
                  </button>
                </div>
              )}

              {!isApprovalQueue && canDismissAction(selected) && (
                <div className="action-recovery action-dismiss">
                  <Textarea
                    value={dismissReason}
                    onChange={(_, data) => setDismissReason(data.value)}
                    maxLength={2000}
                    placeholder="Optional reason for hiding this record from the estimate"
                    aria-label="Optional dismissal reason"
                    resize="vertical"
                  />
                  <button
                    type="button"
                    className="inline-btn"
                    onClick={() => void dismissSelected()}
                    disabled={busyAction !== null}
                  >
                    {busyAction === 'dismiss'
                      ? 'Updating estimate...'
                      : isReconciliationAcknowledgement(selected)
                        ? 'Acknowledge & hide from estimate'
                        : 'Dismiss from estimate'}
                  </button>
                </div>
              )}

              {selected.type === 'buy_reservation' && ['approved', 'handoff_completed'].includes(selected.status) && (
                <div className="action-detail-section action-recovery" aria-label="Reservation purchase handoff">
                  <MessageBar intent={selectedHandoffComplete ? 'success' : 'info'}>
                    <MessageBarBody>
                      <MessageBarTitle>{selectedHandoffComplete ? 'External handoff acknowledged' : 'Purchase outside Haris'}</MessageBarTitle>
                      {selectedHandoffComplete
                        ? 'The external handoff was acknowledged. Haris has not purchased or executed a reservation.'
                        : 'This is an approved recommendation only. Review the reservation term, scope, quantity, billing permissions, cancellation/exchange rules, and your procurement process before purchasing in Azure.'}
                      {selectedSubscriptionId && <>{' '}Subscription: <code>{selectedSubscriptionId}</code>.{' '}<a href="https://portal.azure.com/#view/Microsoft_Azure_Reservations/ReservationsBrowseBlade" target="_blank" rel="noreferrer">Open Azure Reservations</a>.</>}
                    </MessageBarBody>
                  </MessageBar>
                  {!selectedHandoffComplete && <button type="button" className="inline-btn" disabled={busyAction !== null}
                    onClick={() => void runLifecycleAction('complete_handoff')}>
                    {busyAction === 'complete_handoff' ? 'Acknowledging handoff...' : 'Acknowledge handoff complete'}
                  </button>}
                </div>
              )}

              {canWithdrawSelectedApproval && <div className="action-recovery">
                <button type="button" className="inline-btn" disabled={busyAction !== null}
                  onClick={() => void runLifecycleAction('withdraw_approval')}>
                  {busyAction === 'withdraw_approval' ? 'Withdrawing my approval...' : 'Undo my approval'}
                </button>
              </div>}

              <div className="confirmation-footer action-detail-actions">
                {isApprovalQueue ? (
                  selected.status === 'proposed' && canCurrentUserApprove(selected, true) && (
                    <button
                      type="button"
                      className="confirmation-btn confirmation-approve"
                      disabled={busyAction !== null}
                      onClick={() => void runAction('approve')}
                      aria-label="Approve proposal without running it"
                    >
                      {busyAction === 'approve' && <Spinner size="tiny" />}
                      {busyAction === 'approve' ? 'Recording approval...' : 'Approve'}
                    </button>
                  )
                ) : (
                  <>
                {selected.status === 'proposed' && (
                  <>
                    <details className="action-reject-box" key={`reject-${selected.id}`}><summary>Reject proposal</summary>
                    <div className="action-reject-form">
                      <Textarea
                        value={rejectReason}
                        onChange={(_, data) => setRejectReason(data.value)}
                        maxLength={2000}
                        placeholder="Reason required to reject..."
                        aria-label="Rejection reason"
                        aria-describedby={`reject-counter-${selected.id}`}
                        resize="vertical"
                      />
                      <span id={`reject-counter-${selected.id}`}>{rejectReason.trim().length}/2000</span>
                    </div>
                    <button
                      type="button"
                      className="confirmation-btn confirmation-reject"
                      disabled={!rejectionValid || busyAction !== null}
                      onClick={() => void runAction('reject')}
                      aria-label="Reject action proposal"
                    >
                      {busyAction === 'reject' && <Spinner size="tiny" />}
                      {busyAction === 'reject' ? 'Rejecting...' : 'Reject'}
                    </button>
                    </details>
                    {canCurrentUserApprove(selected, false) && (
                      <button
                        type="button"
                        className="confirmation-btn confirmation-approve"
                        disabled={busyAction !== null}
                        onClick={() => void runAction('approve')}
                        aria-label="Approve action proposal"
                      >
                        {busyAction === 'approve' && <Spinner size="tiny" />}
                        {busyAction === 'approve' ? 'Approving...' : demoMode ? 'Approve simulation' : 'Approve for run with my Azure account'}
                      </button>
                    )}
                  </>
                )}

                {selected.status === 'approved' && NON_EXECUTABLE_TYPES.has(selected.type) && (
                  <div className="panel-list__row-body">
                    {humanize(selected.type)} is recommendation-only and cannot be executed from Haris.
                  </div>
                )}

                {canExecute(selected, NON_EXECUTABLE_TYPES) && (
                  <>
                    {!confirmExecute ? (
                      <button
                        type="button"
                        className="confirmation-btn confirmation-approve"
                        disabled={busyAction !== null}
                        onClick={() => setConfirmExecute(true)}
                        aria-label="Prepare to run action proposal with my Azure account"
                      >
                        <PlayCircle24Regular aria-hidden="true" /> {demoMode ? 'Simulate execution' : 'Run with my Azure account'}
                      </button>
                    ) : (
                      <div className="inline-confirmation action-execute-confirm">
                        <div className="inline-confirmation-message">
                          <ShieldCheckmark24Regular aria-hidden="true" />
                          {demoMode
                            ? 'Run a simulated (demo) execution? No Azure resource will change.'
                            : 'Run this change with my Azure account? Your Azure permissions apply. Microsoft sign-in and tenant consent are required; Haris will not use its managed identity as a fallback.'}
                        </div>
                        <div className="inline-confirmation-actions">
                          <button
                            type="button"
                            className="inline-btn inline-reject"
                            onClick={() => setConfirmExecute(false)}
                            disabled={busyAction !== null}
                            aria-label="Cancel execution"
                          >
                            Cancel
                          </button>
                          <button
                            type="button"
                            className="inline-btn inline-approve"
                            onClick={() => void runAction('execute')}
                            disabled={busyAction !== null}
                            aria-label="Confirm execution with my Azure account"
                          >
                            {busyAction === 'execute' && <Spinner size="tiny" />}
                            {busyAction === 'execute'
                              ? 'Executing...'
                              : demoMode
                                ? 'Confirm simulated execution'
                                : 'Confirm run with my Azure account'}
                          </button>
                        </div>
                      </div>
                    )}
                  </>
                )}

                {selected.status === 'executed' && (
                  <div className="action-verify-box">
                    <Input
                      type="number"
                      min={1}
                      max={90}
                      value={String(verifyWindowDays)}
                      onChange={onVerifyDaysChange}
                      aria-label="Verification window days"
                    />
                    <button
                      type="button"
                      className="confirmation-btn confirmation-approve"
                      disabled={busyAction !== null}
                      onClick={() => void runAction('verify')}
                      aria-label="Verify executed action"
                    >
                      {busyAction === 'verify' ? <Spinner size="tiny" /> : <CheckmarkCircle24Regular aria-hidden="true" />}
                      {busyAction === 'verify' ? 'Verifying...' : 'Verify'}
                    </button>
                  </div>
                )}
                  </>
                )}
              </div>
            </div>
          )}
        </div>
      )}
      </div>
      <div id="action-history-workspace" className="action-workspace" hidden={workspace !== 'timeline'}>
        <ActionCenterTimeMachine refreshVersion={timelineRefreshVersion} active={workspace === 'timeline'} />
      </div>
    </div>
  );
}
