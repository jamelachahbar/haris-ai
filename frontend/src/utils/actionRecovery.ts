import type { ActionProposal } from '../api/harnessApi';

/**
 * Recovery rules for stored proposals whose payload can never execute.
 * Mirrors backend services/actions (payload_issue / create_replacement); the
 * backend stays authoritative and re-validates every request.
 */

export const REPLACEABLE_TYPES: ReadonlySet<string> = new Set(['set_tag', 'vm_resize']);
const REPLACEABLE_STATUSES: ReadonlySet<string> = new Set(['proposed', 'approved']);
const MAX_TAGS = 50;
const MAX_TAG_NAME = 512;
const MAX_TAG_VALUE = 256;
const PLACEHOLDER = /^\s*<[^<>]*>\s*$/;

export interface TagRow {
  key: string;
  value: string;
}

/** True when the stored payload is known not to be executable. */
export function hasPayloadIssue(proposal: ActionProposal): boolean {
  return Boolean(proposal.payload_issue);
}

/** Approve/Execute must never be offered for a payload that cannot run. */
export function canApprove(proposal: ActionProposal): boolean {
  return proposal.status === 'proposed' && !hasPayloadIssue(proposal);
}

/** Queue records are server-filtered for eligible approvers; owner records are not. */
export function canCurrentUserApprove(proposal: ActionProposal, isApprovalQueue: boolean): boolean {
  return canApprove(proposal) && (isApprovalQueue || (proposal.approvals_required ?? 1) <= 1);
}

export function canExecute(proposal: ActionProposal, nonExecutableTypes: ReadonlySet<string>): boolean {
  return (
    proposal.status === 'approved' &&
    !nonExecutableTypes.has(proposal.type) &&
    !hasPayloadIssue(proposal)
  );
}

const PREFLIGHT_STATUSES: ReadonlySet<string> = new Set([
  'approved',
  'executed',
  'verified',
  'failed',
  'reconciliation_required',
  'rolled_back',
]);

export function canPreflightVmResize(proposal: ActionProposal): boolean {
  return proposal.type === 'vm_resize' && PREFLIGHT_STATUSES.has(proposal.status);
}

export function isCurrentPreflightRequest(
  requestId: number,
  actionId: string,
  currentRequestId: number,
  selectedActionId: string | null,
): boolean {
  return requestId === currentRequestId && actionId === selectedActionId;
}

export function wasRejectedForVmResizeAuthorization(proposal: ActionProposal): boolean {
  const failure = proposal.execution_failure;
  return (
    proposal.type === 'vm_resize' &&
    failure?.code === 'azure_authorization_failed' &&
    failure.provider_error_code === 'AuthorizationFailed' &&
    failure.operation_outcome === 'rejected' &&
    failure.retry_safe === false
  );
}

const UNCERTAIN_STATUSES: ReadonlySet<string> = new Set([
  'executing',
  'failed',
  'reconciliation_required',
  'executed',
  'verified',
  'rolled_back',
]);

/** Any sign the source was submitted or its outcome is not known to be "nothing happened". */
export function hasSubmissionEvidence(proposal: ActionProposal): boolean {
  return (
    UNCERTAIN_STATUSES.has(proposal.status) ||
    Boolean(proposal.execution_attempt_id) ||
    Boolean(proposal.execution_failure) ||
    Boolean(proposal.execution_result) ||
    Boolean(proposal.dry_run_result) ||
    Boolean(proposal.executed_at)
  );
}

/**
 * Whether the caller may create a replacement: the payload is invalid, no
 * replacement exists yet, and nothing indicates the source was ever submitted.
 */
export function canReplace(proposal: ActionProposal): boolean {
  return (
    hasPayloadIssue(proposal) &&
    !proposal.superseded_by &&
    REPLACEABLE_TYPES.has(proposal.type) &&
    REPLACEABLE_STATUSES.has(proposal.status) &&
    !hasSubmissionEvidence(proposal)
  );
}

export type RecoveryMode = 'none' | 'superseded' | 'replace' | 'reconcile' | 'new_proposal';

/**
 * Which recovery guidance a blocked proposal gets. Records with any submission
 * evidence or an uncertain outcome must be reconciled first and never get a
 * replace/replay suggestion.
 */
export function recoveryMode(proposal: ActionProposal): RecoveryMode {
  if (!hasPayloadIssue(proposal)) return 'none';
  if (proposal.superseded_by) return 'superseded';
  if (hasSubmissionEvidence(proposal)) return 'reconcile';
  if (canReplace(proposal)) return 'replace';
  return 'new_proposal';
}

export const RECOVERY_TEXT = {
  reconcile:
    'This record has execution history or an uncertain outcome. Do not create or replay a replacement until the current state of the target resource has been checked in Azure and reconciled.',
  new_proposal:
    'This record was never submitted and cannot be corrected in place. If the change is still wanted, use "New proposal" with the exact values; it will need its own approval.',
} as const;

export type ReplacementBuild = { proposed: Record<string, unknown>; error?: undefined } | { error: string };

/** Builds the structured payload from user-entered values only. */
export function buildTagReplacement(rows: TagRow[]): ReplacementBuild {
  const entries: Array<[string, string]> = [];
  const seen = new Set<string>();
  const filled = rows.filter((row) => row.key.trim() || row.value.trim());
  if (filled.length === 0) return { error: 'Enter at least one tag name and value.' };
  if (filled.length > MAX_TAGS) return { error: `Use at most ${MAX_TAGS} tags.` };
  for (const row of filled) {
    const key = row.key.trim();
    const value = row.value.trim();
    if (!key) return { error: 'Every tag needs a name.' };
    if (key.length > MAX_TAG_NAME) return { error: `Tag names must be at most ${MAX_TAG_NAME} characters.` };
    if (value.length > MAX_TAG_VALUE) return { error: `Tag values must be at most ${MAX_TAG_VALUE} characters.` };
    if (PLACEHOLDER.test(value)) return { error: `Replace the placeholder value for tag "${key}".` };
    // Azure tag names are case-insensitive.
    const folded = key.toLowerCase();
    if (seen.has(folded)) return { error: `Tag "${key}" is entered twice (tag names are not case-sensitive).` };
    seen.add(folded);
    entries.push([key, value]);
  }
  // Object.fromEntries defines own properties, so names like "__proto__" are kept as data.
  return { proposed: { tags: Object.fromEntries(entries) } };
}

export function buildVmSizeReplacement(vmSize: string): ReplacementBuild {
  const size = vmSize.trim();
  if (!size) return { error: 'Enter the target VM size.' };
  if (!/^[A-Za-z0-9_-]{2,128}$/.test(size)) return { error: 'Enter a valid VM size such as Standard_D2s_v5.' };
  return { proposed: { vm_size: size } };
}
