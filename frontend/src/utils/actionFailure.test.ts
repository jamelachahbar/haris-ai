import { describe, expect, it } from 'vitest';
import {
  actionFailureDetailRows,
  formatActionFailureDetails,
  normalizeActionFailureDetails,
  summarizeActionFailure,
} from './actionFailure';

describe('action failure summaries', () => {
  it('maps write-scope denial to plain language and Azure scope guidance', () => {
    const details = normalizeActionFailureDetails({
      code: 'user_lacks_write_on_scope',
      message: 'User cannot write tags.',
      stage: 'authorize',
      operation_outcome: 'not_started',
      provider_status_code: 403,
      provider_error_code: 'AuthorizationFailed',
      provider_request_id: 'request-one',
      execution_attempt_id: 'attempt-one',
      missing_action: 'Microsoft.Resources/tags/write',
      target_scope: '/subscriptions/s/resourceGroups/rg',
    });
    const summary = summarizeActionFailure(details);
    expect(summary?.title).toBe("Your Azure account can't change this resource");
    expect(summary?.nextStep).toContain('Ask for Tag Contributor (Microsoft.Resources/tags/write) on /subscriptions/s/resourceGroups/rg');
    expect(actionFailureDetailRows(details)).toContainEqual(['Execution attempt ID', 'attempt-one']);
  });

  it('requires reconciliation before retry when a known failure has an unknown outcome', () => {
    const summary = summarizeActionFailure({
      code: 'user_lacks_write_on_scope',
      message: 'Azure returned 403 after dispatch.',
      operation_outcome: 'unknown',
    });
    expect(summary?.title).toBe("Your Azure account can't change this resource");
    expect(summary?.nextStep).toContain('Do not replay this record or create a new proposal');
    expect(summary?.nextStep).not.toContain('run a new proposal');
  });

  it('uses safe fallback for unknown codes and unknown outcomes', () => {
    const summary = summarizeActionFailure({
      code: 'future_code',
      message: 'Provider returned a new failure.',
      operation_outcome: 'unknown',
    });
    expect(summary?.title).toBe('Action failed with an unknown code');
    expect(summary?.nextStep).toMatch(/Do not replay/);
  });

  it('formats copyable details without HTML', () => {
    const formatted = formatActionFailureDetails({
      code: 'azure_throttled',
      message: 'Too many requests <script>alert(1)</script>',
      stage: 'submit',
      provider_request_id: 'req-1',
    });
    expect(formatted).toContain('Too many requests <script>alert(1)</script>');
    expect(formatted).toContain('Azure request ID: req-1');
  });
});
