// Run: npx vitest run src/utils/actionRecovery.test.ts
import assert from 'node:assert/strict';
import { describe, it } from 'vitest';
import type { ActionProposal } from '../api/harnessApi';
import {
  buildTagReplacement,
  buildVmSizeReplacement,
  canApprove,
  canCurrentUserApprove,
  canExecute,
  canPreflightVmResize,
  canReplace,
  isCurrentPreflightRequest,
  RECOVERY_TEXT,
  recoveryMode,
  wasRejectedForVmResizeAuthorization,
} from './actionRecovery';

const NON_EXECUTABLE = new Set(['buy_reservation']);

function proposal(overrides: Partial<ActionProposal> = {}): ActionProposal {
  return {
    id: 'p1',
    type: 'set_tag',
    target: '/subscriptions/s/resourceGroups/rg/providers/Microsoft.ApiManagement/service/apim',
    current: {},
    proposed: { description: 'Add governance tags such as owner=<team>' },
    estimated_monthly_savings: 0,
    currency: 'USD',
    risk: 'medium',
    blast_radius: [],
    status: 'approved',
    policy_decision: 'require_approval',
    policy_reasons: [],
    payload_issue: 'set_tag requires proposed.tags as a non-empty mapping of tag names to string values',
    raw: {},
    ...overrides,
  };
}

const cases: Array<[string, () => void | Promise<void>]> = [
  [
    'legacy approved malformed record offers no execute path but is replaceable',
    () => {
      const legacy = proposal();
      assert.equal(canExecute(legacy, NON_EXECUTABLE), false);
      assert.equal(canApprove(legacy), false);
      assert.equal(canReplace(legacy), true);
    },
  ],
  [
    'proposed malformed record cannot be approved',
    () => {
      const legacy = proposal({ status: 'proposed' });
      assert.equal(canApprove(legacy), false);
      assert.equal(canReplace(legacy), true);
    },
  ],
  [
    'valid records keep approve and execute',
    () => {
      assert.equal(canApprove(proposal({ status: 'proposed', payload_issue: null })), true);
      assert.equal(canExecute(proposal({ payload_issue: null }), NON_EXECUTABLE), true);
      assert.equal(canReplace(proposal({ payload_issue: null })), false);
    },
  ],
  [
    'owner cannot approve a proposal requiring multiple approvals',
    () => {
      const multiApproval = proposal({ status: 'proposed', payload_issue: null, approvals_required: 2 });
      assert.equal(canCurrentUserApprove(multiApproval, false), false);
    },
  ],
  [
    'owner can approve proposals with default or single-approval quorum',
    () => {
      assert.equal(canCurrentUserApprove(proposal({ status: 'proposed', payload_issue: null }), false), true);
      assert.equal(
        canCurrentUserApprove(
          proposal({ status: 'proposed', payload_issue: null, approvals_required: 1 }),
          false,
        ),
        true,
      );
    },
  ],
  [
    'eligible approval-queue co-approver can approve a multi-approval proposal',
    () => {
      const multiApproval = proposal({ status: 'proposed', payload_issue: null, approvals_required: 2 });
      assert.equal(canCurrentUserApprove(multiApproval, true), true);
    },
  ],
  [
    'invalid payload cannot be approved from owner or approval queue views',
    () => {
      const invalid = proposal({ status: 'proposed', approvals_required: 2 });
      assert.equal(canCurrentUserApprove(invalid, false), false);
      assert.equal(canCurrentUserApprove(invalid, true), false);
    },
  ],
  [
    'VM preflight is limited to approved or previously submitted records',
    () => {
      assert.equal(
        canPreflightVmResize(proposal({ type: 'vm_resize', status: 'proposed' })),
        false,
      );
      assert.equal(
        canPreflightVmResize(proposal({ type: 'vm_resize', status: 'approved' })),
        true,
      );
      assert.equal(
        canPreflightVmResize(proposal({ type: 'vm_resize', status: 'failed' })),
        true,
      );
      assert.equal(
        canPreflightVmResize(proposal({ type: 'vm_resize', status: 'executing' })),
        false,
      );
      assert.equal(canPreflightVmResize(proposal()), false);
    },
  ],
  [
    'VM preflight ignores stale success and failure after switching actions',
    async () => {
      function deferred<T>() {
        let resolve!: (value: T) => void;
        let reject!: (reason: Error) => void;
        const promise = new Promise<T>((resolvePromise, rejectPromise) => {
          resolve = resolvePromise;
          reject = rejectPromise;
        });
        return { promise, resolve, reject };
      }

      let selectedActionId: string | null = 'vm-a';
      let currentRequestId = 1;
      let displayedResult: string | null = null;
      let displayedError: string | null = null;

      const pendingSuccess = deferred<string>();
      const successRequest = pendingSuccess.promise.then((result) => {
        if (isCurrentPreflightRequest(1, 'vm-a', currentRequestId, selectedActionId)) {
          displayedResult = result;
        }
      });
      selectedActionId = 'vm-b';
      currentRequestId += 1;
      pendingSuccess.resolve('VM A result');
      await successRequest;
      assert.equal(displayedResult, null);

      selectedActionId = 'vm-a';
      currentRequestId += 1;
      const requestId = currentRequestId;
      const pendingFailure = deferred<string>();
      const failureRequest = pendingFailure.promise.catch(() => {
        if (
          isCurrentPreflightRequest(
            requestId,
            'vm-a',
            currentRequestId,
            selectedActionId,
          )
        ) {
          displayedError = 'VM A error';
        }
      });
      selectedActionId = 'vm-b';
      currentRequestId += 1;
      pendingFailure.reject(new Error('VM A failed'));
      await failureRequest;
      assert.equal(displayedError, null);
    },
  ],
  [
    'rejected VM resize authorization failure is explained without enabling replay',
    () => {
      const failed = proposal({
        type: 'vm_resize',
        status: 'failed',
        execution_failure: {
          code: 'azure_authorization_failed',
          message: 'Azure denied the backend managed identity.',
          stage: 'submit',
          operation_outcome: 'rejected',
          retry_safe: false,
          provider_status_code: 403,
          provider_error_code: 'AuthorizationFailed',
        },
      });
      assert.equal(wasRejectedForVmResizeAuthorization(failed), true);
      assert.equal(canExecute(failed, NON_EXECUTABLE), false);
      assert.equal(
        wasRejectedForVmResizeAuthorization(
          proposal({
            type: 'vm_resize',
            status: 'failed',
            execution_failure: {
              code: 'azure_operation_outcome_unknown',
              message: 'Unknown outcome.',
              stage: 'submit',
              operation_outcome: 'unknown',
              retry_safe: false,
            },
          }),
        ),
        false,
      );
    },
  ],
  [
    'superseded or previously submitted records are not replaceable',
    () => {
      assert.equal(canReplace(proposal({ superseded_by: 'r1' })), false);
      assert.equal(canReplace(proposal({ status: 'failed' })), false);
      assert.equal(canReplace(proposal({ status: 'reconciliation_required' })), false);
      assert.equal(canReplace(proposal({ status: 'executing' })), false);
      assert.equal(canReplace(proposal({ execution_attempt_id: 'a1' })), false);
      assert.equal(
        canReplace(
          proposal({
            execution_failure: {
              code: 'invalid_action_payload',
              message: 'bad',
              stage: 'validation',
              operation_outcome: 'not_started',
              retry_safe: false,
            },
          }),
        ),
        false,
      );
      assert.equal(canReplace(proposal({ type: 'vm_deallocate' })), false);
    },
  ],
  [
    'tag replacement uses only entered values',
    () => {
      assert.deepEqual(
        buildTagReplacement([
          { key: ' owner ', value: ' finops ' },
          { key: '', value: '' },
        ]),
        { proposed: { tags: { owner: 'finops' } } },
      );
    },
  ],
  [
    'tag replacement rejects empty, placeholder, duplicate and nameless input',
    () => {
      assert.ok(buildTagReplacement([{ key: '', value: '' }]).error);
      assert.ok(buildTagReplacement([{ key: 'owner', value: '<team>' }]).error);
      assert.ok(
        buildTagReplacement([
          { key: 'owner', value: 'a' },
          { key: 'owner', value: 'b' },
        ]).error,
      );
      assert.ok(buildTagReplacement([{ key: '', value: 'finops' }]).error);
    },
  ],
  [
    'recovery guidance never suggests replacement for submitted or uncertain records',
    () => {
      const failure = {
        code: 'arm_error',
        message: 'x',
        stage: 'submit',
        operation_outcome: 'unknown',
        retry_safe: false,
      };
      const uncertain: ActionProposal[] = [
        proposal({ status: 'failed' }),
        proposal({ status: 'reconciliation_required' }),
        proposal({ status: 'executing' }),
        proposal({ status: 'executed' }),
        proposal({ status: 'rejected', execution_failure: failure }),
        proposal({ status: 'rejected', execution_attempt_id: 'a1' }),
        proposal({ status: 'approved', execution_attempt_id: 'a1' }),
        proposal({ status: 'approved', dry_run_result: { ok: true } }),
        proposal({ status: 'rejected', executed_at: '2026-10-01T00:00:00Z' }),
      ];
      for (const item of uncertain) {
        assert.equal(recoveryMode(item), 'reconcile', item.status);
        assert.equal(canReplace(item), false, item.status);
      }
      assert.match(RECOVERY_TEXT.reconcile, /Do not create or replay a replacement/);
      assert.doesNotMatch(RECOVERY_TEXT.reconcile, /New proposal/);
    },
  ],
  [
    'recovery guidance for clean records',
    () => {
      assert.equal(recoveryMode(proposal()), 'replace');
      assert.equal(recoveryMode(proposal({ status: 'proposed' })), 'replace');
      assert.equal(recoveryMode(proposal({ superseded_by: 'r1' })), 'superseded');
      assert.equal(recoveryMode(proposal({ status: 'rejected' })), 'new_proposal');
      assert.equal(recoveryMode(proposal({ type: 'vm_deallocate' })), 'new_proposal');
      assert.equal(recoveryMode(proposal({ payload_issue: null })), 'none');
      assert.match(RECOVERY_TEXT.new_proposal, /never submitted/);
    },
  ],
  [
    'reserved tag names are kept as data',
    () => {
      const built = buildTagReplacement([
        { key: '__proto__', value: 'a' },
        { key: 'constructor', value: 'b' },
      ]);
      assert.equal(built.error, undefined);
      const tags = (built.proposed as { tags: Record<string, string> }).tags;
      assert.deepEqual(Object.keys(tags), ['__proto__', 'constructor']);
      assert.equal(Object.getOwnPropertyDescriptor(tags, '__proto__')?.value, 'a');
      assert.equal(JSON.stringify(built.proposed), '{"tags":{"__proto__":"a","constructor":"b"}}');
    },
  ],
  [
    'tag names are case-insensitive duplicates',
    () => {
      assert.match(
        buildTagReplacement([
          { key: 'Owner', value: 'a' },
          { key: 'owner', value: 'b' },
        ]).error ?? '',
        /entered twice/,
      );
    },
  ],
  [
    'vm size replacement validates input',
    () => {
      assert.deepEqual(buildVmSizeReplacement(' Standard_D2s_v5 '), {
        proposed: { vm_size: 'Standard_D2s_v5' },
      });
      assert.ok(buildVmSizeReplacement('').error);
      assert.ok(buildVmSizeReplacement('Standard D2s').error);
    },
  ],
];

describe('action recovery utilities', () => {
  it.each(cases)('%s', async (_name, run) => {
    await run();
  });
});
