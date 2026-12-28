export interface ActionFailureDetails {
  message?: string | null;
  code?: string | null;
  stage?: string | null;
  operation_outcome?: string | null;
  provider_status_code?: number | string | null;
  provider_error_code?: string | null;
  provider_request_id?: string | null;
  execution_attempt_id?: string | null;
  missing_action?: string | null;
  target_scope?: string | null;
  retry_safe?: boolean | null;
}

export interface ActionFailureSummary {
  title: string;
  summary: string;
  nextStep: string;
}

const UNKNOWN_TITLE = 'Action could not complete';
const UNKNOWN_NEXT_STEP = 'Review the Azure details, refresh the proposal, and try again only if the outcome is known.';

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value) ? (value as Record<string, unknown>) : {};

const asString = (value: unknown): string | undefined =>
  typeof value === 'string' && value.trim() ? value.trim() : undefined;

const asNumber = (value: unknown): number | undefined => {
  if (typeof value === 'number' && Number.isFinite(value)) return value;
  if (typeof value === 'string' && value.trim() && Number.isFinite(Number(value))) return Number(value);
  return undefined;
};

export function normalizeActionFailureDetails(value: unknown): ActionFailureDetails | null {
  const detail = asRecord(value);
  if (Object.keys(detail).length === 0) return null;
  const normalized: ActionFailureDetails = {
    message: asString(detail.message) ?? null,
    code: asString(detail.code) ?? null,
    stage: asString(detail.stage) ?? null,
    operation_outcome: asString(detail.operation_outcome) ?? null,
    provider_status_code: asNumber(detail.provider_status_code) ?? asString(detail.provider_status_code) ?? null,
    provider_error_code: asString(detail.provider_error_code) ?? null,
    provider_request_id: asString(detail.provider_request_id) ?? null,
    execution_attempt_id: asString(detail.execution_attempt_id) ?? null,
    missing_action: asString(detail.missing_action) ?? null,
    target_scope: asString(detail.target_scope) ?? null,
    retry_safe: typeof detail.retry_safe === 'boolean' ? detail.retry_safe : null,
  };
  if (
    !normalized.message &&
    !normalized.code &&
    !normalized.stage &&
    !normalized.operation_outcome &&
    !normalized.provider_status_code &&
    !normalized.provider_error_code &&
    !normalized.provider_request_id &&
    !normalized.execution_attempt_id &&
    !normalized.missing_action &&
    !normalized.target_scope
  ) {
    return null;
  }
  return normalized;
}

export function actionFailureDetailsFromError(err: unknown): ActionFailureDetails | null {
  return normalizeActionFailureDetails(asRecord(asRecord(asRecord(err).response).data).detail);
}

function scopeText(scope?: string | null): string {
  return scope ? ` on ${scope}` : '';
}

function missingActionText(action?: string | null): string {
  return action ? ` (${action})` : '';
}

function writePermissionStep(action?: string | null, scope?: string | null): string {
  if (!action || action === 'Microsoft.Resources/tags/write') {
    return `Ask for Tag Contributor${missingActionText(action || 'Microsoft.Resources/tags/write')}${scopeText(scope)} or ask the resource owner to run a new proposal.`;
  }
  return `Ask for Azure permission${missingActionText(action)}${scopeText(scope)} or ask the resource owner to run a new proposal.`;
}

const RECONCILE_FIRST_STEP =
  'Check the resource directly in Azure before any retry. Do not replay this record or create a new proposal until the final state is known.';

export function summarizeActionFailure(details: ActionFailureDetails | null | undefined): ActionFailureSummary | null {
  const summary = summarizeKnownActionFailure(details);
  if (summary && details?.operation_outcome === 'unknown' && details.code !== 'azure_operation_outcome_unknown') {
    return { ...summary, nextStep: RECONCILE_FIRST_STEP };
  }
  return summary;
}

function summarizeKnownActionFailure(details: ActionFailureDetails | null | undefined): ActionFailureSummary | null {
  if (!details) return null;
  const scope = details.target_scope;
  const missingAction = details.missing_action;
  const message = details.message || UNKNOWN_TITLE;

  switch (details.code) {
    case 'invalid_action_target':
      return {
        title: 'This target is not valid for the action',
        summary: message,
        nextStep: 'Create a new proposal with the exact Azure resource ID and action type.',
      };
    case 'obo_token_exchange_failed':
      return {
        title: 'Microsoft sign-in could not be exchanged for Azure access',
        summary: message,
        nextStep: 'Sign out and sign in with Microsoft again, then retry from a fresh proposal if the action did not start.',
      };
    case 'execution_identity_unavailable':
      return {
        title: 'Running with your Azure account is not configured',
        summary: message,
        nextStep: 'Ask an administrator to configure user execution for Haris. Haris will not fall back to its managed identity.',
      };
    case 'user_lacks_write_on_scope':
      return {
        title: "Your Azure account can't change this resource",
        summary: message,
        nextStep: writePermissionStep(missingAction, scope),
      };
    case 'execution_requires_entra_user':
      return {
        title: 'Microsoft sign-in is required',
        summary: message,
        nextStep: 'Sign in with Microsoft, then run the action with your Azure account.',
      };
    case 'azure_authorization_failed':
      return {
        title: "Azure denied this account's permission",
        summary: message,
        nextStep: `Ask for the required Azure permission${missingActionText(missingAction)}${scopeText(scope)}, then create a fresh retry proposal.`,
      };
    case 'azure_target_not_found':
      return {
        title: 'Azure could not find the target resource',
        summary: message,
        nextStep: 'Refresh Azure inventory, confirm the resource still exists, and create a new proposal if needed.',
      };
    case 'azure_conflict':
      return {
        title: 'Azure reported a resource conflict',
        summary: message,
        nextStep: 'Wait for the current Azure operation to finish, refresh the proposal, and retry only if no change is in progress.',
      };
    case 'azure_throttled':
      return {
        title: 'Azure throttled the request',
        summary: message,
        nextStep: 'Wait a few minutes, refresh the proposal, and retry from a fresh attempt if the resource state is unchanged.',
      };
    case 'azure_provider_error':
    case 'azure_execution_error':
      return {
        title: 'Azure could not apply the change',
        summary: message,
        nextStep: 'Review the provider code and request ID, confirm the resource state in Azure, then retry only from a safe state.',
      };
    case 'azure_operation_outcome_unknown':
      return {
        title: 'Azure outcome is unknown',
        summary: message,
        nextStep: 'Check the resource directly in Azure before any retry. Do not replay this record until the final state is known.',
      };
    case 'execution_result_persistence_failed':
      return {
        title: 'Haris could not save the execution result',
        summary: message,
        nextStep: 'Refresh the proposal and confirm the Azure resource state before taking another action.',
      };
    default:
      return {
        title: details.code ? 'Action failed with an unknown code' : UNKNOWN_TITLE,
        summary: message,
        nextStep:
          details.operation_outcome === 'unknown'
            ? 'Check the resource directly in Azure before any retry. Do not replay this record until the final state is known.'
            : UNKNOWN_NEXT_STEP,
      };
  }
}

export function actionFailureDetailRows(details: ActionFailureDetails | null | undefined): Array<[string, string]> {
  if (!details) return [];
  const rows: Array<[string, unknown]> = [
    ['Code', details.code],
    ['Stage', details.stage],
    ['Outcome', details.operation_outcome],
    ['Azure HTTP status', details.provider_status_code],
    ['Azure provider code', details.provider_error_code],
    ['Azure request ID', details.provider_request_id],
    ['Execution attempt ID', details.execution_attempt_id],
    ['Missing action', details.missing_action],
    ['Scope', details.target_scope],
  ];
  return rows
    .filter(([, value]) => value !== null && value !== undefined && String(value).trim() !== '')
    .map(([label, value]) => [label, String(value)]);
}

export function formatActionFailureDetails(details: ActionFailureDetails | null | undefined): string {
  const summary = summarizeActionFailure(details);
  const rows = actionFailureDetailRows(details);
  return [
    summary ? `Summary: ${summary.summary}` : null,
    summary ? `Next step: ${summary.nextStep}` : null,
    ...rows.map(([label, value]) => `${label}: ${value}`),
  ]
    .filter(Boolean)
    .join('\n');
}
