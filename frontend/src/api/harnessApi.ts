// src/api/harnessApi.ts
//
// Typed client for the FinOps harness surfaces:
//   - /api/actions/*        (Action Center + Savings Ledger)
//   - /api/insights         (proactive scan inbox)
//   - /api/preflight/*      (Preflight hub: repository cost reviews and scans)
//   - /api/config, /health  (demo-mode detection)
//
// The backend ships these in parallel with the UI, so every call normalises
// field names across the documented contract and the implemented one, and
// reports 404/501 as "unavailable" rather than throwing — callers render an
// empty state instead of an error.

import axios, { AxiosError } from 'axios';
import { BASE_URL } from './harisApi';
import { attachAuthHeader } from '../auth/tokenProvider';
import { actionFailureDetailsFromError, summarizeActionFailure } from '../utils/actionFailure';

const http = axios.create({
  baseURL: BASE_URL,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
    'X-Requested-With': 'XMLHttpRequest',
  },
});

http.interceptors.request.use(attachAuthHeader);

// ---------------------------------------------------------------------------
// Shared helpers
// ---------------------------------------------------------------------------

/** Thrown when an endpoint is not deployed yet (404/405/501). */
export class EndpointUnavailableError extends Error {
  constructor(path: string) {
    super(`Endpoint not available: ${path}`);
    this.name = 'EndpointUnavailableError';
  }
}

const UNAVAILABLE_STATUSES = new Set([404, 405, 501]);

function statusOf(err: unknown): number | undefined {
  return (err as AxiosError)?.response?.status;
}

export function isUnavailable(err: unknown): boolean {
  return err instanceof EndpointUnavailableError;
}

/** Human-readable message for an API error (FastAPI `detail` aware). */
export function errorMessage(err: unknown): string {
  if (err instanceof EndpointUnavailableError) return 'This feature is not available on the connected backend yet.';
  const ax = err as AxiosError<{ detail?: unknown }>;
  const detail = ax?.response?.data?.detail;
  if (typeof detail === 'string') return detail;
  if (Array.isArray(detail)) {
    // FastAPI 422 validation errors: [{loc: [...], msg}]
    const parts = detail.map((e) => {
      const d = asDict(e);
      const loc = Array.isArray(d.loc) ? d.loc.filter((x) => x !== 'body').join('.') : '';
      return loc ? `${loc}: ${asStr(d.msg) ?? 'invalid'}` : asStr(d.msg) ?? JSON.stringify(e);
    });
    return `Validation failed — ${parts.join('; ')}`;
  }
  if (detail && typeof detail === 'object') {
    const reasons = (detail as { reasons?: unknown }).reasons;
    if (Array.isArray(reasons) && reasons.length) return `Blocked by policy: ${reasons.join('; ')}`;
    return JSON.stringify(detail);
  }
  if (ax?.response?.status === 403) return 'Blocked by policy.';
  if (ax?.response?.status === 409) return 'This action is not allowed in its current state.';
  return ax?.message || String(err);
}

/** Try each path in order; fall through only on "not deployed" statuses. */
async function firstAvailable<T>(
  paths: string[],
  call: (path: string) => Promise<T>,
): Promise<T> {
  let last: unknown;
  for (const path of paths) {
    try {
      return await call(path);
    } catch (err) {
      const status = statusOf(err);
      if (status !== undefined && UNAVAILABLE_STATUSES.has(status)) {
        last = err;
        continue;
      }
      throw err;
    }
  }
  throw new EndpointUnavailableError(paths.join(' | ') || String(last));
}

type Dict = Record<string, unknown>;

const asDict = (v: unknown): Dict => (v && typeof v === 'object' && !Array.isArray(v) ? (v as Dict) : {});
const asNum = (v: unknown): number | undefined => {
  if (typeof v === 'number' && Number.isFinite(v)) return v;
  if (typeof v === 'string' && v.trim() && Number.isFinite(Number(v))) return Number(v);
  return undefined;
};
const asStr = (v: unknown): string | undefined => (typeof v === 'string' && v ? v : undefined);

function pickArray(data: unknown, keys: string[]): unknown[] {
  if (Array.isArray(data)) return data;
  const d = asDict(data);
  for (const k of keys) {
    if (Array.isArray(d[k])) return d[k] as unknown[];
  }
  return [];
}

// ---------------------------------------------------------------------------
// Provenance (evidence drawer)
// ---------------------------------------------------------------------------

export interface Provenance {
  source: string;
  scope?: string | null;
  window?: string | null;
  currency?: string | null;
  as_of?: string | null;
  query_hash?: string | null;
  row_count?: number | null;
  cost_metric?: string | null;
}

export function isProvenance(v: unknown): v is Provenance {
  const d = asDict(v);
  return typeof d.source === 'string' && d.source.length > 0;
}

// ---------------------------------------------------------------------------
// Actions
// ---------------------------------------------------------------------------

export type ActionStatus =
  | 'proposed'
  | 'approved'
  | 'rejected'
  | 'executing'
  | 'executed'
  | 'verified'
  | 'failed'
  | 'reconciliation_required'
  | 'rolled_back'
  | string;

export type RiskLevel = 'low' | 'medium' | 'high' | 'critical' | string;

export interface BlastRadiusItem {
  resource_id: string;
  name?: string | null;
  resource_type?: string | null;
}

export interface ActionProposal {
  id: string;
  type: string;
  target: string;
  current: Dict;
  proposed: Dict;
  estimated_monthly_savings: number;
  currency: string;
  risk: RiskLevel;
  blast_radius: BlastRadiusItem[];
  status: ActionStatus;
  policy_decision: string;
  policy_reasons: string[];
  environment?: string;
  created_at?: string;
  updated_at?: string;
  approvals?: { user_id?: string; username?: string; approved_at?: string }[];
  /** Explicit lifecycle facts returned by newer action APIs. */
  approval_withdrawals?: Record<string, unknown>[];
  reservation_handoff_completed_at?: string | null;
  reservation_handoff_completed_by?: string | null;
  approvals_required?: number;
  savings_provenance?: Dict;
  dry_run_result?: Dict | null;
  execution_result?: Dict | null;
  execution_error?: string | null;
  execution_failure?: ActionExecutionFailure | null;
  execution_attempt_id?: string | null;
  rejection_reason?: string | null;
  executed_at?: string | null;
  verified_at?: string | null;
  /** Derived by the API: why the stored payload can never execute. */
  payload_issue?: string | null;
  /** Source proposal this one was created to replace. */
  supersedes?: string | null;
  /** Caller-created replacement for this proposal, if any. */
  superseded_by?: string | null;
  retry_of?: string | null;
  /** Caller-created retry proposal, if any. */
  retried_by?: string | null;
  dismissed_at?: string | null;
  dismissed_by?: string | null;
  dismissal_reason?: string | null;
  executed_as?: { oid: string; upn: string | null } | null;
  execution_identity?: 'obo' | 'managed_identity' | null;
  raw: Dict;
}

export interface ActionExecutionFailure {
  code: string;
  message: string;
  stage: string;
  operation_outcome: 'not_started' | 'rejected' | 'unknown' | 'completed' | string;
  retry_safe: boolean;
  provider_status_code?: number | null;
  provider_error_code?: string | null;
  provider_request_id?: string | null;
  execution_attempt_id?: string | null;
  recorded_at?: string | null;
  target_scope?: string | null;
  missing_action?: string | null;
}

export interface ActionPreflight {
  mode: string;
  action_id: string;
  target_resource_id: string;
  live_state: Record<string, unknown>;
  requested_size: Record<string, unknown>;
  authorization: Record<string, unknown>;
  quota: Record<string, unknown>;
  capacity: Record<string, unknown>;
  operation_simulation: Record<string, unknown>;
  [key: string]: unknown;
}

function normalizeActionPreflight(value: unknown): ActionPreflight {
  const d = asDict(value);
  return {
    ...d,
    mode: asStr(d.mode) || 'unknown',
    action_id: asStr(d.action_id) || '',
    target_resource_id: asStr(d.target_resource_id) || '',
    live_state: asDict(d.live_state),
    requested_size: asDict(d.requested_size),
    authorization: asDict(d.authorization),
    quota: asDict(d.quota),
    capacity: asDict(d.capacity),
    operation_simulation: asDict(d.operation_simulation),
  };
}

function normalizeExecutionFailure(value: unknown): ActionExecutionFailure | null {
  const d = asDict(value);
  const code = asStr(d.code);
  const message = asStr(d.message);
  const stage = asStr(d.stage);
  const operationOutcome = asStr(d.operation_outcome);
  if (!code || !message || !stage || !operationOutcome) return null;
  return {
    code,
    message,
    stage,
    operation_outcome: operationOutcome,
    retry_safe: d.retry_safe === true,
    provider_status_code: asNum(d.provider_status_code) ?? null,
    provider_error_code: asStr(d.provider_error_code) ?? null,
    provider_request_id: asStr(d.provider_request_id) ?? null,
    execution_attempt_id: asStr(d.execution_attempt_id) ?? null,
    recorded_at: asStr(d.recorded_at) ?? null,
    target_scope: asStr(d.target_scope) ?? null,
    missing_action: asStr(d.missing_action) ?? null,
  };
}

export function actionErrorMessage(err: unknown): string {
  const policyReasons = (err as AxiosError<{ detail?: unknown }>)?.response?.data?.detail;
  const reasons = asDict(policyReasons).reasons;
  if (Array.isArray(reasons) && reasons.length) {
    return `Blocked by policy: ${reasons.map(String).join('; ')}`;
  }
  const structured = summarizeActionFailure(actionFailureDetailsFromError(err));
  if (structured) {
    const references = [
      asDict(policyReasons).code ? `code ${String(asDict(policyReasons).code)}` : null,
      asDict(policyReasons).stage ? `stage ${String(asDict(policyReasons).stage)}` : null,
      asDict(policyReasons).provider_status_code
        ? `Azure HTTP ${String(asDict(policyReasons).provider_status_code)}`
        : null,
      asDict(policyReasons).provider_error_code
        ? `provider ${String(asDict(policyReasons).provider_error_code)}`
        : null,
      asDict(policyReasons).provider_request_id
        ? `request ${String(asDict(policyReasons).provider_request_id)}`
        : null,
      asDict(policyReasons).execution_attempt_id
        ? `attempt ${String(asDict(policyReasons).execution_attempt_id)}`
        : null,
      asDict(policyReasons).target_scope ? `scope ${String(asDict(policyReasons).target_scope)}` : null,
      asDict(policyReasons).missing_action
        ? `required action ${String(asDict(policyReasons).missing_action)}`
        : null,
    ].filter(Boolean);
    return `${structured.summary} ${structured.nextStep}${references.length ? ` (${references.join('; ')})` : ''}`;
  }
  const detail = asDict((err as AxiosError<{ detail?: unknown }>)?.response?.data?.detail);
  const message = asStr(detail.message);
  if (!message) return errorMessage(err);

  const references = [
    asStr(detail.code) ? `code ${asStr(detail.code)}` : null,
    asStr(detail.stage) ? `stage ${asStr(detail.stage)}` : null,
    asNum(detail.provider_status_code) !== undefined
      ? `Azure HTTP ${asNum(detail.provider_status_code)}`
      : null,
    asStr(detail.provider_error_code) ? `provider ${asStr(detail.provider_error_code)}` : null,
    asStr(detail.provider_request_id) ? `request ${asStr(detail.provider_request_id)}` : null,
    asStr(detail.execution_attempt_id) ? `attempt ${asStr(detail.execution_attempt_id)}` : null,
    asStr(detail.target_scope) ? `scope ${asStr(detail.target_scope)}` : null,
    asStr(detail.missing_action) ? `required action ${asStr(detail.missing_action)}` : null,
  ].filter(Boolean);
  const outcome =
    detail.operation_outcome === 'unknown'
      ? ' Do not retry until the Azure resource is reconciled.'
      : '';
  const guidance = executionIdentityGuidance(asStr(detail.code));
  return `${message}${guidance ? ` ${guidance}` : ''}${outcome}${references.length ? ` (${references.join('; ')})` : ''}`;
}

export function executionIdentityGuidance(code?: string): string | null {
  if (code === 'execution_requires_entra_user') return 'Sign in with Microsoft to run this as you.';
  if (code === 'execution_interaction_required') return 'Sign in with Microsoft again to satisfy your tenant authentication requirements, such as MFA or conditional access.';
  if (code === 'execution_consent_required') return 'Ask your tenant administrator to consent to Azure Service Management access, then sign in with Microsoft again before retrying.';
  if (code === 'user_lacks_write_on_scope') return 'Request from owner: create a proposal for the scope owner to review and run with their own Azure permissions. Do not replay the failed record.';
  if (code === 'execution_identity_unavailable') return 'User execution is unavailable until the administrator configures the Haris API federated credential. Haris will not fall back to its managed identity.';
  return null;
}

function normalizeBlastRadius(v: unknown): BlastRadiusItem[] {
  if (!Array.isArray(v)) return [];
  return v.map((item) => {
    if (typeof item === 'string') return { resource_id: item };
    const d = asDict(item);
    return {
      resource_id: asStr(d.resource_id) || asStr(d.id) || JSON.stringify(d),
      name: asStr(d.name) ?? null,
      resource_type: asStr(d.resource_type) || asStr(d.type) || null,
    };
  });
}

export function normalizeProposal(raw: unknown): ActionProposal {
  const d = asDict(raw);
  const est = asDict(d.estimated_savings);
  const policy = d.policy_decision;
  const policyDict = asDict(policy);
  return {
    id: asStr(d.id) || '',
    type: asStr(d.type) || 'unknown',
    target: asStr(d.target) || asStr(d.target_resource_id) || '',
    current: asDict(d.current),
    proposed: asDict(d.proposed),
    estimated_monthly_savings:
      asNum(d.estimated_monthly_savings) ?? asNum(est.monthly_usd) ?? asNum(d.monthly_impact_usd) ?? 0,
    currency: asStr(est.currency) || asStr(d.currency) || 'USD',
    risk: asStr(d.risk) || asStr(d.risk_level) || 'unknown',
    blast_radius: normalizeBlastRadius(d.blast_radius),
    status: asStr(d.status) || 'proposed',
    policy_decision:
      (typeof policy === 'string' ? policy : asStr(policyDict.outcome) || asStr(policyDict.decision)) ||
      asStr(d.policy_outcome) ||
      'unknown',
    policy_reasons: Array.isArray(d.policy_reasons)
      ? (d.policy_reasons as unknown[]).map(String)
      : Array.isArray(policyDict.reasons)
        ? (policyDict.reasons as unknown[]).map(String)
        : [],
    environment: asStr(d.environment),
    created_at: asStr(d.created_at),
    updated_at: asStr(d.updated_at),
    approvals: Array.isArray(d.approvals) ? (d.approvals as ActionProposal['approvals']) : [],
    approval_withdrawals: Array.isArray(d.approval_withdrawals)
      ? d.approval_withdrawals.filter((value): value is Record<string, unknown> => Boolean(value) && typeof value === 'object' && !Array.isArray(value))
      : [],
    reservation_handoff_completed_at: asStr(d.reservation_handoff_completed_at)
      ?? asStr(asDict(d.reservation_handoff).completed_at)
      ?? null,
    reservation_handoff_completed_by: asStr(d.reservation_handoff_completed_by)
      ?? asStr(asDict(d.reservation_handoff_completed_by).username)
      ?? asStr(asDict(d.reservation_handoff_completed_by).user_id)
      ?? asStr(asDict(d.reservation_handoff).completed_by)
      ?? asStr(asDict(asDict(d.reservation_handoff).completed_by).username)
      ?? asStr(asDict(asDict(d.reservation_handoff).completed_by).user_id)
      ?? null,
    approvals_required: asNum(d.approvals_required),
    savings_provenance: Object.keys(asDict(est.provenance)).length ? asDict(est.provenance) : undefined,
    dry_run_result: (d.dry_run_result as Dict | null) ?? null,
    execution_result: (d.execution_result as Dict | null) ?? null,
    execution_error: asStr(d.execution_error) ?? null,
    execution_failure: normalizeExecutionFailure(d.execution_failure),
    execution_attempt_id: asStr(d.execution_attempt_id) ?? null,
    rejection_reason: asStr(d.rejection_reason) ?? null,
    executed_at: asStr(d.executed_at) ?? null,
    verified_at: asStr(d.verified_at) ?? null,
    payload_issue: asStr(d.payload_issue) ?? null,
    supersedes: asStr(d.supersedes) ?? null,
    superseded_by: asStr(d.superseded_by) ?? null,
    retry_of: asStr(d.retry_of) ?? null,
    retried_by: asStr(d.retried_by) ?? null,
    dismissed_at: asStr(d.dismissed_at) ?? null,
    dismissed_by: asStr(d.dismissed_by) ?? null,
    dismissal_reason: asStr(d.dismissal_reason) ?? null,
    executed_as: typeof asDict(d.executed_as).oid === 'string'
      ? { oid: asStr(asDict(d.executed_as).oid) || '', upn: asStr(asDict(d.executed_as).upn) ?? null }
      : null,
    execution_identity: d.execution_identity === 'obo' || d.execution_identity === 'managed_identity'
      ? d.execution_identity
      : null,
    raw: d,
  };
}

// The documented contract is /api/actions[/{id}/...]; the implemented router
// nests proposals under /api/actions/proposals. Try the implemented path first.
const listPaths = ['/api/actions/proposals', '/api/actions'];
const itemPaths = (id: string) => [
  `/api/actions/proposals/${encodeURIComponent(id)}`,
  `/api/actions/${encodeURIComponent(id)}`,
];

async function postAction(id: string, verb: string, body?: unknown): Promise<ActionProposal> {
  const data = await firstAvailable(itemPaths(id), (p) =>
    http.post(`${p}/${verb}`, body ?? {}).then((r) => r.data),
  );
  return normalizeProposal(data);
}

// Mirrors backend ActionProposalCreate (services/actions/models.py).
export const ACTION_TYPES = [
  'vm_deallocate',
  'vm_resize',
  'delete_unattached_disk',
  'set_tag',
  'buy_reservation',
] as const;
export type ActionType = (typeof ACTION_TYPES)[number];
export const RISK_LEVELS = ['low', 'medium', 'high', 'critical'] as const;
export type CreateRiskLevel = (typeof RISK_LEVELS)[number];
/** Recommendation-only types the backend refuses to execute (409). */
export const NON_EXECUTABLE_TYPES: ReadonlySet<string> = new Set(['buy_reservation']);

export interface ActionProposalCreate {
  type: ActionType;
  target_resource_id: string;
  current: Dict;
  proposed: Dict;
  estimated_savings: { monthly_usd: number; currency: string; provenance: Dict };
  monthly_impact_usd: number;
  environment: string;
  risk_level: CreateRiskLevel;
}

export const actionsApi = {
  /** POST /api/actions/proposals (201). Creates a `proposed` item only; never approves. */
  create: async (body: ActionProposalCreate): Promise<ActionProposal> => {
    const data = await firstAvailable(['/api/actions/proposals'], (p) =>
      http.post(p, body).then((r) => r.data),
    );
    return normalizeProposal(data);
  },

  list: async (status?: string): Promise<ActionProposal[]> => {
    const data = await firstAvailable(listPaths, (p) =>
      http.get(p, { params: { limit: 500, ...(status ? { status } : {}) } }).then((r) => r.data),
    );
    return pickArray(data, ['proposals', 'actions', 'items']).map(normalizeProposal);
  },

  approvalQueue: async (): Promise<ActionProposal[]> => {
    const data = await http.get('/api/actions/approval-queue').then((r) => r.data);
    return pickArray(data, ['proposals']).map(normalizeProposal);
  },

  get: async (id: string): Promise<ActionProposal> => {
    const data = await firstAvailable(itemPaths(id), (p) => http.get(p).then((r) => r.data));
    return normalizeProposal(data);
  },

  approve: (id: string) => postAction(id, 'approve'),
  withdrawMyApproval: async (id: string): Promise<ActionProposal> => {
    const { data } = await http.delete(
      `/api/actions/proposals/${encodeURIComponent(id)}/approvals/me`,
    );
    return normalizeProposal(data);
  },
  completeReservationHandoff: async (id: string): Promise<ActionProposal> => {
    const { data } = await http.post(
      `/api/actions/proposals/${encodeURIComponent(id)}/reservation-handoff/complete`,
      {},
    );
    return normalizeProposal(data);
  },
  reject: (id: string, reason: string) => postAction(id, 'reject', { reason }),
  execute: (id: string) => postAction(id, 'execute'),
  preflight: async (id: string): Promise<ActionPreflight> => {
    const { data } = await http.get(
    `/api/actions/proposals/${encodeURIComponent(id)}/preflight`,
    );
    return normalizeActionPreflight(data);
  },
  verify: (id: string, windowDays = 7) => postAction(id, 'verify', { window_days: windowDays }),

  /**
   * POST /api/actions/proposals/{id}/replacement (201). Creates a NEW proposed
   * item with user-entered structured values; the source is left unchanged and
   * the replacement needs fresh approval. Called directly (no path fallback) so
   * 404/409/422 surface as real errors instead of "unavailable".
   */
  replace: async (id: string, proposed: Dict): Promise<ActionProposal> => {
    const { data } = await http.post(
      `/api/actions/proposals/${encodeURIComponent(id)}/replacement`,
      { proposed },
    );
    return normalizeProposal(data);
  },

  dismiss: async (id: string, reason?: string): Promise<ActionProposal> => {
    const { data } = await http.post(
      `/api/actions/proposals/${encodeURIComponent(id)}/dismiss`,
      reason ? { reason } : {},
    );
    return normalizeProposal(data);
  },

  retry: async (id: string): Promise<ActionProposal> => {
    const { data } = await http.post(
      `/api/actions/proposals/${encodeURIComponent(id)}/retry`,
    );
    return normalizeProposal(data);
  },
};

/** Replacement id from a 409 `replacement_exists` response, if present. */
export function existingReplacementId(err: unknown): string | null {
  const detail = asDict((err as AxiosError<{ detail?: unknown }>)?.response?.data?.detail);
  return detail.code === 'replacement_exists' ? asStr(detail.replacement_id) ?? null : null;
}

/** Retry id from a 409 `retry_exists` response, if present. */
export function existingRetryId(err: unknown): string | null {
  const detail = asDict((err as AxiosError<{ detail?: unknown }>)?.response?.data?.detail);
  return detail.code === 'retry_exists' ? asStr(detail.retry_id) ?? null : null;
}

// ---------------------------------------------------------------------------
// Savings ledger
// ---------------------------------------------------------------------------

export interface LedgerItem {
  attribution_status?: string;
  conflicting_action_ids?: string[];
  provenance?: Dict;
  id: string;
  action_id?: string;
  target?: string;
  estimated_monthly_savings: number;
  realized_monthly_savings: number;
  verification_method?: string;
  verification_window_days?: number;
  verified_at?: string;
  raw: Dict;
}

export interface LedgerSummary {
  attribution_conflict_count?: number;
  provisional_entry_count?: number;
  excluded_estimate_count?: number;
  unique_measured_resource_count?: number;
  summary_complete?: boolean;
  summary_record_limit_per_type?: number;
  estimate_proposals?: ActionProposal[];
  estimated_monthly_savings: number;
  realized_monthly_savings: number;
  proposal_count?: number;
  verified_action_count?: number;
  currency: string;
  items: LedgerItem[];
  items_status: 'available' | 'partial';
  items_error?: string;
  provenance?: Dict;
}

export function normalizeLedgerItem(raw: unknown): LedgerItem {
  const d = asDict(raw);
  return {
    attribution_status: asStr(d.attribution_status),
    conflicting_action_ids: Array.isArray(d.conflicting_action_ids) ? d.conflicting_action_ids.map(String) : [],
    provenance: Object.keys(asDict(d.provenance)).length
      ? asDict(d.provenance)
      : Object.keys(asDict(d.estimation_provenance)).length
        ? asDict(d.estimation_provenance)
        : undefined,
    id: asStr(d.id) || asStr(d.action_id) || '',
    action_id: asStr(d.action_id),
    target: asStr(d.target) || asStr(d.target_resource_id),
    estimated_monthly_savings:
      asNum(d.estimated_monthly_savings) ?? asNum(d.estimated_monthly_savings_usd) ?? asNum(d.estimated) ?? 0,
    realized_monthly_savings:
      asNum(d.realized_monthly_savings) ?? asNum(d.realized_monthly_savings_usd) ?? asNum(d.realized) ?? 0,
    verification_method: asStr(d.verification_method),
    verification_window_days: asNum(d.verification_window_days),
    verified_at: asStr(d.verified_at),
    raw: d,
  };
}

export type TimelineScopeKind = 'resource' | 'subscription';

export interface TimelineLifecycleEvent {
  event_type: 'proposal_created' | 'proposal_approved' | 'approval_withdrawn' | 'reservation_handoff_completed';
  event_at: string;
  actor_id: string | null;
  actor_name: string | null;
  data: Record<string, unknown>;
}

export interface ResourceTimelineEntry {
  kind: 'proposal' | 'ledger';
  record: Record<string, unknown>;
  scope_kind: TimelineScopeKind;
  events: TimelineLifecycleEvent[];
  event_at: string | null;
  timestamp_state: 'known' | 'missing' | 'invalid';
  execution_state: 'completed' | 'not_started' | 'rejected' | 'unknown' | 'not_applicable';
  linked_action_state: 'available' | 'unresolved' | 'not_applicable';
  conflicts: { action_id: string; resolution: 'available' | 'unresolved'; reason: string | null }[];
}

export interface ResourceTimelineGroup {
  resource_key: string;
  scope_kind: TimelineScopeKind;
  display_resource_ids: string[];
  incarnation: 'unknown';
  partial: true;
  entries: ResourceTimelineEntry[];
}

export interface ResourceTimelinePage {
  schema_version: 1 | 2;
  owner_id: string;
  tenant_id: string | null;
  visibility_scope: 'owner_only' | 'owner_and_tenant';
  completeness: 'page_only_not_resource_wide';
  attribution: 'not_evaluated';
  order: 'record_type_then_id_not_chronology';
  conflict_detection_scope: 'page_and_referenced_actions';
  page_size: number;
  scanned_count: number;
  returned_count: number;
  excluded_unscoped_count: number;
  resources: ResourceTimelineGroup[];
  invalid_resources: { reason: string; entry: ResourceTimelineEntry }[];
  next_cursor: string | null;
}

export class ApiContractError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'ApiContractError';
  }
}

function contractError(path: string, expected: string): never {
  throw new ApiContractError(`Invalid API response: ${path} must be ${expected}.`);
}

function requiredArray(value: unknown, path: string): unknown[] {
  if (!Array.isArray(value)) contractError(path, 'an array');
  return value;
}

function requiredString(value: unknown, path: string): string {
  if (typeof value !== 'string' || !value) contractError(path, 'a non-empty string');
  return value;
}

function nullableString(value: unknown, path: string): string | null {
  if (value !== null && typeof value !== 'string') contractError(path, 'a string or null');
  return value;
}

function requiredNumber(value: unknown, path: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) contractError(path, 'a finite number');
  return value;
}

function requiredEnum<const T extends string>(
  value: unknown,
  allowed: readonly T[],
  path: string,
): T {
  if (typeof value !== 'string' || !allowed.includes(value as T)) {
    contractError(path, `one of ${allowed.join(', ')}`);
  }
  return value as T;
}

function normalizeLifecycleEvent(value: unknown, path: string): TimelineLifecycleEvent {
  const event = asDict(value);
  const eventAt = requiredString(event.event_at, `${path}.event_at`);
  if (!/(Z|[+-]\d\d:\d\d)$/.test(eventAt) || !Number.isFinite(Date.parse(eventAt))) {
    contractError(`${path}.event_at`, 'a valid timezone-qualified timestamp');
  }
  const actorId = nullableString(event.actor_id, `${path}.actor_id`);
  const actorName = nullableString(event.actor_name, `${path}.actor_name`);
  if (!event.data || typeof event.data !== 'object' || Array.isArray(event.data)) {
    contractError(`${path}.data`, 'an object');
  }
  return {
    event_type: requiredEnum(
      event.event_type,
      ['proposal_created', 'proposal_approved', 'approval_withdrawn', 'reservation_handoff_completed'] as const,
      `${path}.event_type`,
    ),
    event_at: eventAt,
    actor_id: actorId,
    actor_name: actorName,
    data: event.data as Record<string, unknown>,
  };
}

function normalizeTimelineEntry(
  value: unknown,
  path: string,
  schemaVersion: 1 | 2,
  groupScopeKind?: TimelineScopeKind,
): ResourceTimelineEntry {
  const entry = asDict(value);
  const record = asDict(entry.record);
  if (Object.keys(record).length === 0 && (!entry.record || typeof entry.record !== 'object' || Array.isArray(entry.record))) {
    contractError(`${path}.record`, 'an object');
  }
  const scopeKind = schemaVersion === 2
    ? requiredEnum(entry.scope_kind, ['resource', 'subscription'] as const, `${path}.scope_kind`)
    : entry.scope_kind === undefined
      ? groupScopeKind ?? 'resource'
      : requiredEnum(entry.scope_kind, ['resource', 'subscription'] as const, `${path}.scope_kind`);
  if (schemaVersion === 2 && groupScopeKind !== undefined && scopeKind !== groupScopeKind) {
    contractError(`${path}.scope_kind`, `the group scope_kind (${groupScopeKind})`);
  }
  const events = schemaVersion === 2
    ? requiredArray(entry.events, `${path}.events`).map((event, index) => normalizeLifecycleEvent(event, `${path}.events[${index}]`))
    : entry.events === undefined
      ? []
      : requiredArray(entry.events, `${path}.events`).map((event, index) => normalizeLifecycleEvent(event, `${path}.events[${index}]`));
  return {
    kind: requiredEnum(entry.kind, ['proposal', 'ledger'] as const, `${path}.kind`),
    record,
    scope_kind: scopeKind,
    events,
    event_at: nullableString(entry.event_at, `${path}.event_at`),
    timestamp_state: requiredEnum(entry.timestamp_state, ['known', 'missing', 'invalid'] as const, `${path}.timestamp_state`),
    execution_state: requiredEnum(
      entry.execution_state,
      ['completed', 'not_started', 'rejected', 'unknown', 'not_applicable'] as const,
      `${path}.execution_state`,
    ),
    linked_action_state: requiredEnum(
      entry.linked_action_state,
      ['available', 'unresolved', 'not_applicable'] as const,
      `${path}.linked_action_state`,
    ),
    conflicts: requiredArray(entry.conflicts, `${path}.conflicts`).map((value, index) => {
      const conflict = asDict(value);
      const reason = conflict.reason;
      if (reason !== null && typeof reason !== 'string') {
        contractError(`${path}.conflicts[${index}].reason`, 'a string or null');
      }
      return {
        action_id: requiredString(conflict.action_id, `${path}.conflicts[${index}].action_id`),
        resolution: requiredEnum(
          conflict.resolution,
          ['available', 'unresolved'] as const,
          `${path}.conflicts[${index}].resolution`,
        ),
        reason,
      };
    }),
  };
}

export function normalizeResourceTimelinePage(value: unknown): ResourceTimelinePage {
  const page = asDict(value);
  if (page.schema_version !== 1 && page.schema_version !== 2) contractError('resourceTimeline.schema_version', '1 or 2');
  const schemaVersion = page.schema_version;
  const tenantId = page.tenant_id;
  if (tenantId !== null && (typeof tenantId !== 'string' || !tenantId)) {
    contractError('resourceTimeline.tenant_id', 'a non-empty string or null');
  }
  return {
    schema_version: schemaVersion,
    owner_id: requiredString(page.owner_id, 'resourceTimeline.owner_id'),
    tenant_id: tenantId,
    visibility_scope: requiredEnum(
      page.visibility_scope,
      ['owner_only', 'owner_and_tenant'] as const,
      'resourceTimeline.visibility_scope',
    ),
    completeness: requiredEnum(
      page.completeness,
      ['page_only_not_resource_wide'] as const,
      'resourceTimeline.completeness',
    ),
    attribution: requiredEnum(page.attribution, ['not_evaluated'] as const, 'resourceTimeline.attribution'),
    order: requiredEnum(
      page.order,
      ['record_type_then_id_not_chronology'] as const,
      'resourceTimeline.order',
    ),
    conflict_detection_scope: requiredEnum(
      page.conflict_detection_scope,
      ['page_and_referenced_actions'] as const,
      'resourceTimeline.conflict_detection_scope',
    ),
    page_size: requiredNumber(page.page_size, 'resourceTimeline.page_size'),
    scanned_count: requiredNumber(page.scanned_count, 'resourceTimeline.scanned_count'),
    returned_count: requiredNumber(page.returned_count, 'resourceTimeline.returned_count'),
    excluded_unscoped_count: requiredNumber(
      page.excluded_unscoped_count,
      'resourceTimeline.excluded_unscoped_count',
    ),
    resources: requiredArray(page.resources, 'resourceTimeline.resources').map((value, index) => {
      const group = asDict(value);
      const resourceKey = requiredString(group.resource_key, `resourceTimeline.resources[${index}].resource_key`);
      const inferredScopeKind: TimelineScopeKind = /^\/subscriptions\/[^/]+\/?$/i.test(resourceKey) ? 'subscription' : 'resource';
      const scopeKind = schemaVersion === 2
        ? requiredEnum(group.scope_kind, ['resource', 'subscription'] as const, `resourceTimeline.resources[${index}].scope_kind`)
        : group.scope_kind === undefined
          ? inferredScopeKind
          : requiredEnum(group.scope_kind, ['resource', 'subscription'] as const, `resourceTimeline.resources[${index}].scope_kind`);
      return {
        resource_key: resourceKey,
        scope_kind: scopeKind,
        display_resource_ids: requiredArray(
          group.display_resource_ids,
          `resourceTimeline.resources[${index}].display_resource_ids`,
        ).map((id, idIndex) => requiredString(
          id,
          `resourceTimeline.resources[${index}].display_resource_ids[${idIndex}]`,
        )),
        incarnation: requiredEnum(
          group.incarnation,
          ['unknown'] as const,
          `resourceTimeline.resources[${index}].incarnation`,
        ),
        partial: group.partial === true
          ? true
          : contractError(`resourceTimeline.resources[${index}].partial`, 'true'),
        entries: requiredArray(
          group.entries,
          `resourceTimeline.resources[${index}].entries`,
        ).map((entry, entryIndex) => normalizeTimelineEntry(
          entry,
          `resourceTimeline.resources[${index}].entries[${entryIndex}]`,
          schemaVersion,
          scopeKind,
        )),
      };
    }),
    invalid_resources: requiredArray(
      page.invalid_resources,
      'resourceTimeline.invalid_resources',
    ).map((value, index) => {
      const invalid = asDict(value);
      return {
        reason: requiredString(
          invalid.reason,
          `resourceTimeline.invalid_resources[${index}].reason`,
        ),
        entry: normalizeTimelineEntry(
          invalid.entry,
          `resourceTimeline.invalid_resources[${index}].entry`,
          schemaVersion,
        ),
      };
    }),
    next_cursor: nullableString(page.next_cursor, 'resourceTimeline.next_cursor'),
  };
}

export async function normalizeLedgerSummary(
  value: unknown,
  loadEntries: () => Promise<unknown>,
): Promise<LedgerSummary> {
  const data = asDict(value);
  const totals = asDict(data.totals);
  const embeddedItems = Array.isArray(data.items)
    ? data.items
    : Array.isArray(data.entries)
      ? data.entries
      : undefined;
  const verifiedActionCount = asNum(data.verified_action_count);
  const embeddedItemsProveZeroMeasurements = embeddedItems?.length === 0
    && data.summary_complete === true
    && verifiedActionCount === 0;
  let items = embeddedItems?.map(normalizeLedgerItem) ?? [];
  let itemsStatus: LedgerSummary['items_status'] = 'available';
  let itemsError: string | undefined;
  if (!embeddedItems || (embeddedItems.length === 0 && !embeddedItemsProveZeroMeasurements)) {
    try {
      const entries = await loadEntries();
      const entryData = asDict(entries);
      const values = Array.isArray(entries)
        ? entries
        : Array.isArray(entryData.entries)
          ? entryData.entries
          : Array.isArray(entryData.items)
            ? entryData.items
            : contractError('ledger entries', 'an array or an object containing entries/items');
      items = values.map(normalizeLedgerItem);
    } catch (err) {
      itemsStatus = 'partial';
      itemsError = errorMessage(err);
    }
  }
  const provenance = asDict(data.provenance);
  return {
    attribution_conflict_count: asNum(data.attribution_conflict_count),
    provisional_entry_count: asNum(data.provisional_entry_count),
    excluded_estimate_count: asNum(data.excluded_estimate_count),
    unique_measured_resource_count: asNum(data.unique_measured_resource_count),
    summary_complete: typeof data.summary_complete === 'boolean' ? data.summary_complete : undefined,
    summary_record_limit_per_type: asNum(data.summary_record_limit_per_type),
    estimate_proposals: Array.isArray(data.estimate_proposals) ? data.estimate_proposals.map(normalizeProposal) : undefined,
    estimated_monthly_savings:
      asNum(data.estimated_monthly_savings_usd) ??
      asNum(data.estimated_monthly_savings) ??
      asNum(totals.estimated) ??
      asNum(data.estimated) ??
      0,
    realized_monthly_savings:
      asNum(data.realized_monthly_savings_usd) ??
      asNum(data.realized_monthly_savings) ??
      asNum(totals.realized) ??
      asNum(data.realized) ??
      0,
    proposal_count: asNum(data.proposal_count),
    verified_action_count: verifiedActionCount,
    currency: asStr(data.currency) || 'USD',
    items,
    items_status: itemsStatus,
    items_error: itemsError,
    provenance: Object.keys(provenance).length ? provenance : undefined,
  };
}

export const ledgerApi = {
  resourceTimeline: (cursor?: string): Promise<ResourceTimelinePage> =>
    firstAvailable(['/api/actions/ledger/resource-timeline'], path =>
      http.get(path, { params: { page_size: 100, ...(cursor ? { cursor } : {}) } })
        .then(response => normalizeResourceTimelinePage(response.data))),
  summary: async (): Promise<LedgerSummary> => {
    const data = await firstAvailable(
      ['/api/actions/ledger/summary'],
      (p) => http.get(p).then((r) => r.data),
    );
    return normalizeLedgerSummary(
      data,
      () => firstAvailable(['/api/actions/ledger'], (p) => http.get(p).then((r) => r.data)),
    );
  },
};

// ---------------------------------------------------------------------------
// Preflight hub (/api/preflight/*): IaC cost reviews and scans from repositories
// ---------------------------------------------------------------------------

export type PreflightReviewStatus = 'ok' | 'review' | 'over_budget';
export type PreflightFix = 'auto' | 'manual' | 'advisory';
export type PreflightVerificationStatus = 'pending' | 'verified' | 'unresolved';

export interface PreflightTotals {
  repositories: number;
  potential: number;
  auto: number;
  monthly: number;
  open_reviews: number;
  realized_saving: number;
  accuracy: { verified: number; median_error_percent: number | null; enabled: boolean | null; awaiting: number };
}

export interface PreflightRepository {
  repo: string;
  currency?: string;
  scanned_at: string | null;
  last_review_at?: string | null;
  pricing_coverage?: { priced: number | null; billable: number | null };
  potential: number;
  auto: number;
  findings: number;
  monthly: number;
  open_reviews: number;
  fix_prs: { open: number; merged: number };
}

export interface PreflightEnvironment {
  name: string;
  base: number | null;
  head: number | null;
  delta: number | null;
  status?: string;
  reasons: string[];
}

export interface PreflightPriced {
  monthly: number | null;
  basis?: string;
  summary?: string;
}

export interface PreflightChange {
  environment?: string;
  address?: string;
  name?: string;
  type?: string;
  action?: string;
  delta: number | null;
  before: PreflightPriced | null;
  after: PreflightPriced | null;
}

export interface PreflightReview {
  repo: string;
  number: number;
  title: string;
  url?: string;
  status?: PreflightReviewStatus | string;
  environments: PreflightEnvironment[];
  merged: boolean;
  merged_at?: string | null;
  fix_rule?: string | null;
  received_at?: string;
  currency?: string;
  changes: PreflightChange[];
  coverage?: { changed: number; unpriced: number; truncated: boolean };
  run_url?: string;
}

export interface PreflightVerification {
  repo?: string;
  number: number;
  kind?: 'fix' | 'change' | string;
  status?: PreflightVerificationStatus | string;
  estimated_monthly_delta: number | null;
  billed_monthly_delta: number | null;
  error_percent: number | null;
  realized_monthly_saving: number | null;
  resources: { address?: string; resource_id?: string; estimated: number | null; billed: number | null }[];
  notes: string[];
}

export interface PreflightFinding {
  rule: string;
  title?: string;
  environment?: string;
  resource?: string;
  type?: string;
  fix?: PreflightFix | string;
  reason?: string;
  detail?: string;
  tradeoff?: string;
  change?: string;
  file?: string;
  line?: number;
  current: number | null;
  proposed: number | null;
  saving: number | null;
  group?: string;
}

export interface PreflightScan {
  repo: string;
  currency?: string;
  received_at?: string;
  run_url?: string;
  findings: PreflightFinding[];
}

export interface PreflightOverview {
  totals: PreflightTotals;
  repositories: PreflightRepository[];
  reviews: PreflightReview[];
  verifications: PreflightVerification[];
}

export interface PreflightRepositoryDetail {
  repo: string;
  scan: PreflightScan | null;
  reviews: PreflightReview[];
  verifications: PreflightVerification[];
}

const asNullableNum = (v: unknown): number | null => asNum(v) ?? null;
const asStrings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string') : []);

function preflightCount(value: unknown): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 ? value : null;
}

function normalizePricingCoverage(raw: unknown): NonNullable<PreflightRepository['pricing_coverage']> {
  const d = asDict(raw);
  const priced = preflightCount(d.priced);
  const billable = preflightCount(d.billable);
  return priced !== null && billable !== null && priced <= billable ? { priced, billable } : { priced: null, billable: null };
}

function normalizeChangeCoverage(raw: unknown): PreflightReview['coverage'] {
  const d = asDict(raw);
  const changed = preflightCount(d.changed);
  const unpriced = preflightCount(d.unpriced);
  return changed !== null && unpriced !== null && unpriced <= changed && typeof d.truncated === 'boolean'
    ? { changed, unpriced, truncated: d.truncated } : undefined;
}

function normalizePriced(raw: unknown): PreflightPriced | null {
  if (!raw || typeof raw !== 'object') return null;
  const d = asDict(raw);
  return { monthly: asNullableNum(d.monthly), basis: asStr(d.basis), summary: asStr(d.summary) };
}

export function normalizePreflightReview(raw: unknown): PreflightReview {
  const d = asDict(raw);
  return {
    repo: asStr(d.repo) || '',
    number: asNum(d.number) ?? 0,
    title: asStr(d.title) || '',
    url: asStr(d.url),
    status: asStr(d.status),
    environments: (Array.isArray(d.environments) ? d.environments : []).map((e) => {
      const env = asDict(e);
      return { name: asStr(env.name) || 'default', base: asNullableNum(env.base), head: asNullableNum(env.head),
        delta: asNullableNum(env.delta), status: asStr(env.status), reasons: asStrings(env.reasons) };
    }),
    merged: d.merged === true,
    merged_at: asStr(d.merged_at) ?? null,
    fix_rule: asStr(d.fix_rule) ?? null,
    received_at: asStr(d.received_at),
    currency: asStr(d.currency),
    coverage: normalizeChangeCoverage(d.coverage),
    run_url: asStr(d.run_url),
    changes: (Array.isArray(d.changes) ? d.changes : []).map((c) => {
      const ch = asDict(c);
      return { environment: asStr(ch.environment), address: asStr(ch.address), name: asStr(ch.name), type: asStr(ch.type),
        action: asStr(ch.action), delta: asNullableNum(ch.delta), before: normalizePriced(ch.before), after: normalizePriced(ch.after) };
    }),
  };
}

export function normalizePreflightVerification(raw: unknown): PreflightVerification {
  const d = asDict(raw);
  return {
    repo: asStr(d.repo),
    number: asNum(d.number) ?? 0,
    kind: asStr(d.kind),
    status: asStr(d.status),
    estimated_monthly_delta: asNullableNum(d.estimated_monthly_delta),
    billed_monthly_delta: asNullableNum(d.billed_monthly_delta),
    error_percent: asNullableNum(d.error_percent),
    realized_monthly_saving: asNullableNum(d.realized_monthly_saving),
    resources: (Array.isArray(d.resources) ? d.resources : []).map((r) => {
      const res = asDict(r);
      return { address: asStr(res.address), resource_id: asStr(res.resource_id), estimated: asNullableNum(res.estimated), billed: asNullableNum(res.billed) };
    }),
    notes: asStrings(d.notes),
  };
}

export function normalizePreflightOverview(raw: unknown): PreflightOverview {
  const d = asDict(raw);
  const t = asDict(d.totals);
  const accuracy = asDict(t.accuracy);
  return {
    totals: {
      repositories: asNum(t.repositories) ?? 0,
      potential: asNum(t.potential) ?? 0,
      auto: asNum(t.auto) ?? 0,
      monthly: asNum(t.monthly) ?? 0,
      open_reviews: asNum(t.open_reviews) ?? 0,
      realized_saving: asNum(t.realized_saving) ?? 0,
      accuracy: {
        verified: asNum(accuracy.verified) ?? 0,
        median_error_percent: asNullableNum(accuracy.median_error_percent),
        enabled: typeof accuracy.enabled === 'boolean' ? accuracy.enabled : null,
        awaiting: asNum(accuracy.awaiting) ?? 0,
      },
    },
    repositories: (Array.isArray(d.repositories) ? d.repositories : []).map((r) => {
      const row = asDict(r);
      const fix = asDict(row.fix_prs);
      return {
        repo: asStr(row.repo) || '',
        currency: asStr(row.currency),
        scanned_at: asStr(row.scanned_at) ?? null,
        last_review_at: asStr(row.last_review_at) ?? null,
        pricing_coverage: normalizePricingCoverage(row.pricing_coverage),
        potential: asNum(row.potential) ?? 0,
        auto: asNum(row.auto) ?? 0,
        findings: asNum(row.findings) ?? 0,
        monthly: asNum(row.monthly) ?? 0,
        open_reviews: asNum(row.open_reviews) ?? 0,
        fix_prs: { open: asNum(fix.open) ?? 0, merged: asNum(fix.merged) ?? 0 },
      };
    }),
    reviews: (Array.isArray(d.reviews) ? d.reviews : []).map(normalizePreflightReview),
    verifications: (Array.isArray(d.verifications) ? d.verifications : []).map(normalizePreflightVerification),
  };
}

export function normalizePreflightRepository(raw: unknown): PreflightRepositoryDetail {
  const d = asDict(raw);
  const scan = d.scan && typeof d.scan === 'object' ? asDict(d.scan) : null;
  return {
    repo: asStr(d.repo) || '',
    scan: scan ? {
      repo: asStr(scan.repo) || asStr(d.repo) || '',
      currency: asStr(scan.currency),
      received_at: asStr(scan.received_at),
      run_url: asStr(scan.run_url),
      findings: (Array.isArray(scan.findings) ? scan.findings : []).map((f) => {
        const row = asDict(f);
        return {
          rule: asStr(row.rule) || 'other', title: asStr(row.title), environment: asStr(row.environment),
          resource: asStr(row.resource) || asStr(row.address), type: asStr(row.type), fix: asStr(row.fix),
          reason: asStr(row.reason), detail: asStr(row.detail), tradeoff: asStr(row.tradeoff), change: asStr(row.change),
          file: asStr(row.file), line: asNum(row.line), current: asNullableNum(row.current),
          proposed: asNullableNum(row.proposed), saving: asNullableNum(row.saving), group: asStr(row.group),
        };
      }),
    } : null,
    reviews: (Array.isArray(d.reviews) ? d.reviews : []).map(normalizePreflightReview),
    verifications: (Array.isArray(d.verifications) ? d.verifications : []).map(normalizePreflightVerification),
  };
}

export const preflightApi = {
  /** 404 (feature off) surfaces as EndpointUnavailableError. */
  overview: async (signal?: AbortSignal): Promise<PreflightOverview> =>
    normalizePreflightOverview(await firstAvailable(['/api/preflight/overview'],
      (path) => http.get(path, { signal }).then((r) => r.data))),
  /** `repo` is "owner/name"; a 404 here means no data for that repository. */
  repository: async (repo: string, signal?: AbortSignal): Promise<PreflightRepositoryDetail> => {
    const [owner, ...rest] = repo.split('/');
    const path = `/api/preflight/repos/${encodeURIComponent(owner)}/${encodeURIComponent(rest.join('/'))}`;
    const { data } = await http.get(path, { signal });
    return normalizePreflightRepository(data);
  },
};

// ---------------------------------------------------------------------------
// Insights
// ---------------------------------------------------------------------------

export interface Insight {
  id: string;
  title: string;
  summary: string;
  job_name?: string;
  severity?: string;
  created_at?: string;
  details: Dict;
  raw: Dict;
}

export function normalizeInsight(raw: unknown): Insight {
  const d = asDict(raw);
  return {
    id: asStr(d.id) || '',
    title: asStr(d.title) || asStr(d.job_name) || 'Insight',
    summary: asStr(d.summary) || asStr(d.description) || '',
    job_name: asStr(d.job_name) || asStr(d.job),
    severity: asStr(d.severity),
    created_at: asStr(d.created_at),
    details: asDict(d.details),
    raw: d,
  };
}

export const capabilitiesApi = {
  get: async (signal?: AbortSignal): Promise<Record<'action_center' | 'weekly_insights' | 'savings_ledger' | 'preflight', boolean>> => {
    const { data } = await http.get('/api/auth/capabilities', { signal });
    return {
      action_center: data?.features?.action_center === true,
      weekly_insights: data?.features?.weekly_insights === true,
      savings_ledger: data?.features?.savings_ledger === true,
      preflight: data?.features?.preflight === true,
    };
  },
};

export const insightsApi = {
  latestWeeklyDigest: async (signal?: AbortSignal): Promise<Insight | null> => {
    const { data } = await http.get('/api/insights/latest-weekly-digest', { signal });
    if (data.digest === null) return null;
    const digest = normalizeInsight(data.digest);
    if (!digest.id || digest.job_name !== 'weekly-digest') throw new Error('Invalid weekly digest response.');
    return digest;
  },
  get: async (id: string, reportVersion?: number, signal?: AbortSignal): Promise<Insight> => {
    const { data } = await http.get(`/api/insights/${encodeURIComponent(id)}`, { params: { reportVersion }, signal });
    const insight = normalizeInsight(data.insight);
    if (insight.id !== id || (reportVersion !== undefined && Number(insight.details.report_version ?? 1) !== reportVersion)) {
      throw new Error('The saved report reference no longer matches.');
    }
    return insight;
  },
  list: async (limit = 50): Promise<Insight[]> => {
    const data = await firstAvailable(['/api/insights'], (p) =>
      http.get(p, { params: { limit } }).then((r) => r.data),
    );
    return pickArray(data, ['insights', 'items']).map(normalizeInsight);
  },
};

// ---------------------------------------------------------------------------
// Proactive jobs (manual run)
// ---------------------------------------------------------------------------

export const JOB_NAMES = ['weekly-digest', 'daily-anomaly-scan', 'monthly-close-pack'] as const;
export type JobName = (typeof JOB_NAMES)[number];

export type JobRunDispatch = {
  run_id: string;
  status: string;
  stage: string;
  correlation_id: string;
  status_url: string;
  deduplicated: boolean;
};

export type JobRunStatus = {
  run_id: string;
  job_name: JobName;
  period: string;
  executor: string;
  status: 'queued' | 'running' | 'completed' | 'failed';
  stage: string;
  attempt: number;
  max_attempts: number;
  /** Earliest time a queued run may be claimed; later than now while waiting to retry. */
  available_at?: string | null;
  created_at: string;
  updated_at: string;
  correlation_id: string;
  result?: {
    created_count?: number;
    message?: string;
    insight_id?: string | null;
    notifications?: Dict[];
  } | null;
  error?: {
    code?: string;
    message?: string;
    retryable?: boolean;
  } | null;
  notification_status?: string;
  notification_error?: string | null;
  report_version?: number;
  source_insight_id?: string;
  scope?: string;
  action_owner_id?: string;
};

export const jobsApi = {
  refreshReport: async (insightId: string): Promise<JobRunDispatch> => {
    const response = await http.post(`/api/insights/${encodeURIComponent(insightId)}/refresh`, {});
    return response.data as JobRunDispatch;
  },
  /** Validate and durably enqueue a job. Completion is read from getStatus. */
  run: async (name: JobName): Promise<JobRunDispatch> => {
    const data = await firstAvailable([`/api/jobs/${encodeURIComponent(name)}/run`], (p) =>
      http.post(p, {}).then((r) => r.data),
    );
    return data as JobRunDispatch;
  },
  getStatus: async (runId: string): Promise<JobRunStatus> => {
    const data = await firstAvailable([`/api/jobs/runs/${encodeURIComponent(runId)}`], (p) =>
      http.get(p).then((r) => r.data),
    );
    return data as JobRunStatus;
  },
  retry: async (runId: string): Promise<JobRunDispatch> => {
    const data = await firstAvailable([`/api/jobs/runs/${encodeURIComponent(runId)}/retry`], (p) =>
      http.post(p, {}).then((r) => r.data),
    );
    return data as JobRunDispatch;
  },
};

// ---------------------------------------------------------------------------
// Demo mode
// ---------------------------------------------------------------------------

function readDemoFlag(data: unknown): boolean | undefined {
  const d = asDict(data);
  for (const key of ['demo_mode', 'demoMode', 'demo']) {
    const v = d[key];
    if (typeof v === 'boolean') return v;
    if (typeof v === 'string') return ['1', 'true', 'yes'].includes(v.toLowerCase());
  }
  return undefined;
}

export type DemoModeState = 'demo' | 'live' | 'unknown';

/** Reports demo/live only when a probe provides an explicit flag. */
export async function fetchDemoModeState(): Promise<DemoModeState> {
  for (const path of ['/api/config', '/api/health', '/health']) {
    try {
      const data = await http.get(path).then((r) => r.data);
      const flag = readDemoFlag(data);
      if (flag !== undefined) return flag ? 'demo' : 'live';
    } catch {
      // Try the next probe.
    }
  }
  return 'unknown';
}

/** Legacy boolean helper retained for existing consumers. */
export async function fetchDemoMode(): Promise<boolean> {
  return (await fetchDemoModeState()) === 'demo';
}

// ---------------------------------------------------------------------------
// Chat hand-off ("Ask Haris about this")
// ---------------------------------------------------------------------------

export const CHAT_PREFILL_KEY = 'haris.chatPrefill';

export interface InsightChatPrefill {
  prompt: string;
  insightId: string;
  reportVersion: number;
}

/** Stash a prompt for ChatWindow; return false when session storage is unavailable. */
export function setChatPrefill(prompt: string | InsightChatPrefill, owner?: string): boolean {
  try {
    sessionStorage.removeItem(CHAT_PREFILL_KEY);
    sessionStorage.removeItem(`${CHAT_PREFILL_KEY}.owner`);
    if (owner) sessionStorage.setItem(`${CHAT_PREFILL_KEY}.owner`, owner);
    sessionStorage.setItem(CHAT_PREFILL_KEY, typeof prompt === 'string' ? prompt : JSON.stringify(prompt));
    return true;
  } catch {
    return false;
  }
}

export function consumeChatPrefill(owner?: string | null): string | InsightChatPrefill | null {
  try {
    const v = sessionStorage.getItem(CHAT_PREFILL_KEY);
    const storedOwner = sessionStorage.getItem(`${CHAT_PREFILL_KEY}.owner`);
    sessionStorage.removeItem(`${CHAT_PREFILL_KEY}.owner`);
    if (v) sessionStorage.removeItem(CHAT_PREFILL_KEY);
    if (storedOwner && storedOwner !== owner) return null;
    if (v?.startsWith('{')) {
      try {
        const value = JSON.parse(v);
        if (typeof value.prompt === 'string' && typeof value.insightId === 'string' && value.insightId &&
            Number.isInteger(value.reportVersion) && value.reportVersion > 0) return value as InsightChatPrefill;
      } catch { /* Preserve legacy string prompts. */ }
    }
    return v;
  } catch {
    return null;
  }
}
