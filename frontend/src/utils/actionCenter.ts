import type { ActionProposal } from '../api/harnessApi';

const ACTIVE_STATUSES: ReadonlySet<string> = new Set([
  'proposed',
  'approved',
  'executing',
  'handoff_completed',
]);
const ESTIMATE_STATUSES: ReadonlySet<string> = new Set([
  'proposed',
  'approved',
  'executed',
  'verified',
]);
const DISMISSABLE_INVALID_PAYLOAD_STATUSES: ReadonlySet<string> = new Set([
  'proposed',
  'approved',
  'rejected',
  'failed',
]);

export type ActionListFilter = 'active' | 'history' | 'all' | 'dismissed' | string;
export const DEFAULT_ACTION_FILTER: ActionListFilter = 'active';

export function approvalOutcomeMessage(proposal: ActionProposal): string {
  const required = proposal.approvals_required ?? proposal.approvals?.length ?? 1;
  const recorded = proposal.approvals?.length ?? (proposal.status === 'approved' ? required : 0);
  if (proposal.status === 'approved') {
    return `Approval threshold met (${recorded}/${required}). Nothing was executed; the proposal is ready for its owner to run.`;
  }
  if (proposal.status === 'proposed') {
    return `Your approval was recorded (${recorded}/${required}). Another approval is still required; nothing was executed.`;
  }
  return `Approval response recorded with status "${proposal.status}". Nothing was executed.`;
}

export function filterActionProposals(
  proposals: ActionProposal[],
  filter: ActionListFilter,
): ActionProposal[] {
  if (filter === 'all') return proposals;
  if (filter === 'dismissed') return proposals.filter((proposal) => Boolean(proposal.dismissed_at));
  if (filter === 'active') {
    return proposals.filter(
      (proposal) =>
        ACTIVE_STATUSES.has(proposal.status) &&
        !proposal.dismissed_at &&
        !proposal.superseded_by &&
        !proposal.retried_by,
    );
  }
  if (filter === 'history') {
    return proposals.filter(
      (proposal) =>
        !ACTIVE_STATUSES.has(proposal.status) ||
        Boolean(proposal.dismissed_at || proposal.superseded_by || proposal.retried_by),
    );
  }
  return proposals.filter((proposal) => proposal.status === filter);
}

export function isEstimateEligible(proposal: ActionProposal): boolean {
  return (
    ESTIMATE_STATUSES.has(proposal.status) &&
    !proposal.dismissed_at &&
    !proposal.payload_issue &&
    !proposal.superseded_by &&
    !proposal.retried_by
  );
}

export function estimatedSavingsTotals(proposals: ActionProposal[]): Map<string, number> {
  const totals = new Map<string, number>();
  for (const proposal of proposals) {
    if (isEstimateEligible(proposal)) {
      totals.set(proposal.currency, (totals.get(proposal.currency) ?? 0) + proposal.estimated_monthly_savings);
    }
  }
  return totals;
}

function hasSubmissionEvidence(proposal: ActionProposal): boolean {
  return Boolean(
    proposal.execution_attempt_id ||
      proposal.dry_run_result ||
      proposal.execution_result ||
      proposal.execution_failure ||
      proposal.executed_at,
  );
}

export function canRetryAction(proposal: ActionProposal): boolean {
  return (
    proposal.status === 'failed' &&
    proposal.execution_failure?.operation_outcome === 'rejected' &&
    !proposal.execution_result &&
    !proposal.executed_at &&
    !proposal.payload_issue
  );
}

export function canDismissAction(proposal: ActionProposal): boolean {
  if (proposal.dismissed_at) return false;
  const failure = proposal.execution_failure;
  if (
    isReconciliationAcknowledgement(proposal)
  ) {
    return true;
  }
  if (canRetryAction(proposal)) return true;
  if (proposal.status === 'rejected' && !hasSubmissionEvidence(proposal)) return true;
  return (
    Boolean(proposal.payload_issue) &&
    DISMISSABLE_INVALID_PAYLOAD_STATUSES.has(proposal.status) &&
    !proposal.execution_attempt_id &&
    !proposal.dry_run_result &&
    !proposal.execution_result &&
    !proposal.executed_at &&
    (!failure || failure.operation_outcome === 'not_started')
  );
}

export function isReconciliationAcknowledgement(proposal: ActionProposal): boolean {
  return (
    (proposal.status === 'reconciliation_required' || proposal.status === 'failed') &&
    (!proposal.execution_failure || proposal.execution_failure.operation_outcome === 'unknown')
  );
}
