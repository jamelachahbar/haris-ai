import { afterEach, describe, expect, it, vi } from 'vitest';
import { skillEvalApi, skillFactoryApi, skillMutationOutcomeUnknown } from './platformApi';

const { get, post } = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));
vi.mock('./harisApi', () => ({ BASE_URL: '' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('axios', () => ({
  default: { create: () => ({ get, post, interceptors: { request: { use: vi.fn() } } }) },
}));

const skill = { skill_name: 'cost-analysis', category: 'finops', etag: '"v1"' };
const proposal = { ...skill, proposal_id: 'draft-1' };
const draft = { ...proposal, content: 'private draft', reason: 'review only' };

afterEach(() => vi.resetAllMocks());

it.each([
  [new Error('offline'), true],
  [{ response: { status: 503, data: { detail: { code: 'outcome_unknown' } } } }, true],
  [{ response: { status: 502 } }, true],
  [{ response: { status: 403 } }, false],
  [{ response: { status: 409 } }, false],
] as const)('classifies skill mutation errors: %o', (error, unknown) => {
  expect(skillMutationOutcomeUnknown(error)).toBe(unknown);
});

describe('skillEvalApi', () => {
  it('loads the full scoreboard with permissions and sends only the improvement fields', async () => {
    const data = { count: 1, scores: [{ ...skill, chats: 8 }], can_manage: true, admins_configured: true };
    get.mockResolvedValue({ data });
    await expect(skillEvalApi.scoreboard()).resolves.toEqual(data);
    expect(get.mock.calls).toEqual([['/api/skill-eval/scoreboard']]);

    const request = { skill_name: skill.skill_name, change: 'Group by service', reason: 'Compare totals' };
    const proposed = { success: true, status: 'proposed', proposal_id: 'update-1' };
    post.mockResolvedValue({ data: proposed });
    await expect(skillEvalApi.improve({ ...draft, ...request })).resolves.toEqual(proposed);
    expect(post.mock.calls).toEqual([['/api/skill-eval/improve', request]]);
  });

  it('keeps a skill name from a link inside its own path segment', async () => {
    get.mockResolvedValue({ data: { skill_name: 'cost-analysis', checks: [] } });
    await expect(skillEvalApi.checks('../cost analysis')).resolves.toEqual({ skill_name: 'cost-analysis', checks: [] });
    expect(get.mock.calls).toEqual([['/api/skill-eval/skill/..%2Fcost%20analysis/checks']]);
  });

  it('propagates denial without replaying a proposal', async () => {
    const denied = { response: { status: 403 } };
    post.mockRejectedValue(denied);
    await expect(skillEvalApi.improve({ ...skill, change: 'Compare', reason: 'Check totals' })).rejects.toBe(denied);
    expect(post).toHaveBeenCalledTimes(1);
  });
});

describe('skillFactoryApi', () => {
  it('returns the proposed and active revisions with their permissions in one request', async () => {
    const data = {
      count: 1, can_manage: true, admins_configured: true,
      active: [{ ...skill, etag: '"active"', approved_updates: 1, builtin_override: true }],
      proposed: [{ ...draft, private_draft: true, can_share: false, can_withdraw: true, action: 'update', created_at: null, size_bytes: 13,
        base_hash: 'abc', base_content: 'old', diff: '-old\n+private draft\n' }],
    };
    get.mockResolvedValue({ data });
    await expect(skillFactoryApi.listProposed()).resolves.toEqual(data);
    expect(get.mock.calls).toEqual([['/api/skill-factory/proposed']]);
  });

  it('starts private authoring and rewrite workflows only through their explicit endpoints', async () => {
    const authored = { success: true, skill_name: 'new-private-draft', proposal_id: 'draft-2' };
    const rewritten = { considered: 2, rewritten: [{ skill_name: 'private-update', proposal_id: 'draft-3' }], skipped: [], errors: [] };
    post.mockResolvedValueOnce({ data: authored }).mockResolvedValueOnce({ data: rewritten });

    await expect(skillFactoryApi.authorLatest()).resolves.toEqual(authored);
    await expect(skillFactoryApi.rewriteUnderperforming()).resolves.toEqual(rewritten);

    expect(post.mock.calls).toEqual([
      ['/api/skill-factory/save-smart'],
      ['/api/skill-factory/rewrite-underperforming'],
    ]);
  });

  it('shares only the confirmed revision, never the preview or other draft fields', async () => {
    const data = { ...proposal, proposal_id: 'shared', etag: '"v2"', success: true, status: 'proposed' };
    post.mockResolvedValue({ data });
    const request = { ...draft, private_draft: true, confirm_share: true as const };
    await expect(skillFactoryApi.share(request)).resolves.toEqual(data);
    expect(post.mock.calls).toEqual([['/api/skill-factory/share', { ...proposal, confirm_share: true }]]);
  });

  it.each([false, undefined, 'true'])('refuses share confirmation %s', async value => {
    await expect(skillFactoryApi.share({ ...proposal, confirm_share: value as true })).rejects.toThrow(/confirmation/);
    expect(post).not.toHaveBeenCalled();
  });

  it('withdraws only the explicitly confirmed revision and never replays an unknown result', async () => {
    const error = { response: { status: 503, data: { detail: { code: 'outcome_unknown' } } } };
    post.mockRejectedValueOnce(error);
    const request = { ...draft, can_share: false, confirm_share: true, confirm_withdraw: true as const };
    await expect(skillFactoryApi.withdraw(request)).rejects.toBe(error);
    expect(post.mock.calls).toEqual([['/api/skill-factory/withdraw', { ...proposal, confirm_withdraw: true }]]);
  });

  it.each([false, undefined, 'true'])('refuses withdrawal confirmation %s', async value => {
    await expect(skillFactoryApi.withdraw({ ...proposal, confirm_withdraw: value as true })).rejects.toThrow(/confirmation/);
    expect(post).not.toHaveBeenCalled();
  });

  it.each(['promote', 'reject', 'retire'] as const)('posts only the exact revision for %s', async action => {
    post.mockResolvedValue({ data: { success: true } });
    await expect(skillFactoryApi[action](draft)).resolves.toEqual({ success: true });
    expect(post.mock.calls).toEqual([[`/api/skill-factory/${action}`, action === 'retire' ? skill : proposal]]);
  });

  it.each([undefined, '', '  ', '*', ' * '])('blocks invalid revisions (%s) before sending', async value => {
    const missingTag = { ...proposal, etag: value } as typeof proposal;
    const missingId = { ...proposal, proposal_id: value } as typeof proposal;
    for (const field of Object.keys(proposal)) {
      await expect(skillFactoryApi.withdraw({ ...proposal, [field]: value, confirm_withdraw: true })).rejects.toThrow(/revision/);
    }
    await expect(skillFactoryApi.share({ ...missingTag, confirm_share: true })).rejects.toThrow(/revision/);
    await expect(skillFactoryApi.share({ ...missingId, confirm_share: true })).rejects.toThrow(/revision/);
    for (const action of ['promote', 'reject'] as const) {
      await expect(skillFactoryApi[action](missingTag)).rejects.toThrow(/revision/);
      await expect(skillFactoryApi[action](missingId)).rejects.toThrow(/revision/);
    }
    await expect(skillFactoryApi.retire(missingTag)).rejects.toThrow(/revision/);
    await expect(skillFactoryApi.retire({ ...skill, category: value as string })).rejects.toThrow(/revision/);
    await expect(skillFactoryApi.retire({ ...skill, skill_name: value as string })).rejects.toThrow(/revision/);
    expect(post).not.toHaveBeenCalled();
  });
});