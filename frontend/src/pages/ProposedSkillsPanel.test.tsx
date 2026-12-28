// @vitest-environment jsdom

import { JSDOM } from 'jsdom';
import { act, createElement, forwardRef, type ReactNode } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it, onTestFinished, vi } from 'vitest';

const api = vi.hoisted(() => ({
  listProposed: vi.fn(),
  authorLatest: vi.fn(),
  rewriteUnderperforming: vi.fn(),
  share: vi.fn(),
  withdraw: vi.fn(),
  promote: vi.fn(),
  reject: vi.fn(),
  retire: vi.fn(),
}));

vi.mock('../api/harisApi', () => ({ BASE_URL: '' }));
vi.mock('../auth/tokenProvider', () => ({ attachAuthHeader: vi.fn() }));
vi.mock('../api/platformApi', async importOriginal => ({
  ...await importOriginal<typeof import('../api/platformApi')>(),
  skillFactoryApi: {
    listProposed: api.listProposed,
    authorLatest: api.authorLatest,
    rewriteUnderperforming: api.rewriteUnderperforming,
    share: api.share,
    withdraw: api.withdraw,
    promote: api.promote,
    reject: api.reject,
    retire: api.retire,
  },
}));

vi.mock('@fluentui/react-components', () => ({
  Button: forwardRef<HTMLButtonElement, React.ButtonHTMLAttributes<HTMLButtonElement>>(
    function Button({ children, onClick, disabled, type, 'aria-pressed': pressed, 'aria-expanded': expanded }, ref) {
      return createElement('button', { ref, onClick, disabled, type, 'aria-pressed': pressed, 'aria-expanded': expanded }, children);
    },
  ),
  Checkbox: ({ label, checked, disabled, onChange }: {
    label: string; checked: boolean; disabled: boolean;
    onChange: (event: unknown, data: { checked: boolean }) => void;
  }) => createElement('label', null, createElement('input', {
    type: 'checkbox', checked, disabled,
    onChange: (event: React.ChangeEvent<HTMLInputElement>) => onChange(event, { checked: event.target.checked }),
  }), label),
  Spinner: ({ label }: { label: string }) => createElement('span', null, label),
  MessageBar: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  MessageBarBody: ({ children }: { children: ReactNode }) => createElement('div', null, children),
  MessageBarTitle: ({ children }: { children: ReactNode }) => createElement('strong', null, children),
}));

import ProposedSkillsPanel from './ProposedSkillsPanel';

afterEach(() => vi.resetAllMocks());

async function mount() {
  const dom = new JSDOM('<!doctype html><html><body></body></html>', { url: 'http://localhost/' });
  for (const name of ['window', 'document', 'HTMLElement', 'Event']) {
    Object.defineProperty(globalThis, name, { configurable: true, value: dom.window[name as keyof Window] });
  }
  const host = document.createElement('div');
  document.body.append(host);
  const root = createRoot(host);
  await act(async () => root.render(createElement(ProposedSkillsPanel)));
  return {
    host,
    async cleanup() {
      await act(async () => root.unmount());
      host.remove();
      dom.window.close();
    },
  };
}

describe('ProposedSkillsPanel', () => {
  const revision = { skill_name: 'cost-analysis', category: 'finops', proposal_id: 'draft-1', etag: '"v1"' };
  const entry = {
    ...revision,
    private_draft: false,
    can_share: false,
    can_withdraw: false,
    action: 'create' as const,
    created_at: '2026-01-02T03:04:05Z',
    base_hash: null,
    base_content: undefined,
    diff: undefined,
    size_bytes: 64,
    reason: 'Reuse the cost review',
    content: '# Draft\n<script>window.draftAttack = true</script>\n<img src=x onerror=alert(1)>',
  };
  const privateDraft = { ...entry, private_draft: true, can_share: true, can_withdraw: true };
  const list = { count: 1, proposed: [entry], active: [], can_manage: true, admins_configured: true };
  const empty = { ...list, count: 0, proposed: [] };

  function button(host: HTMLElement, label: string) {
    return [...host.querySelectorAll('button')].find(item => item.textContent === label)!;
  }

  async function show() {
    const mounted = await mount();
    onTestFinished(mounted.cleanup);
    return {
      host: mounted.host,
      review: () => act(async () => mounted.host.querySelector('input')!.click()),
      click: (label: string) => act(async () => button(mounted.host, label).click()),
    };
  }

  it('renders draft text and the reason literally without creating DOM or links', async () => {
    api.listProposed.mockResolvedValue(list);
    const { host, click } = await show();
    const draft = host.querySelector('pre')!;
    expect(draft.textContent).toBe(entry.content);
    expect(draft.children).toHaveLength(0);
    expect(draft.querySelector('script, img, a')).toBeNull();
    expect(draft.tabIndex).toBe(0);
    expect(host.textContent).toContain(entry.reason);
    expect(button(host, 'Promote').disabled).toBe(true);
    await click('Promote');
    expect(api.promote).not.toHaveBeenCalled();
  });

  it('promotes only the exact reviewed proposal revision', async () => {
    api.listProposed.mockResolvedValueOnce(list).mockResolvedValueOnce(empty);
    api.promote.mockResolvedValue({ success: true });
    const { host, review, click } = await show();
    await review();
    expect(button(host, 'Promote').disabled).toBe(false);
    await click('Promote');
    expect(api.promote.mock.calls).toEqual([[revision]]);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it('authors a private draft only after an explicit click and refreshes it for review', async () => {
    api.listProposed.mockResolvedValueOnce(empty).mockResolvedValueOnce({ ...list, proposed: [privateDraft] });
    api.authorLatest.mockResolvedValue({
      success: true,
      skill_name: 'cost-analysis',
      authored: [{ skill_name: 'cost-analysis' }],
    });
    const { host, click } = await show();

    expect(api.authorLatest).not.toHaveBeenCalled();
    await click('Author proposals (up to 5)');

    expect(api.authorLatest).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('Created 1 private draft: cost-analysis');
    expect(host.textContent).not.toContain('cost-analysis, cost-analysis');
    expect(host.textContent).toContain('Each action can create up to five AI-authored private drafts');
    expect(host.textContent).toContain('Private draft preview');
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    expect(button(host, 'Promote')).toBeUndefined();
  });

  it('rewrites underperforming skills into private drafts and reports skipped skills', async () => {
    const update = {
      ...privateDraft,
      action: 'update' as const,
      base_hash: 'base-1',
      base_content: 'Original guidance',
      diff: '-Original guidance\n+Revised guidance',
    };
    api.listProposed.mockResolvedValueOnce(empty).mockResolvedValueOnce({ ...list, proposed: [update] });
    api.rewriteUnderperforming.mockResolvedValue({
      considered: 2,
      rewritten: [{ skill_name: 'cost-analysis' }],
      skipped: [{ skill_name: 'other-skill' }],
      errors: [],
    });
    const { host, click } = await show();

    expect(api.rewriteUnderperforming).not.toHaveBeenCalled();
    await click('Rewrite underperforming (up to 5)');

    expect(api.rewriteUnderperforming).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(host.textContent).toContain('1 private draft created; 1 skill skipped');
    expect(host.textContent).toContain('Private draft preview');
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    expect(button(host, 'Promote')).toBeUndefined();
  });

  it('reports partial authoring outcomes and refreshes without replaying the write', async () => {
    api.listProposed.mockResolvedValueOnce(empty).mockResolvedValueOnce({ ...list, proposed: [privateDraft] });
    api.authorLatest.mockRejectedValue({
      response: {
        status: 503,
        data: { detail: {
          outcome: 'partial',
          authored: [{ skill_name: 'cost-analysis', category: 'finops', proposal_id: 'draft-1', etag: '"v1"' }],
          errors: [{ skill_name: 'other-skill', outcome: 'unavailable', error: 'private backend detail' }],
        } },
      },
    });
    const { host, click } = await show();
    await click('Author proposals (up to 5)');

    expect(host.textContent).toMatch(/authoring partially completed/i);
    expect(host.textContent).toContain('cost-analysis');
    expect(host.textContent).toMatch(/1 operation reported an issue/i);
    expect(host.textContent).not.toContain('private backend detail');
    expect(host.textContent).toContain('Private draft preview');
    expect(api.authorLatest).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it('reports uncertain rewrite outcomes, includes reported drafts and never retries automatically', async () => {
    api.listProposed.mockResolvedValueOnce(empty).mockResolvedValueOnce({ ...list, proposed: [privateDraft] });
    api.rewriteUnderperforming.mockRejectedValue({
      response: {
        status: 503,
        data: { detail: {
          outcome: 'unknown',
          rewritten: [{ skill_name: 'cost-analysis', category: 'finops', proposal_id: 'draft-1', etag: '"v1"' }],
          errors: [{ skill_name: 'other-skill', outcome: 'unknown', error: 'private backend detail' }],
        } },
      },
    });
    const { host, click } = await show();
    await click('Rewrite underperforming (up to 5)');

    expect(host.textContent).toMatch(/rewriting outcome unknown/i);
    expect(host.textContent).toContain('cost-analysis');
    expect(host.textContent).toContain('Some drafts may have been created');
    expect(host.textContent).not.toContain('private backend detail');
    expect(host.textContent).toContain('Private draft preview');
    expect(api.rewriteUnderperforming).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it('handles a singular uncertain save response without treating it as a definite failure', async () => {
    api.listProposed.mockResolvedValue(empty);
    api.authorLatest.mockRejectedValue({
      response: { status: 503, data: { detail: { code: 'outcome_unknown', message: 'sanitized' } } },
    });
    const { host, click } = await show();
    await click('Author proposals (up to 5)');

    expect(host.textContent).toMatch(/authoring outcome unknown/i);
    expect(host.textContent).toContain('Some drafts may have been created');
    expect(api.authorLatest).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it.each([
    {
      action: 'author',
      resultKey: 'authored',
      apiMethod: 'authorLatest',
      buttonLabel: 'Author proposals (up to 5)',
      message: /authoring unavailable/i,
    },
    {
      action: 'rewrite',
      resultKey: 'rewritten',
      apiMethod: 'rewriteUnderperforming',
      buttonLabel: 'Rewrite underperforming (up to 5)',
      message: /rewriting unavailable/i,
    },
  ] as const)('explains unavailable $action outcomes and refreshes proposals', async ({
    resultKey, apiMethod, buttonLabel, message,
  }) => {
    api.listProposed.mockResolvedValue(empty);
    api[apiMethod].mockRejectedValue({
      response: {
        status: 503,
        data: { detail: {
          outcome: 'unavailable',
          [resultKey]: [],
          errors: [{ outcome: 'unavailable', error: 'private backend detail' }],
        } },
      },
    });
    const { host, click } = await show();
    await click(buttonLabel);

    expect(host.textContent).toMatch(message);
    expect(host.textContent).toContain('No drafts were reported');
    expect(host.textContent).not.toContain('private backend detail');
    expect(api[apiMethod]).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
  });

  it.each([
    { etag: '*' },
    { proposal_id: '' },
    { proposal_id: undefined },
    { content: ' ' },
  ])('blocks incomplete or non-specific drafts: %o', async fields => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{ ...entry, ...fields }] });
    const { host } = await show();
    expect(host.querySelector('input')!.disabled).toBe(true);
    expect(button(host, 'Promote').disabled).toBe(true);
    expect(button(host, 'Reject').disabled).toBe(true);
    expect(api.promote).not.toHaveBeenCalled();
    expect(api.reject).not.toHaveBeenCalled();
  });

  it('reloads after a promote conflict and requires fresh consent for the replacement', async () => {
    const replacement = { ...revision, proposal_id: 'draft-2', etag: '"v2"' };
    api.listProposed
      .mockResolvedValueOnce(list)
      .mockResolvedValueOnce({ ...list, proposed: [{ ...entry, ...replacement, content: 'Revised draft' }] })
      .mockResolvedValueOnce(empty);
    api.promote.mockRejectedValueOnce({ response: { status: 409 } }).mockResolvedValueOnce({ success: true });
    const { host, review, click } = await show();
    await review();
    await click('Promote');
    expect(api.promote.mock.calls).toEqual([[revision]]);
    expect(host.textContent).toMatch(/decision was not applied.*review the latest/i);
    expect(host.querySelector('pre')!.textContent).toBe('Revised draft');
    expect(host.querySelector('input')!.checked).toBe(false);
    expect(button(host, 'Promote').disabled).toBe(true);
    await review();
    await click('Promote');
    expect(api.promote).toHaveBeenLastCalledWith(replacement);
  });

  it('reports uncertain outcomes, refreshes once, and does not replay the decision', async () => {
    api.listProposed.mockResolvedValue(list);
    api.promote.mockRejectedValue({
      response: { status: 502, data: { detail: { code: 'outcome_unknown', error: 'internal stack' } } },
    });
    const { host, review, click } = await show();
    await review();
    await click('Promote');
    expect(host.textContent).toMatch(/outcome unknown.*may have been applied/i);
    expect(host.textContent).not.toContain('internal stack');
    expect(api.promote).toHaveBeenCalledTimes(1);
    expect(api.listProposed).toHaveBeenCalledTimes(2);
    expect(button(host, 'Promote').disabled).toBe(true);
  });

  it('clears forbidden data on 403 and does not expose stale actions', async () => {
    api.listProposed.mockResolvedValue(list);
    api.promote.mockRejectedValue({ response: { status: 403 } });
    const { host, review, click } = await show();
    await review();
    await click('Promote');
    expect(host.textContent).toMatch(/access denied/i);
    expect(host.textContent).not.toContain(entry.reason);
    expect(host.querySelector('pre, input')).toBeNull();
    expect(button(host, 'Promote')).toBeUndefined();
  });

  it.each([
    [{ can_manage: false }, /only skill administrators/i],
    [{ admins_configured: false, can_manage: false }, /SKILL_ADMINS is empty/],
    [{ admins_configured: undefined }, /permissions are unavailable/i],
    [{ can_manage: undefined }, /permissions are unavailable/i],
  ])('shows read-only permissions for %o', async (permissions, reason) => {
    api.listProposed.mockResolvedValue({ ...list, ...permissions });
    const { host } = await show();
    expect(host.textContent).toMatch(reason);
    expect(host.querySelector('input')).toBeNull();
    expect([...host.querySelectorAll('button')].map(item => item.textContent)).toEqual([
      'Author proposals (up to 5)', 'Rewrite underperforming (up to 5)', 'Refresh',
    ]);
  });

  it('requires reviewed consent for private sharing and never exposes a promotion action', async () => {
    api.listProposed.mockResolvedValueOnce({ ...list, proposed: [privateDraft] }).mockResolvedValueOnce(empty);
    api.share.mockResolvedValue({ success: true, status: 'proposed' });
    const { host, review, click } = await show();
    expect(host.textContent).toMatch(/private draft.*only you/i);
    expect(host.textContent).toMatch(/everyone in your tenant/i);
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    expect(button(host, 'Promote')).toBeUndefined();
    await click('Share with tenant');
    await review();
    expect(api.share).not.toHaveBeenCalled();
    await click('Share with tenant');
    expect(api.share.mock.calls).toEqual([[{ ...revision, confirm_share: true }]]);
  });

  it('shares a complete private update only after reviewing its exact revision', async () => {
    const update = { ...privateDraft, action: 'update', base_hash: 'abc', base_content: 'Original',
      diff: '-Original\n+Updated' };
    api.listProposed.mockResolvedValueOnce({ ...list, proposed: [update] }).mockResolvedValueOnce(empty);
    api.share.mockResolvedValue({ success: true, status: 'proposed' });
    const { host, review, click } = await show();
    expect(host.textContent).toContain('Original text');
    expect(button(host, 'Share with tenant').disabled).toBe(true);
    await review();
    await click('Share with tenant');
    expect(api.share.mock.calls).toEqual([[{ ...revision, confirm_share: true }]]);
  });

  it('does not offer sharing for an incomplete private update', async () => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [{
      ...privateDraft, action: 'update', base_hash: 'abc', base_content: 'Original', diff: '',
    }] });
    const { host } = await show();
    expect(button(host, 'Share with tenant')).toBeUndefined();
    expect(api.share).not.toHaveBeenCalled();
  });

  it('requires confirmed withdrawal and cancels it with Escape', async () => {
    api.listProposed.mockResolvedValue({ ...list, proposed: [privateDraft] });
    api.withdraw.mockResolvedValue({ success: true });
    const { host, click } = await show();
    await click('Withdraw draft');
    expect(host.textContent).toMatch(/permanently delete.*cost-analysis/i);
    await act(async () => {
      const confirm = button(host, 'Confirm withdrawal');
      confirm.focus();
      confirm.dispatchEvent(new window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
    });
    expect(document.activeElement).toBe(button(host, 'Withdraw draft'));
    expect(button(host, 'Confirm withdrawal')).toBeUndefined();
    await click('Withdraw draft');
    await click('Confirm withdrawal');
    expect(api.withdraw.mock.calls).toEqual([[{ ...revision, confirm_withdraw: true }]]);
  });

  it('blocks duplicate decisions while a mutation is pending', async () => {
    let finish!: () => void;
    api.listProposed.mockResolvedValue(list);
    api.reject.mockReturnValueOnce(new Promise(resolve => { finish = () => resolve({ success: true }); }));
    const { host } = await show();
    await act(async () => {
      button(host, 'Reject').click();
      button(host, 'Reject').click();
      button(host, 'Promote').click();
    });
    expect(api.reject).toHaveBeenCalledTimes(1);
    expect(api.promote).not.toHaveBeenCalled();
    expect(button(host, 'Refresh').disabled).toBe(true);
    await act(async () => finish());
  });
});
