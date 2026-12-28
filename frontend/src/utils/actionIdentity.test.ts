import { beforeAll, describe, expect, it } from 'vitest';

type HarnessApiModule = typeof import('../api/harnessApi');

let api: HarnessApiModule;

beforeAll(async () => {
  Object.assign(globalThis, {
    window: {
      _env_: {
        VITE_BACKEND_URL: 'http://localhost:8000',
      },
      location: {
        origin: 'http://localhost:5173',
      },
    },
  });
  api = await import('../api/harnessApi');
});

describe('action execution identity normalization', () => {
  it('returns plain-language identity guidance', () => {
    expect(api.executionIdentityGuidance('execution_requires_entra_user')).toMatch(/Sign in with Microsoft/);
    expect(api.executionIdentityGuidance('execution_interaction_required')).toMatch(/MFA or conditional access/);
    expect(api.executionIdentityGuidance('execution_consent_required')).toMatch(/administrator.*consent/);
    expect(api.executionIdentityGuidance('user_lacks_write_on_scope')).toMatch(/Request from owner/);
    expect(api.executionIdentityGuidance('execution_identity_unavailable')).toMatch(/not fall back/);
    expect(api.executionIdentityGuidance('other')).toBeNull();
  });

  it('normalizes executed user and failure scope fields', () => {
    const proposal = api.normalizeProposal({
      id: 'one',
      type: 'vm_resize',
      target_resource_id: '/vm/one',
      executed_as: { oid: 'user-one', upn: 'user@example.test' },
      execution_identity: 'obo',
      execution_failure: {
        code: 'user_lacks_write_on_scope',
        message: 'Azure denied this user',
        stage: 'submit',
        operation_outcome: 'rejected',
        retry_safe: false,
        target_scope: '/vm/one',
        missing_action: 'Microsoft.Compute/virtualMachines/write',
        execution_attempt_id: 'attempt-one',
      },
    });
    expect(proposal.executed_as).toEqual({ oid: 'user-one', upn: 'user@example.test' });
    expect(proposal.execution_identity).toBe('obo');
    expect(proposal.execution_failure?.target_scope).toBe('/vm/one');
    expect(proposal.execution_failure?.missing_action).toBe('Microsoft.Compute/virtualMachines/write');
    expect(proposal.execution_failure?.execution_attempt_id).toBe('attempt-one');
    expect(api.normalizeProposal({ executed_as: { upn: 'bad' }, execution_identity: 'untrusted' }).executed_as).toBeNull();
    expect(api.normalizeProposal({ execution_identity: 'untrusted' }).execution_identity).toBeNull();
  });

  it('returns structured action error guidance', () => {
    const message = api.actionErrorMessage({
      response: {
        data: {
          detail: {
            code: 'execution_requires_entra_user',
            message: 'Entra user required',
            stage: 'credential',
            operation_outcome: 'not_started',
          },
        },
      },
    });
    expect(message).toMatch(/Sign in with Microsoft/);

    const denied = api.actionErrorMessage({
      response: {
        data: {
          detail: {
            code: 'user_lacks_write_on_scope',
            message: 'Azure denied this user',
            target_scope: '/vm/one',
            missing_action: 'Microsoft.Resources/tags/write',
          },
        },
      },
    });
    expect(denied).toMatch(/scope \/vm\/one/);
    expect(denied).toMatch(/required action Microsoft.Resources\/tags\/write/);
    expect(denied).toMatch(/Tag Contributor/);

    const unknown = api.actionErrorMessage({
      response: { data: { detail: { message: 'Outcome unknown', operation_outcome: 'unknown' } } },
    });
    expect(unknown).toMatch(/Do not replay/);
  });

  it('surfaces policy denial reasons from FastAPI detail', () => {
    const message = api.actionErrorMessage({
      response: { status: 403, data: { detail: { reasons: ['risk too high', 'missing approval'] } } },
    });
    expect(message).toBe('Blocked by policy: risk too high; missing approval');
  });
});
