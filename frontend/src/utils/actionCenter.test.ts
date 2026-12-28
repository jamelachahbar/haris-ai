// Run: npx vitest run src/utils/actionCenter.test.ts
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { describe, it } from 'vitest';
import type { ActionProposal } from '../api/harnessApi';
import FilteredActionRows from '../components/FilteredActionRows';
import {
  approvalOutcomeMessage,
  canDismissAction,
  canRetryAction,
  DEFAULT_ACTION_FILTER,
  estimatedSavingsTotals,
  filterActionProposals,
  isEstimateEligible,
  isReconciliationAcknowledgement,
} from './actionCenter';

function proposal(overrides: Partial<ActionProposal> = {}): ActionProposal {
  return {
    id: 'p1',
    type: 'vm_resize',
    target: '/subscriptions/s/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/vm',
    current: {},
    proposed: { vm_size: 'Standard_B2s' },
    estimated_monthly_savings: 100,
    currency: 'USD',
    risk: 'medium',
    blast_radius: [],
    status: 'proposed',
    policy_decision: 'require_approval',
    policy_reasons: [],
    raw: {},
    ...overrides,
  };
}

const records = [
  proposal({ id: 'pending' }),
  proposal({ id: 'approved', status: 'approved' }),
  proposal({ id: 'executing', status: 'executing' }),
  proposal({ id: 'verified', status: 'verified' }),
  proposal({ id: 'failed', status: 'failed' }),
  proposal({ id: 'rejected', status: 'rejected' }),
  proposal({ id: 'uncertain', status: 'reconciliation_required' }),
  proposal({ id: 'dismissed', status: 'proposed', dismissed_at: '2026-10-02T00:00:00Z' }),
  proposal({ id: 'invalid', payload_issue: 'invalid payload' }),
  proposal({ id: 'archived', status: 'archived' }),
];

describe('action center filters and estimates', () => {
  it('groups only eligible estimates by their own currency, without conversion', () => {
    assert.deepEqual([...estimatedSavingsTotals([
      proposal({ currency: 'GBP', status: 'failed' }),
      proposal({ currency: 'EUR', estimated_monthly_savings: 35 }),
      proposal({ currency: 'USD', estimated_monthly_savings: 100 }),
      proposal({ currency: 'EUR', estimated_monthly_savings: -5 }),
      proposal({ currency: 'JPY', superseded_by: 'new' }),
      proposal({ currency: 'CAD', retried_by: 'retry' }),
    ])], [['EUR', 30], ['USD', 100]]);
    assert.equal(estimatedSavingsTotals([]).size, 0);
    assert.equal(estimatedSavingsTotals([proposal({ dismissed_at: '2026-10-25' })]).size, 0);
  });
  it('filters rows, totals eligible estimates, and gates dismissal/retry', () => {
assert.deepEqual(
  filterActionProposals(records, 'active').map((item) => item.id),
  ['pending', 'approved', 'executing', 'invalid'],
);
assert.deepEqual(
  filterActionProposals(records, 'history').map((item) => item.id),
  ['verified', 'failed', 'rejected', 'uncertain', 'dismissed', 'archived'],
);
assert.deepEqual(
  filterActionProposals(records, 'dismissed').map((item) => item.id),
  ['dismissed'],
);
const activeMarkup = renderToStaticMarkup(
  createElement(FilteredActionRows, {
    items: records,
    filter: DEFAULT_ACTION_FILTER,
    renderRow: (item) => createElement('button', { key: item.id, 'data-action-id': item.id }, item.id),
  }),
);
assert.deepEqual(
  [...activeMarkup.matchAll(/data-action-id="([^"]+)"/g)].map((match) => match[1]),
  ['pending', 'approved', 'executing', 'invalid'],
);
const historyMarkup = renderToStaticMarkup(
  createElement(FilteredActionRows, {
    items: records,
    filter: 'history',
    renderRow: (item) => createElement('button', { key: item.id, 'data-action-id': item.id }, item.id),
  }),
);
assert.match(historyMarkup, /data-action-id="failed"/);
assert.match(historyMarkup, /data-action-id="dismissed"/);
assert.doesNotMatch(historyMarkup, /data-action-id="executing"/);
assert.deepEqual([...estimatedSavingsTotals(records)], [['USD', 300]]);
assert.equal(isEstimateEligible(records[0]), true);
assert.equal(isEstimateEligible(proposal({ status: 'executed' })), true);
assert.equal(isEstimateEligible(records[4]), false);
assert.equal(isEstimateEligible(records[7]), false);
assert.equal(isEstimateEligible(records[8]), false);

const definitelyRejected = proposal({
  status: 'failed',
  execution_attempt_id: 'attempt-1',
  execution_failure: {
    code: 'azure_authorization_failed',
    message: 'Denied',
    stage: 'submit',
    operation_outcome: 'rejected',
    retry_safe: false,
  },
});
assert.equal(canRetryAction(definitelyRejected), true);
assert.equal(canDismissAction(definitelyRejected), true);
assert.equal(
  canDismissAction(proposal({ status: 'proposed', payload_issue: 'invalid payload' })),
  true,
);
assert.equal(canDismissAction(proposal({ status: 'proposed' })), false);
assert.equal(
  canRetryAction(
    proposal({
      status: 'reconciliation_required',
      execution_failure: {
        code: 'unknown',
        message: 'Unknown',
        stage: 'submit',
        operation_outcome: 'unknown',
        retry_safe: false,
      },
    }),
  ),
  false,
);

const uncertain = proposal({
  status: 'reconciliation_required',
  execution_failure: {
    code: 'unknown',
    message: 'Unknown',
    stage: 'submit',
    operation_outcome: 'unknown',
    retry_safe: false,
  },
});
assert.equal(canDismissAction(uncertain), true);
assert.equal(isReconciliationAcknowledgement(uncertain), true);
const legacyUnknown = proposal({ status: 'failed' });
assert.equal(canDismissAction(legacyUnknown), true);
assert.equal(canRetryAction(legacyUnknown), false);
assert.equal(isReconciliationAcknowledgement(legacyUnknown), true);
const superseded = proposal({ superseded_by: 'replacement' });
assert.equal(isEstimateEligible(superseded), false);
assert.deepEqual(filterActionProposals([superseded], 'active'), []);
assert.equal(
  canDismissAction(proposal({ status: 'executed', execution_result: { ok: true } })),
  false,
);
  });

  it('reports approval outcome according to the returned quorum state', () => {
    assert.equal(
      approvalOutcomeMessage(proposal({ approvals_required: 2, approvals: [{ user_id: 'u1' }] })),
      'Your approval was recorded (1/2). Another approval is still required; nothing was executed.',
    );
    assert.equal(
      approvalOutcomeMessage(
        proposal({ status: 'approved', approvals_required: 2, approvals: [{ user_id: 'u1' }, { user_id: 'u2' }] }),
      ),
      'Approval threshold met (2/2). Nothing was executed; the proposal is ready for its owner to run.',
    );
    assert.doesNotMatch(
      approvalOutcomeMessage(proposal({ approvals_required: 2, approvals: [{ user_id: 'u1' }] })),
      /Approved/,
    );
  });

  it('keeps multiline global notices from shrinking inside the scrolling flex panel', () => {
    const panelSource = readFileSync(new URL('../pages/ActionCenterPanel.tsx', import.meta.url), 'utf8');
    const panelCss = readFileSync(new URL('../pages/ActionCenter.css', import.meta.url), 'utf8');
    assert.match(
      panelSource,
      /\{notice && \(\s*<MessageBar intent=\{notice.kind\} layout="multiline" className="action-global-notice">/,
    );
    assert.match(panelCss, /\.action-global-notice\s*\{\s*flex-shrink:\s*0;/);
  });

  it('exposes the approval queue selector and calls its dedicated endpoint', () => {
    const panelSource = readFileSync(new URL('../pages/ActionCenterPanel.tsx', import.meta.url), 'utf8');
    const apiSource = readFileSync(new URL('../api/harnessApi.ts', import.meta.url), 'utf8');
    assert.match(panelSource, /aria-label="Proposal views"/);
    assert.match(panelSource, /viewOption === 'approval_queue' \? 'Needs my approval'/);
    assert.match(panelSource, /Read-only view except for recording your approval/);
    assert.match(apiSource, /approvalQueue: async \(\): Promise<ActionProposal\[]>/);
    assert.match(apiSource, /http\.get\('\/api\/actions\/approval-queue'\)/);
  });
});
