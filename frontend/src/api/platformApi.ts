// src/api/platformApi.ts
//
// Typed API client for the staging-only backend surfaces:
//   - /api/memory/*       (PR #70)
//   - /api/sessions/*     (PR #71)
//   - /api/skill-eval/*   (PR #69)
//
// Mirrors the auth + base-URL conventions of harisApi.ts.

import axios, { type AxiosError } from 'axios';
import { BASE_URL } from './harisApi';
import { attachAuthHeader } from '../auth/tokenProvider';

// Endpoints sit behind get_current_user, which accepts either an Entra bearer
// token or the session cookie.
const http = axios.create({
  baseURL: BASE_URL,
  withCredentials: true,
  headers: {
    'Content-Type': 'application/json',
    'X-Requested-With': 'XMLHttpRequest', // REQUIRED: CSRF protection (SPA fetch pattern)
  },
});

http.interceptors.request.use(attachAuthHeader);

// ---------------------------------------------------------------------------
// Memory (PR #70)
// ---------------------------------------------------------------------------

export type MemoryScope = 'user' | 'agent';

export interface MemoryEntry {
  scope: MemoryScope;
  content: string;
  created_at: string;
  updated_at?: string;
}

export interface MemoryListResponse {
  scope: MemoryScope;
  count: number;
  entries: MemoryEntry[];
}

export interface MemoryScopeStats {
  count: number;
  total_chars: number;
  max_chars?: number;
  last_modified?: string | null;
}

export interface MemoryStats {
  user: MemoryScopeStats;
  agent: MemoryScopeStats;
}

export const memoryApi = {
  list: (scope: MemoryScope) =>
    http.get<MemoryListResponse>(`/api/memory/${scope}`).then((r) => r.data),

  stats: () => http.get<MemoryStats>('/api/memory/stats').then((r) => r.data),

  add: (scope: MemoryScope, content: string) =>
    http.post<{ status: string; entry: MemoryEntry }>(`/api/memory/${scope}`, { content })
      .then((r) => r.data),

  replace: (scope: MemoryScope, old_text: string, new_content: string) =>
    http.put<{ status: string; entry: MemoryEntry }>(`/api/memory/${scope}`, {
      old_text,
      new_content,
    }).then((r) => r.data),

  remove: (scope: MemoryScope, old_text: string) =>
    http.delete<{ status: string }>(`/api/memory/${scope}`, {
      data: { old_text },
    }).then((r) => r.data),

  reset: (scope: MemoryScope) =>
    http.post<{ status: string; scope: MemoryScope; deleted: number }>(
      `/api/memory/${scope}/reset`,
    ).then((r) => r.data),
};

// ---------------------------------------------------------------------------
// Sessions (PR #71)
// ---------------------------------------------------------------------------

export interface SessionMessage {
  id: number;
  role: 'user' | 'assistant' | 'tool' | string;
  content: string;
  timestamp?: number | string;
  anchor?: boolean;
}

export interface SessionHit {
  session_id: string;
  title?: string | null;
  when?: string;
  source?: string;
  snippet?: string;
  match_message_id?: number;
  bookend_start?: SessionMessage[];
  messages?: SessionMessage[];
  bookend_end?: SessionMessage[];
  messages_before?: number;
  messages_after?: number;
}

export interface SessionBrowseItem {
  session_id: string;
  title?: string | null;
  started_at?: number;
  last_active?: number;
  message_count?: number;
  preview?: string;
  source?: string;
}

export interface SessionScrollResponse {
  session_id: string;
  messages: SessionMessage[];
  messages_before: number;
  messages_after: number;
}

export const sessionsApi = {
  search: (q: string, limit = 3, roleFilter?: string) =>
    http.get<{ query: string; count: number; hits: SessionHit[] }>(
      '/api/sessions/search',
      { params: { q, limit, role_filter: roleFilter } },
    ).then((r) => r.data),

  browse: (limit = 10) =>
    http.get<{ sessions: SessionBrowseItem[] }>('/api/sessions/browse', {
      params: { limit },
    }).then((r) => r.data),

  scroll: (sessionId: string, around: number, window = 5) =>
    http.get<SessionScrollResponse>(`/api/sessions/${sessionId}/scroll`, {
      params: { around, window },
    }).then((r) => r.data),
};

// ---------------------------------------------------------------------------
// Skill evaluation (PR #69)
// ---------------------------------------------------------------------------

export interface SkillScore {
  skill_name: string;
  description: string;
  chats: number;
  last_used: string | null;
  up: number;
  down: number;
  positive_pct: number | null;
  approved_updates: number;
  ai_checks: Record<'followed' | 'problem' | 'not_needed', number>;
  builtin: boolean;
  created_at: string | null;
  age_days: number | null;
  needs_attention: boolean;
  too_broad: boolean;
  unused: boolean;
  never_used: boolean;
}

export interface SkillScoreboard {
  count: number;
  scores: SkillScore[];
  can_manage: boolean;
  admins_configured: boolean;
}

export interface SkillCheck {
  result: 'followed' | 'problem' | 'not_needed';
  kind: 'missing_step' | 'failed_step' | 'incorrect_step' | null;
  step: string | null;
  step_available: boolean | null;
  checked_on: string;
}

export interface SkillImprovement {
  skill_name: string;
  change: string;
  reason: string;
}

export function skillMutationOutcomeUnknown(error: unknown): boolean {
  const response = (error as AxiosError<{ detail?: { code?: string } }>)?.response;
  return response?.data?.detail?.code === 'outcome_unknown'
    || !response?.status || response.status === 408 || response.status >= 500;
}

export const skillEvalApi = {
  scoreboard: () =>
    http.get<SkillScoreboard>('/api/skill-eval/scoreboard').then((r) => r.data),

  checks: (skillName: string) =>
    http.get<{ skill_name: string; checks: SkillCheck[] }>(
      `/api/skill-eval/skill/${encodeURIComponent(skillName)}/checks`,
    ).then((r) => r.data),

  improve: ({ skill_name, change, reason }: SkillImprovement) =>
    http.post<{ success: boolean; status: 'proposed' }>('/api/skill-eval/improve', {
      skill_name, change, reason,
    }).then((r) => r.data),
};

// ---------------------------------------------------------------------------
// Skill factory
// ---------------------------------------------------------------------------

export interface SkillRevision {
  skill_name: string;
  category: string;
  etag: string;
}

export interface ProposalRevision extends SkillRevision {
  proposal_id: string;
}

export interface ProposedSkillEntry extends ProposalRevision {
  private_draft: boolean;
  can_share: boolean;
  can_withdraw: boolean;
  content: string;
  reason: string;
  size_bytes: number;
  action: 'create' | 'update';
  created_at: string | null;
  base_hash: string | null;
  base_content?: string;
  diff?: string;
}

export interface ActiveSkillEntry extends SkillRevision {
  builtin_override: boolean;
  approved_updates: number;
}

export interface SkillReviewList {
  count: number;
  proposed: ProposedSkillEntry[];
  active: ActiveSkillEntry[];
  can_manage: boolean;
  admins_configured: boolean;
}

export interface PromoteRejectResponse {
  success: boolean;
  skill_name?: string;
  category?: string;
  status?: 'active' | 'rejected' | 'deleted';
  error?: string;
}

export interface SkillFactoryWriteItem {
  skill_name?: string;
  category?: string;
  proposal_id?: string;
  etag?: string;
  status?: string;
}

export interface SkillFactoryWriteResponse extends SkillFactoryWriteItem {
  success?: boolean;
  outcome?: 'unknown' | 'partial' | 'unavailable' | string;
  considered?: number;
  authored?: SkillFactoryWriteItem[];
  rewritten?: SkillFactoryWriteItem[];
  skipped?: Array<{ skill_name?: string }>;
  errors?: Array<{ skill_name?: string; outcome?: string; error?: string }>;
}

function isExactRevision(value: unknown): boolean {
  return typeof value === 'string' && value.trim() !== '' && value.trim() !== '*';
}

export function hasSkillRevision({ skill_name, category, etag }: SkillRevision): boolean {
  return isExactRevision(skill_name) && isExactRevision(category) && isExactRevision(etag);
}

export function hasProposalRevision(revision: ProposalRevision): boolean {
  return hasSkillRevision(revision) && isExactRevision(revision.proposal_id);
}

async function submitProposal(action: 'promote' | 'reject', revision: ProposalRevision) {
  if (!hasProposalRevision(revision)) throw new Error('An exact proposal revision is required.');
  const { skill_name, category, proposal_id, etag } = revision;
  const response = await http.post<PromoteRejectResponse>(`/api/skill-factory/${action}`, {
    skill_name, category, proposal_id, etag,
  });
  return response.data;
}

export const skillFactoryApi = {
  listProposed: () =>
    http.get<SkillReviewList>('/api/skill-factory/proposed').then((r) => r.data),

  countProposed: () =>
    http.get<{ count: number }>('/api/skill-factory/proposed/count').then((r) => r.data.count),

  authorLatest: () =>
    http.post<SkillFactoryWriteResponse>('/api/skill-factory/save-smart').then((r) => r.data),

  rewriteUnderperforming: () =>
    http.post<SkillFactoryWriteResponse>('/api/skill-factory/rewrite-underperforming').then((r) => r.data),

  share: async (request: ProposalRevision & { confirm_share: true }) => {
    if (request.confirm_share !== true) throw new Error('Explicit confirmation is required to share.');
    if (!hasProposalRevision(request)) throw new Error('An exact proposal revision is required.');
    const { skill_name, category, proposal_id, etag, confirm_share } = request;
    const response = await http.post<ProposalRevision & { success: true; status: 'proposed' }>(
      '/api/skill-factory/share', { skill_name, category, proposal_id, etag, confirm_share },
    );
    return response.data;
  },

  withdraw: async (request: ProposalRevision & { confirm_withdraw: true }) => {
    if (request.confirm_withdraw !== true) throw new Error('Explicit confirmation is required to withdraw.');
    if (!hasProposalRevision(request)) throw new Error('An exact proposal revision is required.');
    const { skill_name, category, proposal_id, etag, confirm_withdraw } = request;
    const response = await http.post<{ success: boolean }>('/api/skill-factory/withdraw', {
      skill_name, category, proposal_id, etag, confirm_withdraw,
    });
    return response.data;
  },

  promote: (revision: ProposalRevision) => submitProposal('promote', revision),

  reject: (revision: ProposalRevision) => submitProposal('reject', revision),

  retire: async (revision: SkillRevision) => {
    if (!hasSkillRevision(revision)) throw new Error('An exact skill revision is required.');
    const { skill_name, category, etag } = revision;
    const response = await http.post<PromoteRejectResponse>('/api/skill-factory/retire', {
      skill_name, category, etag,
    });
    return response.data;
  },
};

// ---------------------------------------------------------------------------
// MCP Servers catalog
// ---------------------------------------------------------------------------

export type McpTransport = 'sse' | 'http' | 'streamable-http';
export type McpApprovalMode = 'never' | 'always' | 'auto';
export type McpAuthMode = 'none' | 'bearer' | 'entra_client_credentials';

export const REVIEWED_ARM_TOOLS = [
  'query_costs', 'query_aks_costs', 'forecast_costs', 'list_dimensions', 'list_budgets',
  'get_budget', 'list_alerts', 'list_benefit_utilization', 'get_benefit_recommendations',
  'list_reservation_transactions', 'get_retail_prices',
];

export interface McpNativeSettings {
  execution_mode?: 'local' | 'foundry';
  project_connection_id?: string | null;
  allowed_tools?: string[];
  headers?: Record<string, string>;
}

export interface FoundryConnection {
  project_connection_id: string;
  url: string;
  allowed_tools: string[] | null;
}

export interface FoundryConnectionsResponse {
  execution_enabled: boolean;
  connections: FoundryConnection[];
}

export interface McpAdminCapabilities {
  can_manage: boolean;
  creation_enabled: boolean;
  reason: 'setup_available' | 'authorization_required' | 'project_configuration_required';
}

export interface ConnectionSetup {
  name: string;
  url: string;
  audience: string;
  auth_type: 'ProjectManagedIdentity';
  allowed_tools: string[];
  headers: Record<string, string>;
}

export interface RevocationRecord {
  project_connection_id: string;
  status: 'revoked';
  actor_tenant_id: string;
  actor_object_id: string;
  updated_at: string;
}

export interface ConnectionRecord extends ConnectionSetup {
  project_connection_id: string;
  status: 'draft' | 'approved' | 'revoked';
  project_principal_id: string;
  actor_tenant_id: string;
  actor_object_id: string;
  updated_at: string;
}

export type ManagedConnection = ConnectionRecord | RevocationRecord;

export interface ProjectManagedIdentity {
  id: string;
  name: string;
  identity_type: 'SystemAssigned';
  principal_id: string;
  tenant_id: string;
  resource_id: string;
}

export interface McpConnector {
  id: 'arm' | 'learn';
  name: string;
  description_short: string;
  endpoint: string;
  auth_methods: string[];
  audience: string | null;
  audience_provenance: string | null;
  identity_compatibility: 'unverified' | 'not_applicable';
  reviewed_tool_cap: string[];
  default_tools: string[];
  headers: Record<string, string>;
  connection_kind: 'project_connection' | 'builtin';
  builtin_key: string | null;
  already_added: boolean;
}

export interface ExistingMcpConnection {
  project_connection_id: string;
  name: string;
  preset_id: 'arm';
  endpoint: string;
  auth_type: 'ProjectManagedIdentity';
  audience: string;
  project_principal_id: string;
  status: 'draft' | 'approved' | 'revoked' | 'untracked';
  publication_revision: string | null;
  metadata_status: 'verified';
}

export interface McpConnectIntent {
  preset_id: 'arm';
  name: string;
  auth_type: 'ProjectManagedIdentity';
  project_connection_id: string | null;
  allowed_tools: string[];
  expected_revision: string | null;
  acknowledge_unverified: true;
}

export interface McpConnectOperation {
  stage: 'authorize' | 'resolve' | 'verify_metadata' | 'publish_remote' | 'save_policy' | 'save_owner_row' | 'complete';
  status: 'complete' | 'failed' | 'partial';
  operation_id: string;
  project_connection_id: string | null;
  server_key: string | null;
  publication_revision: string | null;
  metadata_status: 'verified' | 'unverified';
  discovery_status: 'not_tested' | 'verified' | 'failed';
  cost_status: 'not_tested';
  next_request_ready: boolean;
  error: { code: string; retryable: boolean; outcome_unknown: boolean } | null;
}

export interface McpServer extends McpNativeSettings {
  key: string;
  name: string;
  url: string;
  transport: McpTransport | string;
  auth_mode: McpAuthMode | string;
  approval_mode: McpApprovalMode | string;
  enabled: boolean;
  builtin: boolean;
  has_token: boolean;
  has_entra?: boolean;
  entra_audience?: string | null;
  entra_scope?: string | null;
  auth_connected?: boolean;
  auth_principal?: string | null;
  auth_connected_at?: string | null;
  timeout_seconds?: number | null;
  description?: string | null;
  created_at?: string;
  updated_at?: string;
}

export interface McpServerListResponse {
  builtin: McpServer[];
  custom: McpServer[];
  transports: string[];
  auth_modes?: string[];
  approval_modes: string[];
}

export interface McpServerCreate extends McpNativeSettings {
  name: string;
  url: string;
  transport?: string;
  auth_mode?: string;
  bearer_token?: string | null;
  entra_audience?: string | null;
  entra_scope?: string | null;
  timeout_seconds?: number | null;
  approval_mode?: string;
  enabled?: boolean;
}

export interface McpServerUpdate extends McpNativeSettings {
  name?: string;
  url?: string;
  transport?: string;
  auth_mode?: string;
  bearer_token?: string | null;
  entra_audience?: string | null;
  entra_scope?: string | null;
  timeout_seconds?: number | null;
  approval_mode?: string;
  enabled?: boolean;
}

export interface McpTestResult {
  ok: boolean;
  execution_mode?: 'local' | 'foundry';
  test_kind?: 'foundry_discovery';
  status?: 'discovered' | 'configuration_validated' | 'approval_required' | 'authorization_required' | 'target_mismatch' | 'tool_mismatch' | 'timeout' | 'failed';
  connected?: boolean;
  tool_count?: number;
  tools?: string[];
  error?: string;
  metadata_verified?: boolean;
  verification_scope?: 'metadata' | null;
}

export const mcpServersApi = {
  connectors: () =>
    http.get<{ connectors: McpConnector[] }>('/api/mcp-servers/connectors').then((r) => r.data),

  existingConnections: () =>
    http.get<{ existing_connections: ExistingMcpConnection[]; truncated: boolean }>('/api/mcp-servers/admin/existing-connections').then((r) => r.data),

  connectReviewed: (body: McpConnectIntent, idempotencyKey: string) =>
    http.post<McpConnectOperation>('/api/mcp-servers/admin/connect', body, {
      headers: { 'Idempotency-Key': idempotencyKey },
    }).then((r) => r.data),

  adminCapabilities: () =>
    http.get<McpAdminCapabilities>('/api/mcp-servers/admin/capabilities').then((r) => r.data),

  adminConnections: () =>
    http.get<{ connections: ManagedConnection[] }>('/api/mcp-servers/admin/foundry-connections').then((r) => r.data),

  managedIdentities: () =>
    http.get<{ identities: ProjectManagedIdentity[] }>('/api/mcp-servers/admin/managed-identities').then((r) => r.data),

  setupConnection: (body: ConnectionSetup, importExisting: boolean) =>
    http.post<ConnectionRecord>(`/api/mcp-servers/admin/foundry-connections${importExisting ? '/import' : ''}`, body).then((r) => r.data),

  testConnection: (name: string) =>
    http.post<McpTestResult>(`/api/mcp-servers/admin/foundry-connections/${encodeURIComponent(name)}/test`).then((r) => r.data),

  approveConnection: (name: string, body: { approved: true; allowed_tools: string[] } | { approved: false }) =>
    http.put<ManagedConnection>(`/api/mcp-servers/admin/foundry-connections/${encodeURIComponent(name)}/approval`, body).then((r) => r.data),

  foundryConnections: () =>
    http.get<FoundryConnectionsResponse>('/api/mcp-servers/foundry-connections').then((r) => r.data),

  list: () =>
    http.get<McpServerListResponse>('/api/mcp-servers/').then((r) => r.data),

  add: (body: McpServerCreate) =>
    http.post<McpServer>('/api/mcp-servers/', body).then((r) => r.data),

  update: (key: string, body: McpServerUpdate) =>
    http.put<McpServer>(`/api/mcp-servers/${encodeURIComponent(key)}`, body).then((r) => r.data),

  remove: (key: string) =>
    http.delete<void>(`/api/mcp-servers/${encodeURIComponent(key)}`).then((r) => r.data),

  toggle: (key: string, enabled: boolean) =>
    http.post<{ key: string; enabled: boolean }>(
      `/api/mcp-servers/${encodeURIComponent(key)}/toggle`,
      { enabled },
    ).then((r) => r.data),

  test: (body: McpNativeSettings & {
    url: string;
    transport?: string;
    auth_mode?: string;
    bearer_token?: string | null;
    entra_audience?: string | null;
    entra_scope?: string | null;
    approval_mode?: string;
    timeout_seconds?: number | null;
  }) =>
    http.post<McpTestResult>('/api/mcp-servers/test', body).then((r) => r.data),

  connect: (key: string, body?: { bearer_token?: string | null }) =>
    http.post<McpTestResult>(`/api/mcp-servers/${encodeURIComponent(key)}/connect`, body || {}).then((r) => r.data),

  disconnect: (key: string) =>
    http.post<{ ok: boolean; key: string; connected: boolean }>(`/api/mcp-servers/${encodeURIComponent(key)}/disconnect`, {}).then((r) => r.data),
};

// ---------------------------------------------------------------------------
// FOCUS cost ingestion (offline / snapshot upload)
// ---------------------------------------------------------------------------
//
// Lets a FinOps engineer upload a FOCUS-format cost & usage export (Parquet or
// CSV) and analyze it with no live cloud connection. Backs /api/ingest/*.

export interface IngestResult {
  success: boolean;
  dataset_id: string;
  dataset_name?: string;
  rows_received: number;
  rows_ingested: number;
  rows_failed: number;
  persisted: boolean;
  focus_version: string;
  errors: Array<{ row: number; error: string }>;
  message: string;
}

export interface CostDataset {
  id: string;
  datasetId: string;
  name?: string;
  source?: string;
  focus_version?: string;
  rows_received?: number;
  rows_ingested?: number;
  rows_failed?: number;
  created_at?: string;
  updated_at?: string;
}

export interface ServiceCategoryRow {
  category?: string | null;
  effective?: number;
  billed?: number;
  list?: number;
  items?: number;
}

export interface CostTrendPoint {
  date?: string | null;
  effective?: number;
  billed?: number;
}

export type KpiStatus = 'green' | 'yellow' | 'red' | 'na' | 'info';

export interface CostKpi {
  id: string;
  name: string;
  value?: number | null;
  display: string;
  unit?: string;
  formula?: string;
  category?: string;
  reference?: string;
  status: KpiStatus;
  thresholds?: string;
  computable?: boolean;
  missing_inputs?: string[];
  detail?: string;
}

export interface CostSummary {
  datasetId: string;
  total_effective_cost: number;
  total_billed_cost: number;
  total_list_cost: number;
  estimated_savings_vs_list: number;
  by_service_category: ServiceCategoryRow[];
  daily_trend?: CostTrendPoint[];
  kpis?: CostKpi[];
}

export interface IngestHealth {
  status: string;
  service: string;
  persistence_enabled: boolean;
  backend: string;
}

export interface LiveKpisResponse {
  available: boolean;
  days_back: number;
  source?: string;
  kpis: CostKpi[];
  needs_more_data?: Array<{ id: string; name: string; category?: string; missing_inputs?: string[]; reference?: string }>;
  message?: string;
}

export const costApi = {
  health: () => http.get<IngestHealth>('/api/ingest/health').then((r) => r.data),

  // Upload a FOCUS file (Parquet or CSV). Uses multipart/form-data; the shared
  // CSRF header is preserved but Content-Type is overridden so the browser sets
  // the multipart boundary.
  uploadFile: (file: File, datasetName?: string, focusVersion?: string) => {
    const form = new FormData();
    form.append('file', file);
    if (datasetName) form.append('dataset_name', datasetName);
    if (focusVersion) form.append('focus_version', focusVersion);
    return http
      .post<IngestResult>('/api/ingest/canonical/file', form, {
        headers: { 'Content-Type': 'multipart/form-data' },
      })
      .then((r) => r.data);
  },

  // Ingest FOCUS rows already parsed to JSON (e.g. small pasted samples).
  ingestRows: (rows: Array<Record<string, unknown>>, datasetName?: string, focusVersion?: string) =>
    http
      .post<IngestResult>('/api/ingest/canonical', {
        rows,
        dataset_name: datasetName,
        focus_version: focusVersion,
      })
      .then((r) => r.data),

  listDatasets: () =>
    http.get<{ datasets: CostDataset[] }>('/api/ingest/datasets').then((r) => r.data),

  summary: (datasetId: string) =>
    http.get<CostSummary>(`/api/ingest/datasets/${encodeURIComponent(datasetId)}/summary`).then((r) => r.data),

  items: (datasetId: string, limit = 100) =>
    http
      .get<{ dataset_id: string; items: Array<Record<string, unknown>> }>(
        `/api/ingest/datasets/${encodeURIComponent(datasetId)}/items?limit=${limit}`,
      )
      .then((r) => r.data),

  remove: (datasetId: string) =>
    http
      .delete<{ dataset_id: string; deleted: number }>(
        `/api/ingest/datasets/${encodeURIComponent(datasetId)}`,
      )
      .then((r) => r.data),

  liveKpis: (daysBack = 30) =>
    http.get<LiveKpisResponse>(`/api/ingest/live-kpis?days_back=${daysBack}`).then((r) => r.data),
};

